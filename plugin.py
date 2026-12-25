"""网页抓取 (Fetch URL) 插件。

提供 ``fetch_url`` 工具：
- 网页 / PDF：优先通过 jina.ai Reader 转 Markdown，失败时回退到本地抓取 + markdownify / pypdf；
- 抓到的字节一律交给 ``convert_child.py`` 在子进程里解析（本文件不导入 bs4 / markdownify / pypdf / Pillow）；
- 图片：下载后仅对不支持格式转码；可接受格式原样回传（体积压缩交由 image-recompress 等入站插件）
- 支持抓取结果内存缓存（TTL）、JSON 友好展示、页面元信息；
- 支持 start_char / end_char 分页窗口、超长内容 LLM 总结（注入人设）或截断；
- 网页中的图片可由 VLM 生成描述并替换 alt 文本（优先级：VLM > jina 生成 alt > 原始 alt；默认关闭 VLM，alt 会提示可再调 fetch_url 取图）。
- 同时暴露公开 API ``fetch_url`` 供其他插件调用；图片默认返回 VLM/alt_text 文字描述（``return_image=true`` 时与工具相同回传图片）。
- 可选暴露 LRS ``describe_procedures@1`` / ``invoke_procedure@1``（``fetch_url.fetch``）。
"""

from __future__ import annotations

import asyncio
import contextlib
import ipaddress
import json
import os
import re
import shutil
import socket
import sys
import time
import zlib
from base64 import b64encode
from collections import OrderedDict
from collections.abc import AsyncIterator, Iterator, Mapping, Sequence
from copy import deepcopy
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path
from types import UnionType
from typing import Any, Literal, Union, get_args, get_origin
from urllib.parse import urljoin, urlparse
from urllib.request import getproxies, proxy_bypass

import httpx
from maibot_sdk import API, Field, MaiBotPlugin, PluginConfigBase, Tool
from maibot_sdk.config import (
    extract_plugin_config_version,
    merge_plugin_config_data,
    rebuild_plugin_config_data,
    validate_plugin_config,
)
from maibot_sdk.types import ToolParameterInfo, ToolParamType
from pydantic import BaseModel, ConfigDict, ValidationError
from pydantic import Field as PydanticField

# --------------------------------------------------------------------------- #
# 常量
# --------------------------------------------------------------------------- #

DEFAULT_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36"
)
JINA_READER_BASE = "https://r.jina.ai/"

# 图片格式魔数嗅探（Content-Type 缺失或不可信时使用）
_IMAGE_MAGIC_PREFIXES: tuple[tuple[bytes, str], ...] = (
    (b"\x89PNG\r\n\x1a\n", "image/png"),
    (b"\xff\xd8\xff", "image/jpeg"),
    (b"GIF87a", "image/gif"),
    (b"GIF89a", "image/gif"),
    (b"BM", "image/bmp"),
)
_PDF_MAGIC = b"%PDF"

# 内容类型嗅探所需的最小字节数（WEBP 需读到 [8:12]，留足余量）
_SNIFF_MIN_BYTES = 16

# Markdown 图片语法：![alt](src "title")
# alt 与 src 遇到下一个 “![” 即停，各个起点的扫描互不重叠：恶意的长行上也是线性的
_MD_IMAGE_RE = re.compile(
    r"!\[(?P<alt>[^\]\n!]*(?:!(?!\[)[^\]\n!]*)*)\]"
    r"\(\s*(?=[^)\s])(?P<src>[^)\s!]*(?:!(?!\[)[^)\s!]*)*)(?P<title>\s+\"[^\"]*\")?\s*\)"
)

# 附加到网页内嵌图 alt 的提示，引导模型再次调用 fetch_url 拉取原图
_ALT_FETCH_HINT = "You can call fetch_url again to obtain this image."
# 一次回复里最多给这么多张图加提示：每条约 60 字符，50 条约 3000 字符；不限的话，一页全是小图时 8192
# 字符的正文会被撑到七万多
_ALT_HINT_MAX_IMAGES = 50

# 动图处理策略：keep_animated=保留动画按输出格式编码；skip=动图原样放行；first_frame=只保留首帧
_VALID_ANIMATED_POLICIES = ("keep_animated", "skip", "first_frame")

# HEAD 排序候选图片数量上限与并发数
_ALT_TEXT_HEAD_CANDIDATE_LIMIT = 50
_ALT_TEXT_HEAD_CONCURRENCY = 8

# LLM 总结时允许送入的最大字符数（防止 prompt 超过模型上下文）
_MAX_SUMMARIZE_INPUT_CHARS = 60000

# 描述缓存延迟写盘秒数
_CACHE_FLUSH_DELAY_SECONDS = 5.0

# 网页 / 文本 / jina 正文的下载上限，超过只取开头（图片与 PDF 仍用 fetch.max_download_size）。
# 解析 HTML 的耗时随体积增长，再大就赶不上下面的软时限
_MAX_TEXT_DOWNLOAD_SIZE = 4 * 1024 * 1024

# 一次直接抓取总时限的上限（秒）：默认工具超时 195 s 减去 jina 30 s 与 LLM 总结 120 s
_DIRECT_DEADLINE_CAP_S = 45.0

# 抓取缓存的总字节上限：默认单次下载上限 64 MB，装得下两个这样的最大条目
_FETCH_CACHE_MAX_BYTES = 128 * 1024 * 1024

# 转换子进程（convert_child.py）的上限。实测（2026-12，CPython 3.13，32 核、负载约 200，含启动）：
#   小网页 0.1 s CPU；文章 1 / 4 MB 用 1.2 / 7.3 s CPU、实际 2 / 13 s，地址空间 0.2 / 0.3 GB
#   照片 1200 万 / 1.08 亿像素 0.6 / 3.2 s CPU，地址空间 0.1 / 0.9 GB
_CHILD_LIMITS = {
    # 最慢的普通内容的四倍；软时限拦不住的（单次很长的 C 调用）到这里由内核结束
    "cpu_seconds": 30,
    # 装得下 1.08 亿像素的手机照片，还有余量
    "memory_bytes": 1536 * 1024 * 1024,
    # 从子进程启动算起，到点改给次一等的结果：纯文本、已读完的 PDF 页、动图首帧。
    # 默认工具超时 195 s 减去 jina 30 s、直接抓取 30 s、总结 120 s 剩下 15 s
    "soft_seconds": 15,
    # 普通网页转出来不比原文长
    "text_chars": _MAX_TEXT_DOWNLOAD_SIZE,
}
# 从排队到拿到结果的总时限（秒）：软时限之后转纯文本实测最多再要 6 s，其余留给排队和更忙的机器
_CHILD_WALL_SECONDS = 45.0
# 全插件同时最多两个：一个慢页面不耽误下一次抓取，最坏一共占 3 GB
_CHILD_SLOTS = 2
_PIPE_CHUNK = 64 * 1024  # Linux 管道的默认容量
_UNPACK_PIECE = 64 * 1024  # 压缩的响应一次最多解出这么多（httpcore 每次从网络读的也是 64 KB）

# 标题、摘要、日期、内容类型由网页的主人决定，进回复前截到这个长度（搜索引擎展示的摘要也不到 300 字符）；
# 地址放宽，带签名的下载链接常有一两千字符
_MAX_FIELD_CHARS = 300
_MAX_URL_CHARS = 2000

# Markdown 里的第一个一级标题
_MD_TITLE_RE = re.compile(r"^[ \t]*# +(\S.*)", re.MULTILINE)

# NAT64 公知前缀（RFC 6052），低 32 位是 IPv4 地址
_NAT64_PREFIX = ipaddress.ip_network("64:ff9b::/96")

DEFAULT_ALT_TEXT_PROMPT = (
    "请用中文详细描述这张图片的内容。请留意其主题、直观感受，输出为一段平文本，"
    "如果图中有文字，请把文字复述出来。如果一共超过了1024字，请进行概括总结。"
    "请注意不要分点，就输出一段最大1024字的文本"
)

DEFAULT_SUMMARIZE_PROMPT_TEMPLATE = """你是网页抓取模块，是名为「{nickname}」的人工智能生命体的一部分。
{nickname}的人格设定：{personality}
{nickname}的表达风格：{reply_style}

你刚刚通过 fetch_url 工具抓取了 {url} 的内容，但内容太长了：当前 {total} 字符，需要压缩到 {max_length} 字符以内。
请将下面的内容总结成一份不超过 {max_length} 字符的摘要，尽量保留关键信息、数据、结论与重要链接。{focus_section}
只输出摘要正文本身，不要输出任何解释、前言或额外说明。

抓取到的内容：
{content}"""


class FetchUrlError(Exception):
    """抓取流程中可直接展示给 LLM 的可读错误。"""


# --------------------------------------------------------------------------- #
# 通用工具函数
# --------------------------------------------------------------------------- #


def _render(template: str, **values: Any) -> str:
    """一遍替换模板里的占位符，不认识的花括号原样保留。

    只扫模板一遍：填进去的网址、正文里若也有 ``{content}``，不再展开（逐个替换时，一个带几十个 ``{content}``
    的网址能把总结提示词撑到上千万字符）。
    """
    return re.sub(r"\{(\w+)\}", lambda match: str(values.get(match[1], match[0])), template)


def resolve_llm_route(
    configured: str,
    available_tasks: Sequence[str] | None,
) -> tuple[str | None, str | None]:
    """把配置值拆成 Host 的 ``task_name`` / ``model_name``。

    命中 ``llm.get_available_models()`` 任务名则走 ``task_name``；否则走 ``model_name``。
    列表不可用时按任务名，避免 SDK 2.8.1 把 ``utils``/``replyer`` 当成具体模型。
    """
    name = str(configured or "").strip()
    if not name:
        return None, None
    tasks = {str(item).strip() for item in (available_tasks or []) if str(item).strip()}
    if not tasks:
        return name, None
    if name in tasks:
        return name, None
    return None, name


def _clip(value: Any, limit: int) -> str:
    """截断外来文字，免得它撑大回复。"""
    text = str(value)
    return text if len(text) <= limit else text[:limit] + "…"


def _field(value: Any) -> str:
    """网页给的标题、摘要等：连续的空白（含换行）并成一个空格，免得伪造出说明里的另一行；再截断。"""
    # 只整理开头一段：几百万字的标题不必整个拆开
    return _clip(" ".join(str(value)[: 4 * _MAX_FIELD_CHARS].split()), _MAX_FIELD_CHARS)


def _join_url(base_url: str, link: str) -> str:
    """补全相对链接；拼不出来的（如 ``http://[your-server]/``）原样保留。"""
    try:
        return urljoin(base_url, link)
    except ValueError:
        return link


def _format_exception(exc: BaseException) -> str:
    """格式化异常为简短可读文本。"""
    message = str(exc).strip()
    return f"{type(exc).__name__}: {message}" if message else type(exc).__name__


def _normalize_image_format(fmt: str) -> str:
    """规范化图片格式名（jpg -> jpeg，统一小写）。"""
    normalized = str(fmt or "").strip().lower()
    return "jpeg" if normalized == "jpg" else normalized


def _sniff_image_mime(data: bytes) -> str:
    """根据魔数嗅探图片 MIME；WEBP 需要额外判断 RIFF 容器。"""
    for prefix, mime in _IMAGE_MAGIC_PREFIXES:
        if data.startswith(prefix):
            return mime
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    return ""


def _sanitize_alt_text(text: str) -> str:
    """清洗 alt 文本，避免破坏 Markdown 图片语法。"""
    sanitized = " ".join(str(text or "").split())
    sanitized = sanitized.replace("[", "［").replace("]", "］").replace("(", "（").replace(")", "）")
    return sanitized[:1024]


def _compose_alt_with_fetch_hint(alt: str) -> str:
    """清洗原 alt 并追加 ``_ALT_FETCH_HINT``（已含提示则不重复追加）。"""
    hint = _ALT_FETCH_HINT
    raw = str(alt or "")
    if hint in raw:
        return _sanitize_alt_text(raw)
    base = _sanitize_alt_text(raw)
    # 为 " " + hint 预留空间，避免 sanitize 截断把提示裁掉
    max_base = 1024 - len(hint) - (1 if base else 0)
    if max_base < 0:
        return hint[:1024]
    if len(base) > max_base:
        base = base[:max_base].rstrip()
    return f"{base} {hint}".strip() if base else hint


def _append_alt_fetch_hint(markdown: str) -> str:
    """为 Markdown 中每张图片的 alt 追加再次 fetch_url 的提示。"""

    def replace(match: re.Match[str]) -> str:
        title = match.group("title") or ""
        return f"![{_compose_alt_with_fetch_hint(match.group('alt'))}]({match.group('src')}{title})"

    return _MD_IMAGE_RE.sub(replace, markdown, count=_ALT_HINT_MAX_IMAGES)


def _page_notice(
    metadata: Mapping[str, str],
    *,
    requested_url: str,
    final_url: str,
    content_type: str = "",
    provider: str = "",
    from_cache: bool = False,
) -> tuple[dict[str, str], list[str]]:
    """返回 (随结果返回的元信息, 返回正文中的说明行)。网页给的文字只在这里进入回复，长度也只在这里截断。"""
    metadata = {key: _field(value) for key, value in metadata.items()}
    requested_url, final_url = _clip(requested_url, _MAX_URL_CHARS), _clip(final_url, _MAX_URL_CHARS)
    lines: list[str] = []
    if metadata.get("title"):
        lines.append(f"标题：{metadata['title']}")
    if metadata.get("description"):
        lines.append(f"摘要：{metadata['description']}")
    if metadata.get("published_at"):
        lines.append(f"发布时间：{metadata['published_at']}")
    if requested_url != final_url:
        lines.append(f"请求 URL：{requested_url}")
    lines.append(f"最终 URL：{final_url}")
    if content_type:
        lines.append(f"内容类型：{_field(content_type)}")
    if provider:
        lines.append(f"解析方式：{provider}")
    if metadata.get("note"):
        lines.append(f"注意：{metadata['note']}")
    if from_cache:
        lines.append("（命中抓取缓存）")
    return metadata, lines


def _is_private_address(address: str) -> bool:
    """判断 IP 字符串是否不是公网单播地址（内网 / 环回 / 链路本地 / 运营商级 NAT / 保留 / 多播）。"""
    try:
        ip_obj = ipaddress.ip_address(address)
    except ValueError:
        return False
    if ip_obj.version == 6:
        # IPv4 映射 / 6to4 / NAT64 按内嵌的 IPv4 判断
        embedded = ip_obj.ipv4_mapped or ip_obj.sixtofour
        if embedded is None and ip_obj in _NAT64_PREFIX:
            embedded = ipaddress.IPv4Address(int(ip_obj) & 0xFFFFFFFF)
        if embedded is not None:
            ip_obj = embedded
    return bool(
        not ip_obj.is_global
        or ip_obj.is_multicast
        or ip_obj.is_reserved
        or getattr(ip_obj, "is_site_local", False)
    )


# --------------------------------------------------------------------------- #
# 网络：SSRF 防护与正文读取
# --------------------------------------------------------------------------- #


async def _resolve_public(host: str) -> list[str]:
    """解析 host（httpx 实际要连接的 ASCII 名或 IP 字面量），任一结果不是公网地址即拒绝。"""
    if not host:
        raise FetchUrlError("无法解析目标主机名")
    try:
        infos = await asyncio.get_running_loop().getaddrinfo(host, None, type=socket.SOCK_STREAM)
    except (OSError, UnicodeError) as exc:
        raise FetchUrlError(f"域名解析失败：{host}（{_format_exception(exc)}）") from exc
    addresses = list(dict.fromkeys(str(info[4][0]) for info in infos))
    if any(_is_private_address(address) for address in addresses):
        raise FetchUrlError(
            f"目标地址 {host} 解析到内网/保留地址，已被安全策略拦截"
            "（可在配置 fetch.allow_private_networks 中放行）"
        )
    return addresses


class _GuardedTransport(httpx.AsyncBaseTransport):
    """SSRF 防护传输层：检查过的地址就是实际连接的地址，重定向的每一跳同样经过这里。

    直连时把 httpx 要用的 ASCII 主机名只解析一次，全部结果须为公网地址，然后连接这些 IP 本身；
    Host 头、TLS 的 SNI 与证书校验仍用主机名。经代理时域名由代理解析，这里只能在发出前按本机
    解析结果检查一次。
    """

    def __init__(self, proxy: str) -> None:
        self._proxy = proxy
        self._transports: dict[str, httpx.AsyncHTTPTransport] = {}

    def _proxy_for(self, url: httpx.URL) -> str:
        """传了 transport 后 httpx 不再读环境变量代理，这里按它的默认行为补上。"""
        if self._proxy:
            return self._proxy
        env = getproxies()
        proxy = env.get(url.scheme) or env.get("all") or ""
        if not proxy or proxy_bypass(url.raw_host.decode("ascii")):
            return ""
        return proxy if "://" in proxy else f"http://{proxy}"

    def _transport_for(self, proxy: str) -> httpx.AsyncHTTPTransport:
        transport = self._transports.get(proxy)
        if transport is None:
            if proxy:
                transport = httpx.AsyncHTTPTransport(proxy=proxy)
            else:
                # 直连按 IP 建连接，所以不能复用：否则为 a.example 校验过证书的连接会被拿去请求
                # 解析到同一 IP 的 b.example。max_connections=100 是 httpx 的默认值
                transport = httpx.AsyncHTTPTransport(
                    limits=httpx.Limits(max_connections=100, max_keepalive_connections=0)
                )
            self._transports[proxy] = transport
        return transport

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        host = request.url.raw_host.decode("ascii")
        addresses = await _resolve_public(host)
        proxy = self._proxy_for(request.url)
        transport = self._transport_for(proxy)
        if proxy:
            return await transport.handle_async_request(request)
        # 逐个地址尝试（没有 happy eyeballs），IPv4 在前：常见故障是 IPv6 路由丢包，
        # 先试它会每个请求都等满连接超时；没有路由的地址族则立即失败，不耽误下一个
        addresses.sort(key=lambda address: ":" in address)
        for index, address in enumerate(addresses, start=1):
            pinned = httpx.Request(
                request.method,
                request.url.copy_with(host=address),
                headers=request.headers,  # Host 头仍是原主机名
                stream=request.stream,
                extensions={**request.extensions, "sni_hostname": host},
            )
            try:
                return await transport.handle_async_request(pinned)
            except (httpx.ConnectError, httpx.ConnectTimeout):
                if index == len(addresses):
                    raise
        raise FetchUrlError(f"域名解析失败：{host}")

    async def aclose(self) -> None:
        for transport in self._transports.values():
            await transport.aclose()


class _Body(httpx.AsyncByteStream):
    """响应正文经这里交给 httpx：每一块之后让事件循环做别的事，gzip / deflate 也在这里解。

    让出是因为网络上一次读到的内容里可能有上万个单字节的分块，中间没有一次真正的等待。自己解压是因为 httpx
    的解码器一次解出多少没有上限，压缩流结束后的字节还全部攒着、每来一块整个复制一遍：一小段 gzip 后面跟没完
    没了的零，事件循环几十秒里几乎一直在忙。这里一次最多解出 ``_UNPACK_PIECE``，压缩流一结束就结束。
    """

    def __init__(self, stream: httpx.AsyncByteStream, coding: str) -> None:
        self._stream = stream
        # 31：带 gzip 头；MAX_WBITS：带 zlib 头的 deflate；coding 为空时原样交出
        wbits = {"gzip": 31, "deflate": zlib.MAX_WBITS}.get(coding)
        self._decompressor = None if wbits is None else zlib.decompressobj(wbits)
        self._try_raw = coding == "deflate"

    async def __aiter__(self) -> AsyncIterator[bytes]:
        async for chunk in self._stream:
            for piece in self._pieces(chunk):
                yield piece
                await asyncio.sleep(0)
            if self._decompressor is not None and self._decompressor.eof:
                return  # 后面的字节不留，也不再等

    def _pieces(self, chunk: bytes) -> Iterator[bytes]:
        """网络上的一块 → 要交出的内容。解压时每解一次给一段（可能是空的）。"""
        if self._decompressor is None:
            yield chunk
            return
        while True:
            try:
                piece = self._decompressor.decompress(chunk, _UNPACK_PIECE)
            except zlib.error as exc:
                if not self._try_raw:
                    raise httpx.DecodingError(str(exc)) from exc
                # 有的服务器发的 deflate 不带 zlib 头；httpx 也是第一块解不开就换成这种再试
                self._decompressor, self._try_raw = zlib.decompressobj(-zlib.MAX_WBITS), False
                continue
            self._try_raw = False
            yield piece
            chunk = self._decompressor.unconsumed_tail
            # 解满了的话，解压器里可能还有没交出的
            if self._decompressor.eof or (not chunk and len(piece) < _UNPACK_PIECE):
                return

    async def aclose(self) -> None:
        await self._stream.aclose()


async def _check_response(response: httpx.Response) -> None:
    """httpx 的响应钩子，重定向的每一跳都经过：不让正文还没轮到我们计数就在内存里膨胀。"""
    if response.has_redirect_location:
        # httpx 会把重定向的正文整个读进内存，不设上限；没有人看它，直接丢掉
        await response.stream.aclose()
        response.stream = httpx.ByteStream(b"")
        response.headers.pop("content-encoding", None)
        return
    codings = [item.strip().lower() for item in response.headers.get_list("content-encoding", split_commas=True)]
    packed = [coding for coding in codings if coding in ("gzip", "deflate")]
    # 套两层压缩时几百字节就能解出几 GB；br 与 zstd 没有请求过，解压也不限大小。其余的名字（identity、
    # aws-chunked，有的服务器误写的 none、utf-8）与空项都不是压缩，httpx 一样当作没有
    if len(packed) > 1 or {"br", "zstd"} & set(codings):
        raise httpx.DecodingError(
            f"不接受的内容编码：{_clip(', '.join(codings), _MAX_FIELD_CHARS)}", request=response.request
        )
    response.stream = _Body(response.stream, packed[0] if packed else "")
    if packed:
        del response.headers["content-encoding"]  # 已经在这里解了，httpx 不用再解


async def _read_up_to(chunks: AsyncIterator[bytes], limit: int, head: bytes = b"") -> tuple[bytes, bool]:
    """读响应正文，最多 limit 字节；head 是已经读出的开头部分。返回 (正文, 是否还有没读的)。"""
    buffer = bytearray(memoryview(head)[:limit])
    more = len(head) > limit
    if not more:
        async for chunk in chunks:
            room = limit - len(buffer)
            buffer += memoryview(chunk)[:room]
            if len(chunk) > room:
                more = True
                break
    return bytes(buffer), more


async def _read_whole(chunks: AsyncIterator[bytes], limit: int, label: str, head: bytes = b"") -> bytes:
    """读完响应正文，超过 limit 即中止（图片与 PDF 缺了后半截就没有用）。"""
    data, more = await _read_up_to(chunks, limit, head)
    if more:
        raise FetchUrlError(f"{label}超过下载大小上限（{limit} 字节），已中止下载")
    return data


def _cut_note(limit: int) -> str:
    return f"正文超过 {limit} 字节，只下载了开头部分"


# --------------------------------------------------------------------------- #
# 持久化 LRU 描述缓存
# --------------------------------------------------------------------------- #


class AltTextCache:
    """以图片字节 sha256 为键的持久化 LRU 描述缓存。

    内存中维护 LRU 顺序，落盘为插件 ``data/`` 目录下的 JSON 文件；
    写入采用延迟合并（debounce）+ 卸载时强制刷盘。
    """

    def __init__(self, path: Path, max_entries: int) -> None:
        self._path = path
        self._max_entries = max(0, max_entries)
        self._entries: OrderedDict[str, str] = OrderedDict()
        self._flush_task: asyncio.Task[None] | None = None
        self._dirty = False

    def load(self) -> None:
        """从磁盘加载缓存；文件缺失或损坏时静默从空开始。"""
        if not self._path.exists():
            return
        try:
            raw = json.loads(self._path.read_text(encoding="utf-8"))
            entries = raw.get("entries") if isinstance(raw, dict) else None
            if isinstance(entries, list):
                for item in entries:
                    if isinstance(item, list) and len(item) == 2:
                        self._entries[str(item[0])] = str(item[1])
        except Exception:
            self._entries.clear()
        self._trim()

    def get(self, key: str) -> str | None:
        """读取缓存并更新 LRU 顺序。"""
        if key not in self._entries:
            return None
        self._entries.move_to_end(key)
        return self._entries[key]

    def put(self, key: str, value: str) -> None:
        """写入缓存（自动淘汰最旧条目）并调度延迟刷盘。"""
        if self._max_entries <= 0:
            return
        self._entries[key] = value
        self._entries.move_to_end(key)
        self._trim()
        self._dirty = True
        self._schedule_flush()

    def set_max_entries(self, max_entries: int) -> None:
        """热更新缓存容量。"""
        self._max_entries = max(0, max_entries)
        self._trim()

    async def aclose(self) -> None:
        """取消挂起的延迟刷盘并立即落盘。"""
        if self._flush_task is not None:
            self._flush_task.cancel()
            self._flush_task = None
        self._flush()

    def _trim(self) -> None:
        while len(self._entries) > self._max_entries:
            self._entries.popitem(last=False)

    def _schedule_flush(self) -> None:
        if self._flush_task is not None and not self._flush_task.done():
            return
        try:
            self._flush_task = asyncio.get_running_loop().create_task(self._delayed_flush())
        except RuntimeError:
            self._flush()

    async def _delayed_flush(self) -> None:
        await asyncio.sleep(_CACHE_FLUSH_DELAY_SECONDS)
        self._flush()

    def _flush(self) -> None:
        if not self._dirty:
            return
        try:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            payload = json.dumps({"entries": list(self._entries.items())}, ensure_ascii=False)
            tmp_path = self._path.with_suffix(".tmp")
            tmp_path.write_text(payload, encoding="utf-8")
            tmp_path.replace(self._path)
            self._dirty = False
        except Exception:
            pass


def _payload_size(value: Any) -> int:
    """缓存条目大致占用的内存字节数。"""
    if isinstance(value, dict):
        return sum(_payload_size(item) for item in value.values())
    return sys.getsizeof(value)


class FetchResultCache:
    """抓取原始结果的内存 LRU 缓存（带 TTL）。

    缓存命中后仍会按 ``start_char`` / ``end_char`` 做窗口切片，以及按需执行
    VLM alt 替换与 LLM 总结，因此只缓存网络抓取后的原始 Markdown / 图片字节。
    """

    def __init__(self, max_entries: int, ttl_seconds: float) -> None:
        self._max_entries = max(0, max_entries)
        self._ttl_seconds = max(0.0, float(ttl_seconds))
        self._entries: OrderedDict[str, tuple[float, dict[str, Any]]] = OrderedDict()

    def get(self, key: str) -> dict[str, Any] | None:
        """读取未过期的缓存条目。"""
        if self._max_entries <= 0 or self._ttl_seconds <= 0:
            return None
        entry = self._entries.get(key)
        if entry is None:
            return None
        stored_at, payload = entry
        if time.monotonic() - stored_at > self._ttl_seconds:
            self._entries.pop(key, None)
            return None
        self._entries.move_to_end(key)
        return payload

    def put(self, key: str, payload: dict[str, Any]) -> None:
        """写入缓存，丢弃过期条目，并按条数与总字节数淘汰最旧条目。"""
        if self._max_entries <= 0 or self._ttl_seconds <= 0 or _payload_size(payload) > _FETCH_CACHE_MAX_BYTES:
            return
        self._drop_expired()
        self._entries[key] = (time.monotonic(), payload)
        self._entries.move_to_end(key)
        total = sum(_payload_size(entry) for _, entry in self._entries.values())
        while len(self._entries) > self._max_entries or total > _FETCH_CACHE_MAX_BYTES:
            _, (_, dropped) = self._entries.popitem(last=False)
            total -= _payload_size(dropped)

    def set_limits(self, max_entries: int, ttl_seconds: float) -> None:
        """热更新容量与 TTL。"""
        self._max_entries = max(0, max_entries)
        self._ttl_seconds = max(0.0, float(ttl_seconds))
        self._drop_expired()
        while len(self._entries) > self._max_entries:
            self._entries.popitem(last=False)

    def _drop_expired(self) -> None:
        now = time.monotonic()
        expired = [
            key
            for key, (stored_at, _) in self._entries.items()
            if now - stored_at > self._ttl_seconds
        ]
        for key in expired:
            self._entries.pop(key, None)


# --------------------------------------------------------------------------- #
# 配置版本迁移
# --------------------------------------------------------------------------- #

# 与 PluginSectionConfig.config_version 默认值保持同步
CURRENT_CONFIG_VERSION = "1.9.0"

DEFAULT_FETCH_TIMEOUT = 15.0
DEFAULT_FETCH_MAX_DOWNLOAD_SIZE = 64 * 1024 * 1024
DEFAULT_JINA_TIMEOUT = 30.0
DEFAULT_JINA_ENGINE = "browser"
DEFAULT_IMAGE_ACCEPTABLE_FORMATS = ("jpeg", "png", "gif", "webp")
DEFAULT_IMAGE_CONVERT_FORMAT = "webp"
DEFAULT_IMAGE_MAX_IMAGE_SIZE = 16 * 1024 * 1024
DEFAULT_IMAGE_MAX_DIMENSION = 4096
DEFAULT_IMAGE_QUALITY_START = 80
DEFAULT_IMAGE_QUALITY_FLOOR = 10
DEFAULT_CONTENT_MAX_LENGTH = 8192
DEFAULT_LLM_MODEL = "planner"
DEFAULT_LLM_TEMPERATURE = 0.3
DEFAULT_LLM_MAX_TOKENS = 0
DEFAULT_LLM_RPC_TIMEOUT_MS = 120_000  # llm.generate 的 cap.call RPC 超时（毫秒）；Host 默认仅 30s
# Host 对未声明 timeout_ms 的 plugin.invoke_tool / API 只等 60s。
# 本工具最坏路径串行消耗 jina 超时、本地抓取、一次 LLM 总结，再留 30s 余量。
_INVOKE_TIMEOUT_SLACK_MS = 30_000
DEFAULT_INVOKE_TIMEOUT_MS = (
    int((DEFAULT_JINA_TIMEOUT + DEFAULT_FETCH_TIMEOUT) * 1000)
    + DEFAULT_LLM_RPC_TIMEOUT_MS
    + _INVOKE_TIMEOUT_SLACK_MS
)
DEFAULT_ALT_MAX_IMAGES = 0
DEFAULT_ALT_MIN_DIMENSION = 128
DEFAULT_ALT_MODEL = "vlm"
DEFAULT_ALT_CACHE_SIZE = 1024
DEFAULT_FETCH_CACHE_ENABLED = True
DEFAULT_FETCH_CACHE_TTL_SECONDS = 30 * 60
DEFAULT_FETCH_CACHE_MAX_ENTRIES = 128

_LEGACY_DEFAULTS: dict[str, dict[str, Any]] = {
    "fetch.max_download_size": {"<1.5.0": 16 * 1024 * 1024},
    "image.max_image_size": {"<1.5.0": 2 * 1024 * 1024},
    "image.max_dimension": {"<1.5.0": 2048},
    "alt_text.max_images": {"<1.8.0": 3},
    "alt_text.image.max_image_size": {"1.3.0": 512 * 1024},
    "alt_text.image.max_dimension": {"1.3.0": 1024, "1.4.0": 1024},
    "alt_text.image.animated_policy": {"1.3.0": "first_frame", "1.4.0": "first_frame"},
}

_CURRENT_DEFAULTS: dict[str, Any] = {
    "plugin.always_visible_for_planner": False,
    "fetch.timeout": DEFAULT_FETCH_TIMEOUT,
    "fetch.user_agent": DEFAULT_USER_AGENT,
    "fetch.max_download_size": DEFAULT_FETCH_MAX_DOWNLOAD_SIZE,
    "fetch.allow_private_networks": False,
    "jina.enabled": True,
    "jina.timeout": DEFAULT_JINA_TIMEOUT,
    "jina.engine": DEFAULT_JINA_ENGINE,
    "jina.with_generated_alt": True,
    "image.acceptable_formats": list(DEFAULT_IMAGE_ACCEPTABLE_FORMATS),
    "image.convert_format": DEFAULT_IMAGE_CONVERT_FORMAT,
    "image.max_image_size": DEFAULT_IMAGE_MAX_IMAGE_SIZE,
    "image.max_dimension": DEFAULT_IMAGE_MAX_DIMENSION,
    "image.quality_start": DEFAULT_IMAGE_QUALITY_START,
    "image.quality_floor": DEFAULT_IMAGE_QUALITY_FLOOR,
    "content.max_content_length": DEFAULT_CONTENT_MAX_LENGTH,
    "content.llm_summarize": True,
    "llm.model": DEFAULT_LLM_MODEL,
    "llm.temperature": DEFAULT_LLM_TEMPERATURE,
    "llm.max_tokens": DEFAULT_LLM_MAX_TOKENS,
    "llm.summarize_prompt_template": DEFAULT_SUMMARIZE_PROMPT_TEMPLATE,
    "alt_text.max_images": DEFAULT_ALT_MAX_IMAGES,
    "alt_text.min_dimension": DEFAULT_ALT_MIN_DIMENSION,
    "alt_text.model": DEFAULT_ALT_MODEL,
    "alt_text.prompt": DEFAULT_ALT_TEXT_PROMPT,
    "alt_text.cache_size": DEFAULT_ALT_CACHE_SIZE,
    "cache.enabled": DEFAULT_FETCH_CACHE_ENABLED,
    "cache.ttl_seconds": DEFAULT_FETCH_CACHE_TTL_SECONDS,
    "cache.max_entries": DEFAULT_FETCH_CACHE_MAX_ENTRIES,
    "alt_text.image.target_image_size": 1024 * 1024,
    "alt_text.image.max_dimension": 2048,
    "alt_text.image.max_quality": 80,
    "alt_text.image.min_quality": 10,
    "alt_text.image.animated_policy": "keep_animated",
    "alt_text.image.max_animation_frames": 512,
    "alt_text.image.convert_format": "webp",
}

# 1.6.0 迁移时保留语义性空值，不还原为占位
_STRIP_SKIP_PATHS = frozenset({
    "fetch.proxy",
    "fetch.cookies",
    "jina.api_key",
})

# 与旧版 config.toml 写死的默认模板比对后还原为 ""
_STRIP_TO_EMPTY_STRING_PATHS = frozenset({
    "llm.summarize_prompt_template",
    "alt_text.prompt",
})


def _placeholder_for_baked_default(dotted: str, baked: Any) -> Any:
    if dotted in _STRIP_TO_EMPTY_STRING_PATHS:
        return ""
    return None


def _strip_baked_defaults_to_placeholders(config: dict[str, Any]) -> tuple[dict[str, Any], bool, list[str]]:
    """将仍等于 1.5.0 写死默认值的字段还原为占位空值，便于升级后跟随代码内置默认。"""
    notes: list[str] = []
    changed = False
    for dotted, baked in _CURRENT_DEFAULTS.items():
        if dotted in _STRIP_SKIP_PATHS:
            continue
        current = _get_nested_config(config, dotted)
        if current is _CONFIG_MISSING or current != baked:
            continue
        placeholder = _placeholder_for_baked_default(dotted, baked)
        _set_nested_config(config, dotted, placeholder)
        notes.append(f"{dotted}: 已还原为占位默认")
        changed = True
    return config, changed, notes


def _migrate_legacy_baked_defaults(config: dict[str, Any]) -> tuple[dict[str, Any], bool]:
    """config_version 已为最新但字段仍写死旧默认时，再次还原为占位。"""
    migrated, changed, _ = _strip_baked_defaults_to_placeholders(config)
    if changed:
        plugin_section = migrated.get("plugin")
        if isinstance(plugin_section, dict):
            plugin_section["config_version"] = CURRENT_CONFIG_VERSION
    return migrated, changed


class _ConfigMissing:
    pass


_CONFIG_MISSING = _ConfigMissing()


def _config_version_tuple(version: str) -> tuple[int, ...]:
    parts: list[int] = []
    for piece in str(version or "0").split("."):
        try:
            parts.append(int(piece))
        except ValueError:
            parts.append(0)
    return tuple(parts)


def _config_version_less_than(left: str, right: str) -> bool:
    return _config_version_tuple(left) < _config_version_tuple(right)


def _get_nested_config(config: dict[str, Any], dotted: str) -> Any:
    node: Any = config
    for key in dotted.split("."):
        if not isinstance(node, dict) or key not in node:
            return _CONFIG_MISSING
        node = node[key]
    return node


def _set_nested_config(config: dict[str, Any], dotted: str, value: Any) -> None:
    keys = dotted.split(".")
    node = config
    for key in keys[:-1]:
        child = node.get(key)
        if not isinstance(child, dict):
            child = {}
            node[key] = child
        node = child
    node[keys[-1]] = value


def _reset_if_legacy_default(
    config: dict[str, Any],
    dotted: str,
    *,
    before_version: str,
    new_value: Any,
    notes: list[str],
) -> None:
    current = _get_nested_config(config, dotted)
    if current is _CONFIG_MISSING:
        return
    legacy_map = _LEGACY_DEFAULTS.get(dotted, {})
    old_default = legacy_map.get(before_version) or legacy_map.get(f"<{before_version}")
    if old_default is None or current != old_default:
        return
    _set_nested_config(config, dotted, new_value)
    notes.append(f"{dotted}: {old_default!r} -> {new_value!r}")


def _rename_alt_image_field_if_present(
    config: dict[str, Any],
    section: str,
    old_key: str,
    new_key: str,
    notes: list[str],
) -> None:
    section_data = config.get(section)
    if not isinstance(section_data, dict):
        return
    nested = section_data.get("image")
    if not isinstance(nested, dict) or old_key not in nested or new_key in nested:
        return
    nested[new_key] = nested.pop(old_key)
    notes.append(f"{section}.image.{old_key} 重命名为 {new_key}")


def _migrate_plugin_config_data(config: dict[str, Any], from_version: str) -> tuple[dict[str, Any], list[str]]:
    notes: list[str] = []
    if not _config_version_less_than(from_version, CURRENT_CONFIG_VERSION):
        return config, notes

    if _config_version_less_than(from_version, "1.4.0"):
        _rename_alt_image_field_if_present(config, "alt_text", "max_image_size", "target_image_size", notes)
        _rename_alt_image_field_if_present(config, "alt_text", "quality_start", "max_quality", notes)
        _rename_alt_image_field_if_present(config, "alt_text", "quality_floor", "min_quality", notes)

    if _config_version_less_than(from_version, "1.5.0"):
        _reset_if_legacy_default(
            config,
            "fetch.max_download_size",
            before_version="1.5.0",
            new_value=_CURRENT_DEFAULTS["fetch.max_download_size"],
            notes=notes,
        )
        _reset_if_legacy_default(
            config,
            "image.max_image_size",
            before_version="1.5.0",
            new_value=_CURRENT_DEFAULTS["image.max_image_size"],
            notes=notes,
        )
        _reset_if_legacy_default(
            config,
            "image.max_dimension",
            before_version="1.5.0",
            new_value=_CURRENT_DEFAULTS["image.max_dimension"],
            notes=notes,
        )
        image_section = config.get("image")
        if isinstance(image_section, dict):
            for obsolete in ("animated_policy", "max_animation_frames"):
                if obsolete in image_section:
                    image_section.pop(obsolete, None)
                    notes.append(f"image.{obsolete}: 已移除（动图策略仅保留在 alt_text.image）")

        alt_section = config.get("alt_text")
        if isinstance(alt_section, dict):
            nested = alt_section.get("image")
            if not isinstance(nested, dict):
                nested = {}
                alt_section["image"] = nested
            if "max_image_size" in nested and "target_image_size" not in nested:
                nested["target_image_size"] = nested.pop("max_image_size")
                notes.append("alt_text.image.max_image_size 重命名为 target_image_size")
            if "quality_start" in nested and "max_quality" not in nested:
                nested["max_quality"] = nested.pop("quality_start")
                notes.append("alt_text.image.quality_start 重命名为 max_quality")
            if "quality_floor" in nested and "min_quality" not in nested:
                nested["min_quality"] = nested.pop("quality_floor")
                notes.append("alt_text.image.quality_floor 重命名为 min_quality")
            if nested.get("target_image_size") == 512 * 1024:
                nested["target_image_size"] = _CURRENT_DEFAULTS["alt_text.image.target_image_size"]
                notes.append("alt_text.image.target_image_size: 512KB -> 1MB（仍为旧默认）")
            if nested.get("animated_policy") == "first_frame":
                nested["animated_policy"] = _CURRENT_DEFAULTS["alt_text.image.animated_policy"]
                notes.append("alt_text.image.animated_policy: first_frame -> keep_animated")
            if nested.get("max_dimension") == 1024:
                nested["max_dimension"] = _CURRENT_DEFAULTS["alt_text.image.max_dimension"]
                notes.append("alt_text.image.max_dimension: 1024 -> 2048（仍为旧默认）")

    if _config_version_less_than(from_version, "1.6.0"):
        _, strip_changed, strip_notes = _strip_baked_defaults_to_placeholders(config)
        notes.extend(strip_notes)

    if _config_version_less_than(from_version, "1.8.0"):
        # 旧默认 3 → 占位 None（生效默认改为 0，关闭自动 VLM alt，缩短单次工具耗时）
        current_max_images = _get_nested_config(config, "alt_text.max_images")
        if current_max_images is not _CONFIG_MISSING and current_max_images == 3:
            _set_nested_config(config, "alt_text.max_images", None)
            notes.append("alt_text.max_images: 3 -> None（默认改为 0，关闭自动 VLM 描述）")

    if _config_version_less_than(from_version, "1.9.0"):
        # 新增可选 llm.rpc_timeout_ms；留空即跟随 120s 默认，无需迁移字段值
        pass

    plugin_section = config.get("plugin")
    if isinstance(plugin_section, dict):
        plugin_section["config_version"] = CURRENT_CONFIG_VERSION

    return config, notes


def _normalize_fetch_url_config(
    raw_config: Mapping[str, Any] | None,
    default_config: Mapping[str, Any],
) -> tuple[dict[str, Any], bool, list[str]]:
    raw: dict[str, Any] = dict(raw_config) if isinstance(raw_config, Mapping) else {}
    if not raw:
        merged = rebuild_plugin_config_data(default_config, {})
        return merged, True, ["空配置，已填充全部默认值"]

    from_version = extract_plugin_config_version(raw)
    latest_version = extract_plugin_config_version(default_config)

    if _config_version_less_than(from_version, latest_version):
        working = rebuild_plugin_config_data(default_config, raw)
        working, notes = _migrate_plugin_config_data(working, from_version)
        return working, True, notes

    working, changed = merge_plugin_config_data(default_config, raw)
    return working, changed, []


# --------------------------------------------------------------------------- #
# 配置模型
# --------------------------------------------------------------------------- #


class PluginSectionConfig(PluginConfigBase):
    """插件基础配置。"""

    __ui_label__ = "插件"
    __ui_icon__ = "package"
    __ui_order__ = 0

    enabled: bool = Field(default=True, description="是否启用插件")
    config_version: str = Field(default=CURRENT_CONFIG_VERSION, description="配置版本")
    always_visible_for_planner: bool | None = Field(
        default=None,
        json_schema_extra={"placeholder": "false"},
        description=(
            "是否让 fetch_url 工具始终对 Planner 可见（等同 core_tool）。"
            "开启后无需 tool_search 即可直接调用；修改后需重新加载插件才能生效。"
        ),
    )


class FetchSectionConfig(PluginConfigBase):
    """HTTP 抓取相关配置。"""

    __ui_label__ = "抓取"
    __ui_icon__ = "globe"
    __ui_order__ = 1

    timeout: float | None = Field(
        default=None,
        json_schema_extra={"placeholder": "15.0"},
        description="直接抓取 URL 的单次读写超时（秒）；一次直接抓取的总时限为它的 2 倍，最多 45 秒。",
    )
    proxy: str = Field(
        default="",
        description="抓取内容时使用的代理地址（例如 http://127.0.0.1:7890）；留空表示不使用代理。",
    )
    user_agent: str | None = Field(
        default=None,
        json_schema_extra={"placeholder": DEFAULT_USER_AGENT},
        description="抓取时使用的 User-Agent。",
    )
    max_download_size: int | None = Field(
        default=None,
        json_schema_extra={"placeholder": str(DEFAULT_FETCH_MAX_DOWNLOAD_SIZE)},
        description="单次下载的最大字节数（默认 64 MB），超过即中止并报错。网页 / 文本正文超过 4 MB 时只取开头。",
    )
    allow_private_networks: bool | None = Field(
        default=None,
        json_schema_extra={"placeholder": "false"},
        description="是否允许抓取内网 / 环回 / 保留地址。默认关闭（SSRF 防护），仅在确有需要时开启。",
    )
    cookies: str = Field(
        default="",
        description="对所有域名发送的全局 Cookie 字符串（例如 key1=value1; key2=value2）。请勿提交到版本库。",
    )
    domain_cookies: dict[str, str] = Field(
        default_factory=dict,
        description=(
            "按域名配置的 Cookie，键为域名（匹配自身及子域名），值为 Cookie 字符串。"
            "直接抓取时通过 Cookie 头发送，jina 抓取时通过 X-Set-Cookie 转发。请勿提交到版本库。"
        ),
    )


class JinaSectionConfig(PluginConfigBase):
    """jina.ai Reader 相关配置。"""

    __ui_label__ = "Jina Reader"
    __ui_icon__ = "book-open"
    __ui_order__ = 2

    enabled: bool | None = Field(
        default=None,
        json_schema_extra={"placeholder": "true"},
        description="是否优先使用 jina.ai Reader 抓取非图片内容（支持网页 / PDF，质量更好）。",
    )
    api_key: str = Field(
        default="",
        description="jina.ai API Key（可选）。不填也能用但有更严格的频率限制。请勿提交到版本库。",
    )
    timeout: float | None = Field(
        default=None,
        json_schema_extra={"placeholder": "30.0"},
        description="jina.ai 整次请求的时限（秒）。超时视为提供方故障，自动回退到本地 markdownify 抓取。",
    )
    engine: str | None = Field(
        default=None,
        json_schema_extra={"placeholder": DEFAULT_JINA_ENGINE},
        description="jina.ai 渲染引擎（X-Engine 头），browser 渲染质量最好；留空表示由 jina 自动选择。",
    )
    with_generated_alt: bool | None = Field(
        default=None,
        json_schema_extra={"placeholder": "true"},
        description=(
            "是否在配置了 jina API Key 时让 jina 为缺失 alt 的图片生成描述"
            "（X-With-Generated-Alt 头）。未配置 API Key 时不会发送该头。"
        ),
    )


class ImageSectionConfig(PluginConfigBase):
    """直接抓取图片 URL 时的入站转码 / 预处理配置。"""

    __ui_label__ = "图片"
    __ui_icon__ = "image"
    __ui_order__ = 3

    acceptable_formats: list[str] | None = Field(
        default=None,
        json_schema_extra={"placeholder": json.dumps(list(DEFAULT_IMAGE_ACCEPTABLE_FORMATS))},
        description="可直接原样回传的图片格式；不在列表内或超过 max_image_size 时触发预处理编码。",
    )
    convert_format: str | None = Field(
        default=None,
        json_schema_extra={"placeholder": DEFAULT_IMAGE_CONVERT_FORMAT},
        description="预处理编码的目标格式，可选 webp / jpeg / png / gif。",
    )
    max_image_size: int | None = Field(
        default=None,
        json_schema_extra={"placeholder": str(DEFAULT_IMAGE_MAX_IMAGE_SIZE)},
        description=(
            "原样回传的体积上限（默认 16 MB）。超过则无论格式一律按 convert_format 预处理编码，"
            "并以该值为体积压缩目标；不支持格式转码时同理。"
        ),
    )
    max_dimension: int | None = Field(
        default=None,
        json_schema_extra={"placeholder": str(DEFAULT_IMAGE_MAX_DIMENSION)},
        description="原样回传的最长边上限（像素，默认 4096）；超过则触发预处理编码，编码时也会预缩到该尺寸。",
    )
    quality_start: int | None = Field(
        default=None,
        json_schema_extra={"placeholder": str(DEFAULT_IMAGE_QUALITY_START)},
        description="预处理编码时 webp / jpeg 的初始质量。",
    )
    quality_floor: int | None = Field(
        default=None,
        json_schema_extra={"placeholder": str(DEFAULT_IMAGE_QUALITY_FLOOR)},
        description="预处理编码时 webp / jpeg 的最低质量；到达下限仍超标时改为缩小图片尺寸。",
    )


class ContentSectionConfig(PluginConfigBase):
    """文本内容长度相关配置。"""

    __ui_label__ = "内容"
    __ui_icon__ = "file-text"
    __ui_order__ = 4

    max_content_length: int | None = Field(
        default=None,
        json_schema_extra={"placeholder": str(DEFAULT_CONTENT_MAX_LENGTH)},
        description="单次返回文本内容的最大字符数；超过时按 llm_summarize 设置进行总结或截断。",
    )
    llm_summarize: bool | None = Field(
        default=None,
        json_schema_extra={"placeholder": "true"},
        description="超长内容是否默认调用 LLM 总结；关闭后超长内容一律截断。",
    )


class LLMSectionConfig(PluginConfigBase):
    """LLM 总结相关配置。"""

    __ui_label__ = "LLM 总结"
    __ui_icon__ = "sparkles"
    __ui_order__ = 5

    model: str | None = Field(
        default=None,
        json_schema_extra={"placeholder": DEFAULT_LLM_MODEL},
        description="总结时使用的 LLM 模型任务名（planner / replyer 等 Host 任务名，不是原始模型 ID）。",
    )
    temperature: float | None = Field(
        default=None,
        json_schema_extra={"placeholder": str(DEFAULT_LLM_TEMPERATURE)},
        description="总结时的采样温度。",
    )
    max_tokens: int | None = Field(
        default=None,
        json_schema_extra={"placeholder": str(DEFAULT_LLM_MAX_TOKENS)},
        description=(
            "总结 LLM 调用的最大 token 数；0 表示自动按 max_content_length 的四倍计算。"
            "若小于 max_content_length 会在日志中告警，输出可能被截断。"
        ),
    )
    rpc_timeout_ms: int | None = Field(
        default=None,
        json_schema_extra={"placeholder": str(DEFAULT_LLM_RPC_TIMEOUT_MS)},
        description=(
            "本插件所有 llm.generate 调用的 cap.call RPC 超时（毫秒）。"
            "内容总结与 VLM 图片描述共用；留空默认 120000（120 秒）。Host 未指定时默认仅 30 秒。"
        ),
    )
    summarize_prompt_template: str = Field(
        default="",
        description=(
            "总结提示词模板。占位符：{nickname}、{personality}、{reply_style}、{url}、"
            "{total}、{max_length}、{focus_section}、{content}。"
        ),
    )


class AltTextImageSectionConfig(PluginConfigBase):
    """VLM alt 图片描述前的图片转码 / 压缩配置（与 ``[image]`` 独立，共用同一压缩管道）。"""

    __ui_label__ = "VLM 图片压缩"
    __ui_icon__ = "image"
    __ui_order__ = 0

    convert_format: str | None = Field(
        default=None,
        json_schema_extra={"placeholder": DEFAULT_IMAGE_CONVERT_FORMAT},
        description="送入 VLM 前的转换目标格式，可选 webp / jpeg / png / gif。",
    )
    target_image_size: int | None = Field(
        default=None,
        json_schema_extra={"placeholder": str(1024 * 1024)},
        description="体积估算算法的目标字节数（默认 1 MB）；输出允许在目标附近上下浮动。",
    )
    max_dimension: int | None = Field(
        default=None,
        json_schema_extra={"placeholder": "2048"},
        description="压缩时的最长边上限（像素）；超大图会先缩到该尺寸再做体积估算编码。",
    )
    max_quality: int | None = Field(
        default=None,
        json_schema_extra={"placeholder": "80"},
        description="webp / jpeg 压缩的最高质量（体积估算起点）。",
    )
    min_quality: int | None = Field(
        default=None,
        json_schema_extra={"placeholder": "10"},
        description="webp / jpeg 压缩的最低质量；到达下限仍超标时改为缩小图片尺寸。",
    )
    animated_policy: str | None = Field(
        default=None,
        json_schema_extra={"placeholder": "keep_animated"},
        description=(
            "动图处理策略，语义与 [image] 相同；"
            "VLM 路径始终 force_compress，skip 策略也不会原样放行。"
        ),
    )
    max_animation_frames: int | None = Field(
        default=None,
        json_schema_extra={"placeholder": "512"},
        description="保留动画时的帧数上限，超过则退化为首帧静态图；0 表示不限制。",
    )


class AltTextSectionConfig(PluginConfigBase):
    """VLM 图片描述（alt 文本替换）相关配置。"""

    __ui_label__ = "图片描述"
    __ui_icon__ = "eye"
    __ui_order__ = 6

    max_images: int | None = Field(
        default=None,
        json_schema_extra={"placeholder": str(DEFAULT_ALT_MAX_IMAGES)},
        description=(
            "每次抓取最多用 VLM 描述的图片数量；页面图片超过该值时优先描述最大的几张"
            "（按 HEAD Content-Length 排序）。0 表示关闭 VLM 描述（保留 jina / 原始 alt，"
            "并为每张图的 alt 追加再次 fetch_url 的提示；默认关闭以缩短单次工具耗时）。"
        ),
    )
    min_dimension: int | None = Field(
        default=None,
        json_schema_extra={"placeholder": str(DEFAULT_ALT_MIN_DIMENSION)},
        description="参与 VLM 描述的图片最短边下限（像素），用于跳过图标 / Logo。",
    )
    model: str | None = Field(
        default=None,
        json_schema_extra={"placeholder": DEFAULT_ALT_MODEL},
        description="生成图片描述使用的模型任务名（默认 Host 的 vlm 任务）。",
    )
    prompt: str = Field(
        default="",
        description="生成图片描述的提示词。",
    )
    cache_size: int | None = Field(
        default=None,
        json_schema_extra={"placeholder": str(DEFAULT_ALT_CACHE_SIZE)},
        description="持久化描述缓存的条目上限（LRU，按图片内容哈希命中），0 表示不缓存。",
    )
    image: AltTextImageSectionConfig = Field(default_factory=AltTextImageSectionConfig)


class CacheSectionConfig(PluginConfigBase):
    """抓取原始结果内存缓存。"""

    __ui_label__ = "抓取缓存"
    __ui_icon__ = "database"
    __ui_order__ = 7

    enabled: bool | None = Field(
        default=None,
        json_schema_extra={"placeholder": "true"},
        description="是否缓存抓取原始结果（Markdown / 图片字节），减少重复网络请求。",
    )
    ttl_seconds: int | None = Field(
        default=None,
        json_schema_extra={"placeholder": str(DEFAULT_FETCH_CACHE_TTL_SECONDS)},
        description="缓存条目存活时间（秒），默认 30 分钟；0 表示关闭 TTL（等同关闭缓存）。",
    )
    max_entries: int | None = Field(
        default=None,
        json_schema_extra={"placeholder": str(DEFAULT_FETCH_CACHE_MAX_ENTRIES)},
        description="内存中最多保留的缓存条目数，超出时淘汰最久未使用的条目。",
    )


class FetchUrlConfig(PluginConfigBase):
    """插件完整配置。"""

    plugin: PluginSectionConfig = Field(default_factory=PluginSectionConfig)
    fetch: FetchSectionConfig = Field(default_factory=FetchSectionConfig)
    jina: JinaSectionConfig = Field(default_factory=JinaSectionConfig)
    image: ImageSectionConfig = Field(default_factory=ImageSectionConfig)
    content: ContentSectionConfig = Field(default_factory=ContentSectionConfig)
    llm: LLMSectionConfig = Field(default_factory=LLMSectionConfig)
    alt_text: AltTextSectionConfig = Field(default_factory=AltTextSectionConfig)
    cache: CacheSectionConfig = Field(default_factory=CacheSectionConfig)



def _annotation_allows_none(annotation: Any) -> bool:
    """判断类型注解是否允许 ``None``（如 ``int | None``）。"""
    origin = get_origin(annotation)
    if origin is Union or origin is UnionType:
        return type(None) in get_args(annotation)
    return annotation is type(None)


def _unwrap_optional_annotation(annotation: Any) -> Any:
    """剥掉 ``X | None``，返回内层类型。"""
    origin = get_origin(annotation)
    if origin is Union or origin is UnionType:
        args = [item for item in get_args(annotation) if item is not type(None)]
        if len(args) == 1:
            return args[0]
    return annotation


def _coerce_webui_blank_optionals(data: Any, model: type[Any]) -> Any:
    """WebUI 清空 Optional 字段会提交空字符串；转为 None 以便跟随内置默认。"""
    if not isinstance(data, Mapping):
        return data
    model_fields = getattr(model, "model_fields", None)
    if not isinstance(model_fields, dict):
        return dict(data)
    cleaned = dict(data)
    for name, field_info in model_fields.items():
        if name not in cleaned:
            continue
        value = cleaned[name]
        annotation = field_info.annotation
        inner = _unwrap_optional_annotation(annotation)
        if hasattr(inner, "model_fields") and isinstance(value, Mapping):
            cleaned[name] = _coerce_webui_blank_optionals(value, inner)
            continue
        origin = get_origin(inner)
        if origin is list and isinstance(value, list):
            args = get_args(inner)
            item_type = args[0] if args else None
            if item_type is not None and hasattr(item_type, "model_fields"):
                cleaned[name] = [
                    _coerce_webui_blank_optionals(item, item_type) if isinstance(item, Mapping) else item
                    for item in value
                ]
            continue
        if isinstance(value, str) and not value.strip() and _annotation_allows_none(annotation):
            cleaned[name] = None
    return cleaned


def _strip_none_deep(value: Any) -> Any:
    """递归移除 ``None``，避免 Runner/WebUI 用 tomlkit 落盘时 ConvertError。"""
    if isinstance(value, dict):
        cleaned: dict[str, Any] = {}
        for key, nested in value.items():
            if nested is None:
                continue
            stripped = _strip_none_deep(nested)
            if stripped is None:
                continue
            cleaned[key] = stripped
        return cleaned
    if isinstance(value, list):
        return [_strip_none_deep(item) for item in value if item is not None]
    return value


def _dump_config_for_persist(config: Mapping[str, Any]) -> dict[str, Any]:
    """生成可写回 config.toml 的配置（tomlkit 不支持 ``None``）。"""
    validated = validate_plugin_config(FetchUrlConfig, config)
    dumped = validated.model_dump(mode="python", exclude_none=True)
    return _strip_none_deep(dumped)


# --------------------------------------------------------------------------- #
# 配置解析（空值 = 使用代码内置默认，便于版本升级后自动跟随新默认）
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class EffectiveFetchUrlConfig:
    """运行时生效的插件配置（已解析占位空值）。"""

    always_visible_for_planner: bool
    timeout: float
    user_agent: str
    max_download_size: int
    allow_private_networks: bool
    jina_enabled: bool
    jina_timeout: float
    jina_engine: str
    jina_generated_alt: bool
    acceptable_formats: frozenset[str]
    convert_format: str
    max_image_size: int
    max_dimension: int
    quality_start: int
    quality_floor: int
    max_content_length: int
    llm_summarize: bool
    llm_model: str
    llm_temperature: float
    llm_max_tokens: int
    llm_rpc_timeout_ms: int
    summarize_template: str
    alt_max_images: int
    alt_min_dimension: int
    alt_model: str
    alt_prompt: str
    alt_cache_size: int
    alt_image_convert_format: str
    alt_image_target_size: int
    alt_image_max_dimension: int
    alt_image_max_quality: int
    alt_image_min_quality: int
    alt_image_animated_policy: str
    alt_image_max_animation_frames: int
    fetch_cache_enabled: bool
    fetch_cache_ttl_seconds: int
    fetch_cache_max_entries: int


def _effective_bool(value: bool | None, default: bool) -> bool:
    if value is None:
        return default
    return bool(value)


def _effective_str(value: str | None, default: str) -> str:
    if value is None or not str(value).strip():
        return default
    return str(value).strip()


def _effective_float(value: float | None, default: float, *, minimum: float = 0.0) -> float:
    if value is None:
        return default
    return max(minimum, float(value))


def _effective_int(value: int | None, default: int, *, minimum: int = 0) -> int:
    if value is None:
        return default
    return max(minimum, int(value))


def _effective_jina_engine(value: str | None) -> str:
    if value is None:
        return DEFAULT_JINA_ENGINE
    return str(value).strip()


def resolve_effective_fetch_url_config(cfg: FetchUrlConfig) -> EffectiveFetchUrlConfig:
    image = cfg.image
    formats = {_normalize_image_format(fmt) for fmt in (image.acceptable_formats or DEFAULT_IMAGE_ACCEPTABLE_FORMATS)}
    acceptable = frozenset(fmt for fmt in formats if fmt) or frozenset(DEFAULT_IMAGE_ACCEPTABLE_FORMATS)
    convert_format = _normalize_image_format(image.convert_format or DEFAULT_IMAGE_CONVERT_FORMAT)
    if convert_format not in {"webp", "jpeg", "png", "gif"}:
        convert_format = DEFAULT_IMAGE_CONVERT_FORMAT

    alt_image = cfg.alt_text.image
    alt_convert = _normalize_image_format(alt_image.convert_format or DEFAULT_IMAGE_CONVERT_FORMAT)
    if alt_convert not in {"webp", "jpeg", "png", "gif"}:
        alt_convert = DEFAULT_IMAGE_CONVERT_FORMAT
    alt_animated_policy = (alt_image.animated_policy or "keep_animated").strip().lower()
    if alt_animated_policy not in _VALID_ANIMATED_POLICIES:
        alt_animated_policy = "keep_animated"

    quality_start = min(100, max(1, _effective_int(image.quality_start, DEFAULT_IMAGE_QUALITY_START, minimum=1)))
    quality_floor = min(quality_start, max(1, _effective_int(image.quality_floor, DEFAULT_IMAGE_QUALITY_FLOOR, minimum=1)))
    alt_max_quality = min(100, max(1, _effective_int(alt_image.max_quality, 80, minimum=1)))
    alt_min_quality = min(
        alt_max_quality, max(1, _effective_int(alt_image.min_quality, 10, minimum=1))
    )

    user_agent = (cfg.fetch.user_agent or DEFAULT_USER_AGENT).strip() or DEFAULT_USER_AGENT

    return EffectiveFetchUrlConfig(
        always_visible_for_planner=_effective_bool(cfg.plugin.always_visible_for_planner, False),
        timeout=_effective_float(cfg.fetch.timeout, DEFAULT_FETCH_TIMEOUT, minimum=1.0),
        user_agent=user_agent,
        max_download_size=_effective_int(cfg.fetch.max_download_size, DEFAULT_FETCH_MAX_DOWNLOAD_SIZE, minimum=1024),
        allow_private_networks=_effective_bool(cfg.fetch.allow_private_networks, False),
        jina_enabled=_effective_bool(cfg.jina.enabled, True),
        jina_timeout=_effective_float(cfg.jina.timeout, DEFAULT_JINA_TIMEOUT, minimum=1.0),
        jina_engine=_effective_jina_engine(cfg.jina.engine),
        jina_generated_alt=_effective_bool(cfg.jina.with_generated_alt, True),
        acceptable_formats=acceptable,
        convert_format=convert_format,
        max_image_size=_effective_int(cfg.image.max_image_size, DEFAULT_IMAGE_MAX_IMAGE_SIZE, minimum=8 * 1024),
        max_dimension=_effective_int(cfg.image.max_dimension, DEFAULT_IMAGE_MAX_DIMENSION, minimum=64),
        quality_start=quality_start,
        quality_floor=quality_floor,
        max_content_length=_effective_int(cfg.content.max_content_length, DEFAULT_CONTENT_MAX_LENGTH, minimum=256),
        llm_summarize=_effective_bool(cfg.content.llm_summarize, True),
        llm_model=_effective_str(cfg.llm.model, DEFAULT_LLM_MODEL),
        llm_temperature=float(cfg.llm.temperature if cfg.llm.temperature is not None else DEFAULT_LLM_TEMPERATURE),
        llm_max_tokens=max(0, _effective_int(cfg.llm.max_tokens, DEFAULT_LLM_MAX_TOKENS)),
        llm_rpc_timeout_ms=_effective_int(cfg.llm.rpc_timeout_ms, DEFAULT_LLM_RPC_TIMEOUT_MS, minimum=1),
        summarize_template=cfg.llm.summarize_prompt_template or DEFAULT_SUMMARIZE_PROMPT_TEMPLATE,
        alt_max_images=max(0, _effective_int(cfg.alt_text.max_images, DEFAULT_ALT_MAX_IMAGES)),
        alt_min_dimension=max(1, _effective_int(cfg.alt_text.min_dimension, DEFAULT_ALT_MIN_DIMENSION, minimum=1)),
        alt_model=_effective_str(cfg.alt_text.model, DEFAULT_ALT_MODEL),
        alt_prompt=cfg.alt_text.prompt or DEFAULT_ALT_TEXT_PROMPT,
        alt_cache_size=max(0, _effective_int(cfg.alt_text.cache_size, DEFAULT_ALT_CACHE_SIZE)),
        alt_image_convert_format=alt_convert,
        alt_image_target_size=max(8 * 1024, _effective_int(alt_image.target_image_size, 1024 * 1024, minimum=8 * 1024)),
        alt_image_max_dimension=max(64, _effective_int(alt_image.max_dimension, 2048, minimum=64)),
        alt_image_max_quality=alt_max_quality,
        alt_image_min_quality=alt_min_quality,
        alt_image_animated_policy=alt_animated_policy,
        alt_image_max_animation_frames=max(
            0, _effective_int(alt_image.max_animation_frames, 512)
        ),
        fetch_cache_enabled=_effective_bool(cfg.cache.enabled, DEFAULT_FETCH_CACHE_ENABLED),
        fetch_cache_ttl_seconds=max(
            0, _effective_int(cfg.cache.ttl_seconds, DEFAULT_FETCH_CACHE_TTL_SECONDS)
        ),
        fetch_cache_max_entries=max(
            0, _effective_int(cfg.cache.max_entries, DEFAULT_FETCH_CACHE_MAX_ENTRIES)
        ),
    )


# --------------------------------------------------------------------------- #
# LRS Procedure provider（可选集成）
# --------------------------------------------------------------------------- #

FETCH_PROCEDURE_ID = "fetch_url.fetch"
FETCH_PROVIDER_PLUGIN_ID = "com.0-hz.fetch-url"

FETCH_PROCEDURE_DEFINITION: dict[str, Any] = {
    "procedure_id": FETCH_PROCEDURE_ID,
    "version": "1",
    "display_name": "抓取网页全文",
    "description": (
        "抓取 http/https URL；网页和 PDF 返回 Markdown，图片返回文字描述。"
        "支持字符窗口、超长内容总结或截断。"
    ),
    "arguments_schema": {
        "type": "object",
        "additionalProperties": False,
        "properties": {
            "url": {"type": "string", "minLength": 1, "maxLength": 8192},
            "start_char": {"type": "integer", "minimum": 0, "default": 0},
            "end_char": {"type": "integer", "minimum": -1, "default": -1},
            "on_exceed": {
                "type": "string",
                "enum": ["summarize", "truncate"],
                "default": "summarize",
            },
            "summary_focus": {"type": "string", "maxLength": 2000, "default": ""},
        },
        "required": ["url"],
    },
    "result_schema": {"type": "object"},
    "idempotent": True,
    "timeout_seconds": DEFAULT_INVOKE_TIMEOUT_MS // 1000,
    "external_cost_kind": "provider_metered",
    "enabled": True,
}


class FetchProcedureArguments(BaseModel):
    """LRS invoke_procedure 严格参数（禁止额外字段）。"""

    model_config = ConfigDict(extra="forbid")

    url: str = PydanticField(min_length=1, max_length=8192)
    start_char: int = PydanticField(default=0, ge=0)
    end_char: int = PydanticField(default=-1, ge=-1)
    on_exceed: Literal["summarize", "truncate"] = "summarize"
    summary_focus: str = PydanticField(default="", max_length=2000)


def _procedure_error(
    code: str,
    message: str,
    started: float,
    details: Any = None,
) -> dict[str, Any]:
    error: dict[str, Any] = {"code": code, "message": message}
    if details is not None:
        error["details"] = details
    return {
        "success": False,
        "data": None,
        "error": error,
        "research_credits_charged": 0.0,
        "metadata": {
            "provider_plugin_id": FETCH_PROVIDER_PLUGIN_ID,
            "duration_ms": max(0, int((time.monotonic() - started) * 1000)),
            "provenance": [],
            "external_cost": None,
        },
    }


def _normalize_lrs_procedure_result(
    request_id: str,
    requested_url: str,
    result: Mapping[str, Any],
    started: float,
) -> dict[str, Any]:
    """把现有 Tool/API 形结果包装为 LRS ProcedureResult（不含 binary）。"""

    del request_id  # 保留签名供调用方传入；不把 scoped/request 机密写入结果
    duration_ms = max(0, int((time.monotonic() - started) * 1000))
    if not result.get("success"):
        message = str(result.get("content") or "抓取失败")
        return {
            "success": False,
            "data": None,
            "error": {"code": "fetch_failed", "message": message},
            "research_credits_charged": 0.0,
            "metadata": {
                "provider_plugin_id": FETCH_PROVIDER_PLUGIN_ID,
                "duration_ms": duration_ms,
                "provenance": [],
                "external_cost": None,
            },
        }

    data_keys = (
        "content",
        "final_url",
        "provider",
        "processed",
        "total_chars",
        "returned_range",
        "metadata",
        "cached",
    )
    data = {key: result[key] for key in data_keys if key in result}
    final_url = str(result.get("final_url") or requested_url)
    provenance = [
        {
            "url": final_url,
            "requested_url": requested_url,
            "provider": result.get("provider"),
            "cached": bool(result.get("cached", False)),
            "processed": result.get("processed"),
        }
    ]
    return {
        "success": True,
        "data": data,
        "error": None,
        "research_credits_charged": 0.0,
        "metadata": {
            "provider_plugin_id": FETCH_PROVIDER_PLUGIN_ID,
            "duration_ms": duration_ms,
            "provenance": provenance,
            "external_cost": None,
        },
    }


# --------------------------------------------------------------------------- #
# 插件主体
# --------------------------------------------------------------------------- #


class FetchUrlPlugin(MaiBotPlugin):
    """fetch_url 插件主体。"""

    config_model = FetchUrlConfig

    def __init__(self) -> None:
        super().__init__()
        self._plugin_dir = Path(__file__).resolve().parent
        self._alt_cache: AltTextCache | None = None
        # VLM 可用性：None=未知（尝试调用），True/False=已确认
        self._vlm_available: bool | None = None
        # 配置派生缓存，on_load / on_config_update 时刷新
        self._timeout = 15.0
        self._proxy = ""
        self._user_agent = DEFAULT_USER_AGENT
        self._max_download_size = 64 * 1024 * 1024
        self._allow_private_networks = False
        self._global_cookies = ""
        self._domain_cookies: dict[str, str] = {}
        self._jina_enabled = True
        self._jina_api_key = ""
        self._jina_timeout = 30.0
        self._jina_engine = "browser"
        self._jina_generated_alt = True
        self._acceptable_formats: set[str] = {"jpeg", "png", "gif", "webp"}
        self._convert_format = "webp"
        self._max_image_size = 16 * 1024 * 1024
        self._max_dimension = 4096
        self._quality_start = 80
        self._quality_floor = 10
        self._max_content_length = 8192
        self._llm_summarize = True
        self._llm_model = "planner"
        self._llm_temperature = 0.3
        self._llm_max_tokens = 0
        self._llm_rpc_timeout_ms = DEFAULT_LLM_RPC_TIMEOUT_MS
        self._summarize_template = DEFAULT_SUMMARIZE_PROMPT_TEMPLATE
        self._alt_max_images = DEFAULT_ALT_MAX_IMAGES
        self._alt_min_dimension = DEFAULT_ALT_MIN_DIMENSION
        self._alt_model = DEFAULT_ALT_MODEL
        self._alt_prompt = DEFAULT_ALT_TEXT_PROMPT
        self._alt_cache_size = DEFAULT_ALT_CACHE_SIZE
        self._alt_image_convert_format = "webp"
        self._alt_image_target_size = 1024 * 1024
        self._alt_image_max_dimension = 2048
        self._alt_image_max_quality = 80
        self._alt_image_min_quality = 10
        self._alt_image_animated_policy = "keep_animated"
        self._alt_image_max_animation_frames = 512
        self._always_visible_for_planner = False
        self._fetch_cache: FetchResultCache | None = None
        self._fetch_cache_enabled = True
        self._fetch_cache_ttl_seconds = DEFAULT_FETCH_CACHE_TTL_SECONDS
        self._fetch_cache_max_entries = DEFAULT_FETCH_CACHE_MAX_ENTRIES
        self._config_initialized = False
        self._child_slots = asyncio.Semaphore(_CHILD_SLOTS)

    async def _llm_generate(self, prompt: Any, configured: str, **extra: Any) -> dict[str, Any]:
        """按配置调用 Host LLM：任务名走 ``task_name``，否则 ``model_name``。"""
        available: list[str] | None
        try:
            raw = await self.ctx.llm.get_available_models()
            available = list(raw) if raw else []
        except Exception as exc:
            self.ctx.logger.warning("获取 Host 模型任务列表失败，按任务名调用: %s", exc)
            available = None
        task_name, model_name = resolve_llm_route(configured, available)
        kwargs: dict[str, Any] = {"prompt": prompt, **extra}
        if task_name:
            kwargs["task_name"] = task_name
        if model_name:
            kwargs["model_name"] = model_name
        return await self.ctx.llm.generate(**kwargs)

    # ------------------------------------------------------------------ #
    # 生命周期
    # ------------------------------------------------------------------ #
    async def on_load(self) -> None:
        """插件加载：刷新配置并初始化描述缓存。"""
        self._refresh_config()
        cache_path = self._plugin_dir / "data" / "alt_text_cache.json"
        self._alt_cache = AltTextCache(cache_path, self._alt_cache_size)
        self._alt_cache.load()
        self._fetch_cache = FetchResultCache(self._fetch_cache_max_entries, self._fetch_cache_ttl_seconds)
        self.ctx.logger.info(
            "fetch_url 插件已加载：jina=%s, 总结=%s, VLM描述上限=%d 张, 描述缓存=%d 条, 抓取缓存=%s, Planner常显=%s",
            "开" if self._jina_enabled else "关",
            "开" if self._llm_summarize else "关",
            self._alt_max_images,
            self._alt_cache_size,
            (
                f"开({self._fetch_cache_max_entries} 条 / {self._fetch_cache_ttl_seconds}s)"
                if self._fetch_cache_enabled
                else "关"
            ),
            "开" if self._always_visible_for_planner else "关",
        )

    async def on_unload(self) -> None:
        """插件卸载：刷盘描述缓存。"""
        if self._alt_cache is not None:
            await self._alt_cache.aclose()
            self._alt_cache = None
        self.ctx.logger.info("fetch_url 插件已卸载")

    async def on_config_update(self, scope: str, config_data: dict[str, Any], version: str) -> None:
        """配置热更新：刷新派生缓存。"""
        if scope == "self":
            self._refresh_config()
            self._vlm_available = None
            if self._alt_cache is not None:
                self._alt_cache.set_max_entries(self._alt_cache_size)
            if self._fetch_cache is not None:
                self._fetch_cache.set_limits(self._fetch_cache_max_entries, self._fetch_cache_ttl_seconds)
            self.ctx.logger.info("fetch_url 插件配置已更新: version=%s", version)

    def normalize_plugin_config(
        self, config_data: Mapping[str, Any] | None
    ) -> tuple[dict[str, Any], bool]:
        """补齐默认字段，并在 ``config_version`` 升级时迁移仍为旧默认值的配置项。"""
        sanitized = _coerce_webui_blank_optionals(dict(config_data or {}), FetchUrlConfig)
        default_config = type(self).build_default_config()
        merged, changed, notes = _normalize_fetch_url_config(sanitized, default_config)
        if notes:
            try:
                self.ctx.logger.info("fetch_url 配置迁移 (%d 项): %s", len(notes), "; ".join(notes))
            except RuntimeError:
                pass
        migrated, migrated_changed = _migrate_legacy_baked_defaults(merged)
        persistable = _dump_config_for_persist(migrated)
        raw = dict(config_data) if isinstance(config_data, Mapping) else {}
        return persistable, changed or migrated_changed or persistable != raw

    def get_components(self) -> list[dict[str, Any]]:
        """收集组件声明，并按配置决定 fetch_url 是否对 Planner 常显。

        Runner 在 ``on_load`` 之前调用本方法，因此直接读取 ``self.config``，
        不依赖 ``_refresh_config`` 已执行的派生缓存。
        """
        components = super().get_components()
        try:
            always_visible = resolve_effective_fetch_url_config(self.config).always_visible_for_planner
        except RuntimeError:
            always_visible = self._always_visible_for_planner
        if not always_visible:
            return components
        for component in components:
            if component.get("name") != "fetch_url":
                continue
            metadata = component.get("metadata")
            if isinstance(metadata, dict):
                metadata["core_tool"] = True
                metadata["visibility"] = "visible"
        return components

    def _refresh_config(self) -> None:
        """从强类型配置刷新派生缓存。"""
        effective = resolve_effective_fetch_url_config(self.config)
        next_always_visible = effective.always_visible_for_planner
        if self._config_initialized and next_always_visible != self._always_visible_for_planner:
            self.ctx.logger.warning(
                "always_visible_for_planner 已变更，请禁用后重新启用插件以使 Planner 工具可见性生效"
            )
        self._always_visible_for_planner = next_always_visible
        self._config_initialized = True

        fetch = self.config.fetch
        self._timeout = effective.timeout
        self._proxy = (fetch.proxy or "").strip()
        self._user_agent = effective.user_agent
        self._max_download_size = effective.max_download_size
        self._allow_private_networks = effective.allow_private_networks
        self._global_cookies = (fetch.cookies or "").strip()
        self._domain_cookies = {
            str(domain).strip().lstrip(".").lower(): str(cookie).strip()
            for domain, cookie in (fetch.domain_cookies or {}).items()
            if str(domain).strip() and str(cookie).strip()
        }

        self._jina_enabled = effective.jina_enabled
        self._jina_api_key = (self.config.jina.api_key or "").strip()
        self._jina_timeout = effective.jina_timeout
        self._jina_engine = effective.jina_engine
        self._jina_generated_alt = effective.jina_generated_alt

        self._acceptable_formats = set(effective.acceptable_formats)
        self._convert_format = effective.convert_format
        self._max_image_size = effective.max_image_size
        self._max_dimension = effective.max_dimension
        self._quality_start = effective.quality_start
        self._quality_floor = effective.quality_floor

        self._max_content_length = effective.max_content_length
        self._llm_summarize = effective.llm_summarize

        self._llm_model = effective.llm_model
        self._llm_temperature = effective.llm_temperature
        self._llm_max_tokens = effective.llm_max_tokens
        self._llm_rpc_timeout_ms = effective.llm_rpc_timeout_ms
        self._summarize_template = effective.summarize_template

        self._alt_max_images = effective.alt_max_images
        self._alt_min_dimension = effective.alt_min_dimension
        self._alt_model = effective.alt_model
        self._alt_prompt = effective.alt_prompt
        self._alt_cache_size = effective.alt_cache_size

        self._alt_image_convert_format = effective.alt_image_convert_format
        self._alt_image_target_size = effective.alt_image_target_size
        self._alt_image_max_dimension = effective.alt_image_max_dimension
        self._alt_image_max_quality = effective.alt_image_max_quality
        self._alt_image_min_quality = effective.alt_image_min_quality
        alt_animated_policy = effective.alt_image_animated_policy
        if alt_animated_policy not in _VALID_ANIMATED_POLICIES:
            self.ctx.logger.warning("无效的 VLM 动图策略 %r，回退为 keep_animated", alt_animated_policy)
            alt_animated_policy = "keep_animated"
        self._alt_image_animated_policy = alt_animated_policy
        self._alt_image_max_animation_frames = effective.alt_image_max_animation_frames

        self._fetch_cache_ttl_seconds = effective.fetch_cache_ttl_seconds
        self._fetch_cache_max_entries = effective.fetch_cache_max_entries
        self._fetch_cache_enabled = (
            effective.fetch_cache_enabled
            and self._fetch_cache_ttl_seconds > 0
            and self._fetch_cache_max_entries > 0
        )

        self._warn_if_summarize_max_tokens_too_low(self._resolve_summarize_max_tokens())

    def _resolve_summarize_max_tokens(self) -> int:
        """解析总结调用的 max_tokens；``llm.max_tokens=0`` 时按 ``max_content_length × 4`` 自动计算。"""
        if self._llm_max_tokens > 0:
            return self._llm_max_tokens
        return self._max_content_length * 4

    def _warn_if_summarize_max_tokens_too_low(self, max_tokens: int) -> None:
        """当 max_tokens 不足以容纳目标摘要长度时记录告警。"""
        if max_tokens < self._max_content_length:
            self.ctx.logger.warning(
                "总结 max_tokens(%d) 小于 max_content_length(%d)，摘要输出可能因 token 上限被截断",
                max_tokens,
                self._max_content_length,
            )

    # ------------------------------------------------------------------ #
    # HTTP 基础设施
    # ------------------------------------------------------------------ #
    def _build_client(self, timeout: float | None = None) -> httpx.AsyncClient:
        """构建 HTTP 客户端；未放行内网时所有请求都经 ``_GuardedTransport``。"""
        effective_timeout = timeout if timeout is not None else self._timeout
        network: dict[str, Any] = (
            {"proxy": self._proxy or None}
            if self._allow_private_networks
            else {"transport": _GuardedTransport(self._proxy)}
        )
        return httpx.AsyncClient(
            headers={
                "User-Agent": self._user_agent,
                "Accept": "text/html,application/xhtml+xml,application/json,image/*,*/*",
                "Accept-Encoding": "gzip, deflate",  # 装了 brotli / zstandard 时 httpx 默认还会要 br、zstd
            },
            event_hooks={"response": [_check_response]},
            timeout=httpx.Timeout(effective_timeout, connect=min(effective_timeout, 10.0)),
            follow_redirects=True,
            **network,
        )

    def _direct_deadline(self) -> float:
        """一次直接抓取（含解析、重定向与整个正文）的总时限；单次读写超时仍是 fetch.timeout。

        取单次超时的 2 倍（默认 30 s），不超过 ``_DIRECT_DEADLINE_CAP_S``。
        """
        return min(2 * self._timeout, _DIRECT_DEADLINE_CAP_S)

    def _text_limit(self) -> int:
        return min(self._max_download_size, _MAX_TEXT_DOWNLOAD_SIZE)

    def _cookie_header_for(self, url: str) -> str:
        """根据全局与按域名 Cookie 配置，拼出适用于该 URL 的 Cookie 字符串。"""
        host = (urlparse(url).hostname or "").lower()
        parts: list[str] = []
        if self._global_cookies:
            parts.append(self._global_cookies)
        for domain, cookie in self._domain_cookies.items():
            if host == domain or host.endswith("." + domain):
                parts.append(cookie)
        return "; ".join(part.strip().strip(";") for part in parts if part.strip())

    def _fetch_cache_key(self, url: str) -> str:
        """按 URL、User-Agent 与 Cookie 生成抓取缓存键。"""
        cookie_header = self._cookie_header_for(url)
        # 带上内网开关：放行时抓到的内网页面，关掉开关后不得再从缓存返回
        raw = f"{url.strip()}\n{self._user_agent}\n{cookie_header}\n{self._allow_private_networks}"
        return sha256(raw.encode("utf-8")).hexdigest()

    def _store_fetch_cache(self, cache_key: str, payload: dict[str, Any]) -> None:
        if self._fetch_cache_enabled and self._fetch_cache is not None:
            self._fetch_cache.put(cache_key, payload)

    # ------------------------------------------------------------------ #
    # 转换子进程
    # ------------------------------------------------------------------ #
    async def _run_child(self, task: str, data: bytes, **options: Any) -> tuple[dict[str, Any], bytes]:
        """在子进程里跑 convert_child.py 的一项任务，返回 (回答, 结果字节)。

        超出上限、出错、起不来或排队超时都抛 ``FetchUrlError``。取消本协程会结束子进程。
        """
        queued, started = time.monotonic(), 0.0
        try:
            async with asyncio.timeout(_CHILD_WALL_SECONDS), self._child_slots:
                started = time.monotonic()
                answer, result = await self._talk_to_child(task, data, options)
        except TimeoutError:
            # 时间主要花在排队上（一直没轮到，或等得比跑得还久）：不是这个页面的问题
            if not started or started - queued > time.monotonic() - started:
                self.ctx.logger.warning("转换排队超时：task=%s", task)
                raise FetchUrlError("别的内容还在转换，这一次排队超时，请稍后再试") from None
            answer = {"over_limit": True}
        if answer.get("over_limit"):
            self.ctx.logger.warning("转换子进程超出上限：task=%s, 输入 %d 字节, %s", task, len(data), answer)
            raise FetchUrlError(f"{'图片' if 'image' in task else '页面'}转换超出上限（时间或内存），已中止")
        if "error" in answer:
            raise FetchUrlError(answer["error"])
        return answer, result

    async def _talk_to_child(
        self, task: str, data: bytes, options: dict[str, Any]
    ) -> tuple[dict[str, Any], bytes]:
        pipe = asyncio.subprocess.PIPE
        try:
            child = await asyncio.create_subprocess_exec(
                sys.executable,
                "-I",
                str(self._plugin_dir / "convert_child.py"),
                task,
                json.dumps(_CHILD_LIMITS),
                json.dumps(sys.path, default=str),
                stdin=pipe,
                stdout=pipe,
                stderr=asyncio.subprocess.DEVNULL,
                # 不把父进程的环境变量交给子进程；Windows 没有 SYSTEMROOT 时 Python 起不来
                env={name: os.environ[name] for name in ("SYSTEMROOT",) if name in os.environ},
            )
        except OSError as exc:
            raise FetchUrlError(f"无法启动转换子进程（{_format_exception(exc)}）") from exc
        output = bytearray()
        try:
            greeting = await child.stdout.readline()
            if greeting != b"ready\n":
                reason = greeting.decode("utf-8", "replace").strip() or f"退出码 {await child.wait()}"
                raise FetchUrlError(f"转换子进程没有就绪（{_clip(reason, _MAX_FIELD_CHARS)}）")
            with contextlib.suppress(ConnectionError):  # 读到一半就被内核杀掉：下面看退出码
                child.stdin.write(json.dumps(options).encode("ascii") + b"\n")
                view = memoryview(data)
                for start in range(0, len(view), _PIPE_CHUNK):  # 一次写完的话 asyncio 会再复制一份
                    child.stdin.write(view[start : start + _PIPE_CHUNK])
                    await child.stdin.drain()
                child.stdin.close()
            # 子进程的回答：一行 JSON 加正文（每个字符最多 4 字节）或图片
            limit = 1024 * 1024 + max(4 * _MAX_TEXT_DOWNLOAD_SIZE, self._max_image_size)
            while chunk := await child.stdout.read(_PIPE_CHUNK):
                output += chunk
                if len(output) > limit:
                    return {"over_limit": True, "output": len(output)}, b""
            if await child.wait():
                return {"over_limit": True, "exit": child.returncode}, b""
        finally:
            if child.returncode is None:
                child.kill()
                await child.communicate()
        header, _, result = output.partition(b"\n")
        return json.loads(header), bytes(result)

    async def _page_to_markdown(self, probe: dict[str, Any]) -> tuple[str, dict[str, str]]:
        """把下载到的网页 / 文本 / JSON 转为 Markdown，返回 (正文, 元信息)。"""
        answer, body = await self._run_child(
            "page",
            probe["data"],
            content_type=probe["content_type"],
            charset=probe["encoding"],
            base_url=probe["final_url"],
        )
        return self._text_from_child(answer, body, probe["note"])

    @staticmethod
    def _text_from_child(answer: dict[str, Any], body: bytes, note: str = "") -> tuple[str, dict[str, str]]:
        metadata: dict[str, str] = answer["metadata"]
        if notes := "；".join(filter(None, (note, answer["note"]))):
            metadata["note"] = notes
        return body.decode("utf-8"), metadata

    # ------------------------------------------------------------------ #
    # 抓取与内容类型探测
    # ------------------------------------------------------------------ #
    async def _probe_url(self, client: httpx.AsyncClient, url: str) -> dict[str, Any]:
        """流式 GET 目标 URL 并按响应头 + 魔数判定内容类型。

        Returns:
            dict: ``kind`` 为 ``image`` 时带完整 ``data``；
            ``text``（jina 关闭时）带完整 ``data`` 与 ``encoding``；
            ``defer``（jina 开启的非图片内容）不带数据，由调用方走 jina。
        """
        headers: dict[str, str] = {}
        cookie_header = self._cookie_header_for(url)
        if cookie_header:
            headers["Cookie"] = cookie_header

        is_image = False
        try:
            async with (
                asyncio.timeout(self._direct_deadline()),
                client.stream("GET", url, headers=headers) as response,
            ):
                response.raise_for_status()
                final_url = str(response.url)
                content_type = (response.headers.get("content-type") or "").split(";")[0].strip().lower()
                is_image = content_type.startswith("image/")  # 开头几个字节都没等到的图片，也不交给 jina

                iterator = response.aiter_bytes()
                first_chunk = b""
                async for chunk in iterator:
                    first_chunk += chunk
                    if len(first_chunk) >= _SNIFF_MIN_BYTES:
                        break

                sniffed_mime = _sniff_image_mime(first_chunk)
                is_image = content_type.startswith("image/") or (
                    bool(sniffed_mime) and (not content_type or content_type == "application/octet-stream")
                )
                is_pdf = content_type == "application/pdf" or first_chunk.startswith(_PDF_MAGIC)

                if is_image:
                    return {
                        "kind": "image",
                        "data": await _read_whole(iterator, self._max_download_size, "图片", first_chunk),
                        "content_type": content_type or sniffed_mime,
                        "final_url": final_url,
                    }

                if is_pdf:
                    return {"kind": "pdf", "content_type": content_type, "final_url": final_url}

                if self._jina_enabled:
                    return {"kind": "defer", "content_type": content_type, "final_url": final_url}

                data, more = await _read_up_to(iterator, self._text_limit(), first_chunk)
                return {
                    "kind": "text",
                    "data": data,
                    "note": _cut_note(len(data)) if more else "",
                    "content_type": content_type,
                    "final_url": final_url,
                    "encoding": response.charset_encoding,
                }
        except (httpx.HTTPError, TimeoutError) as exc:
            if not is_image:
                raise
            # 已经知道是图片：照实说，不交给 jina（它给的是文字，不是这张图）
            slow = isinstance(exc, (httpx.TimeoutException, TimeoutError))
            raise FetchUrlError(f"图片下载{'超时' if slow else '中断'}（{_format_exception(exc)}）") from exc

    async def _fetch_via_jina(self, url: str) -> tuple[str, str]:
        """通过 jina.ai Reader 抓取，返回 (Markdown, 说明)。jina.timeout 是整次请求的总时限。"""
        headers: dict[str, str] = {
            "Accept": "text/plain",
            "X-Return-Format": "markdown",
        }
        if self._jina_api_key:
            headers["Authorization"] = f"Bearer {self._jina_api_key}"
        if self._jina_engine:
            headers["X-Engine"] = self._jina_engine
        if self._jina_generated_alt and self._jina_api_key:
            headers["X-With-Generated-Alt"] = "true"
        cookie_header = self._cookie_header_for(url)
        if cookie_header:
            headers["X-Set-Cookie"] = cookie_header

        async with asyncio.timeout(self._jina_timeout), self._build_client(timeout=self._jina_timeout) as client:
            async with client.stream("GET", f"{JINA_READER_BASE}{url}", headers=headers) as response:
                response.raise_for_status()
                data, more = await _read_up_to(response.aiter_bytes(), self._text_limit())
        return data.decode("utf-8", errors="replace"), _cut_note(len(data)) if more else ""

    async def _fetch_direct_markdown(
        self, client: httpx.AsyncClient, url: str, deadline: float
    ) -> tuple[str, str, dict[str, str]]:
        """直接抓取页面并转为 Markdown。

        Returns:
            tuple: ``(markdown, final_url, metadata)``。
        """
        probe = await self._download_body(client, url, deadline=deadline)
        markdown, metadata = await self._page_to_markdown(probe)
        return markdown, probe["final_url"], metadata

    async def _download_body(
        self, client: httpx.AsyncClient, url: str, *, deadline: float, is_pdf: bool = False
    ) -> dict[str, Any]:
        """下载正文（jina 回退路径使用）：PDF 要完整的，文本超过上限只取开头。"""
        headers: dict[str, str] = {}
        cookie_header = self._cookie_header_for(url)
        if cookie_header:
            headers["Cookie"] = cookie_header

        async with asyncio.timeout(deadline), client.stream("GET", url, headers=headers) as response:
            response.raise_for_status()
            content_type = (response.headers.get("content-type") or "").split(";")[0].strip().lower()
            if is_pdf:
                data, more = await _read_whole(response.aiter_bytes(), self._max_download_size, "PDF"), False
            else:
                data, more = await _read_up_to(response.aiter_bytes(), self._text_limit())
            return {
                "data": data,
                "note": _cut_note(len(data)) if more else "",
                "content_type": content_type,
                "final_url": str(response.url),
                "encoding": response.charset_encoding,
            }

    async def _download_image_bytes(
        self, client: httpx.AsyncClient, url: str, deadline: float
    ) -> bytes | None:
        """下载单张图片字节（带大小上限与时限），失败返回 None。"""
        try:
            headers: dict[str, str] = {}
            cookie_header = self._cookie_header_for(url)  # 网页里写的地址可能连 urlparse 都过不了
            if cookie_header:
                headers["Cookie"] = cookie_header
            async with asyncio.timeout(deadline), client.stream("GET", url, headers=headers) as response:
                response.raise_for_status()
                return await _read_whole(response.aiter_bytes(), self._max_download_size, "图片")
        except Exception:
            return None

    # ------------------------------------------------------------------ #
    # VLM 图片描述（alt 文本替换）
    # ------------------------------------------------------------------ #
    async def _check_vlm_available(self) -> bool:
        """检查 VLM 模型任务是否可用（结果按会话缓存）。"""
        if self._vlm_available is not None:
            return self._vlm_available
        try:
            models = await self.ctx.llm.get_available_models()
        except Exception:
            models = []
        if models:
            self._vlm_available = self._alt_model in models
        else:
            # 查询失败时不下结论，先尝试调用
            self._vlm_available = True
        return self._vlm_available

    async def _prepare_vlm_image(self, data: bytes) -> tuple[dict[str, Any], dict[str, Any] | None]:
        """按 ``[alt_text.image]`` 把图片转成送 VLM 的样子。

        Returns:
            tuple: ``(原图的 width / height / format, 送 VLM 的 base64 / format)``；
            最短边小于 ``min_dimension``（疑似图标）时后者为 ``None``。
        """
        answer, encoded = await self._run_child(
            "vlm_image",
            data,
            min_dimension=self._alt_min_dimension,
            convert_format=self._alt_image_convert_format,
            target_image_size=self._alt_image_target_size,
            max_dimension=self._alt_image_max_dimension,
            max_quality=self._alt_image_max_quality,
            min_quality=self._alt_image_min_quality,
            animated_policy=self._alt_image_animated_policy,
            max_animation_frames=self._alt_image_max_animation_frames,
        )
        if not encoded:
            return answer["source"], None
        return answer["source"], {"base64": b64encode(encoded).decode("ascii"), "format": answer["format"]}

    async def _describe_image_with_vlm(self, image_payload: dict[str, Any]) -> str:
        """调用 VLM 为单张图片生成描述；失败返回空字符串。"""
        messages = [
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": self._alt_prompt},
                    {
                        "type": "image",
                        "image_format": image_payload["format"],
                        "image_base64": image_payload["base64"],
                    },
                ],
            }
        ]
        try:
            result = await self._llm_generate(
                messages,
                self._alt_model,
                timeout_ms=self._llm_rpc_timeout_ms,
            )
        except Exception as exc:
            self.ctx.logger.warning("VLM 图片描述调用异常：%s", _format_exception(exc))
            return ""
        if not result.get("success"):
            self.ctx.logger.warning("VLM 图片描述失败：%s", result.get("error") or "未知错误")
            return ""
        return (result.get("response") or "").strip()

    async def _rank_image_candidates(self, client: httpx.AsyncClient, srcs: list[str]) -> list[str]:
        """通过并发 HEAD 请求按 Content-Length 从大到小排序候选图片。"""
        semaphore = asyncio.Semaphore(_ALT_TEXT_HEAD_CONCURRENCY)
        deadline = asyncio.get_running_loop().time() + self._direct_deadline()  # 整轮排序共用

        async def head_size(src: str) -> tuple[str, int | None]:
            async with semaphore:
                try:
                    async with asyncio.timeout_at(deadline):
                        response = await client.head(src)
                    length = response.headers.get("content-length")
                    return src, int(length) if length and length.isdigit() else None
                except Exception:
                    return src, None

        results = await asyncio.gather(*(head_size(src) for src in srcs))
        ranked = sorted(results, key=lambda item: (item[1] is None, -(item[1] or 0)))
        return [src for src, _ in ranked]

    async def _apply_vlm_alt_text(self, markdown: str, base_url: str) -> tuple[str, int]:
        """对窗口内 Markdown 图片应用 VLM 描述替换。

        优先级：VLM 描述 > jina 生成 alt > 原始 alt。仅对按大小排名前
        ``max_images`` 且最短边不小于 ``min_dimension`` 的图片调用 VLM。

        Returns:
            tuple: ``(替换后的 Markdown, 成功描述的图片数)``。
        """
        if self._alt_max_images <= 0 or self._alt_cache is None:
            return markdown, 0

        matches = list(_MD_IMAGE_RE.finditer(markdown))
        if not matches:
            return markdown, 0
        if not await self._check_vlm_available():
            return markdown, 0

        # 页面地址由对方决定，可能有几万字符，拼一次就占这么多：每种链接写法只拼一次，拼出的 http 链接够排序
        # 用的张数就停。按链接数，不按地址数：同一个地址可以有几千种写法
        joined: dict[str, str] = {}  # 正文里写的链接 → 拼好的地址（不是 http 的记空串）
        wanted: dict[str, str] = {}  # 候选地址，相同的只留一份
        links = 0  # 拼出 http 地址的链接数
        for match in matches:
            link = match.group("src")
            if link in joined:
                continue
            src = _join_url(base_url, link)
            if not src.startswith(("http://", "https://")):
                joined[link] = ""
                continue
            joined[link] = wanted.setdefault(src, src)
            links += 1
            if links == _ALT_TEXT_HEAD_CANDIDATE_LIMIT:
                break
        if not wanted:
            return markdown, 0

        descriptions: dict[str, str] = {}
        async with self._build_client() as client:
            ranked_srcs = await self._rank_image_candidates(client, list(wanted))
            time_left = self._direct_deadline()  # 各张图片的下载与转码共用（VLM 调用的时间不计）
            for src in ranked_srcs:
                if len(descriptions) >= self._alt_max_images or time_left <= 0:
                    break
                started = time.monotonic()
                data = await self._download_image_bytes(client, src, time_left)
                cache_key = sha256(data).hexdigest() if data else ""
                description = self._alt_cache.get(cache_key)
                payload = None
                if data and not description:
                    with contextlib.suppress(FetchUrlError):  # 这一张转不了就跳过
                        _, payload = await self._prepare_vlm_image(data)
                time_left -= time.monotonic() - started
                if payload:
                    description = await self._describe_image_with_vlm(payload)
                    if not description:
                        # 单次调用失败大概率是模型故障，本次抓取不再继续尝试
                        break
                    self._alt_cache.put(cache_key, description)
                if description:
                    descriptions[src] = description

        if not descriptions:
            return markdown, 0

        described = len(descriptions)

        def replace(match: re.Match[str]) -> str:
            # 只写在第一次出现处：同一张图链接两千次，描述照抄就是一百多万字
            description = descriptions.pop(joined.get(match.group("src"), ""), None)
            if not description:
                return match.group(0)
            title = match.group("title") or ""
            return f"![{_sanitize_alt_text(description)}]({match.group('src')}{title})"

        return _MD_IMAGE_RE.sub(replace, markdown), described

    # ------------------------------------------------------------------ #
    # LLM 总结
    # ------------------------------------------------------------------ #
    async def _summarize(self, text: str, url: str, focus: str) -> str:
        """调用 LLM 将超长内容总结到 max_content_length 以内；失败返回空字符串。"""
        nickname = await self.ctx.config.get("bot.nickname", "麦麦") or "麦麦"
        personality = await self.ctx.config.get("personality.personality", "") or ""
        reply_style = await self.ctx.config.get("personality.reply_style", "") or ""

        input_text = text
        if len(input_text) > _MAX_SUMMARIZE_INPUT_CHARS:
            input_text = input_text[:_MAX_SUMMARIZE_INPUT_CHARS]
        focus_section = f"\n本次总结请特别关注：{focus}" if focus.strip() else ""
        prompt = _render(
            self._summarize_template,
            nickname=nickname,
            personality=personality,
            reply_style=reply_style,
            url=_clip(url, _MAX_URL_CHARS),
            total=len(text),
            max_length=self._max_content_length,
            focus_section=focus_section,
            content=input_text,
        )
        max_tokens = self._resolve_summarize_max_tokens()
        try:
            result = await self._llm_generate(
                prompt,
                self._llm_model,
                temperature=self._llm_temperature,
                max_tokens=max_tokens,
                timeout_ms=self._llm_rpc_timeout_ms,
            )
        except Exception as exc:
            self.ctx.logger.warning("LLM 总结调用异常：%s", _format_exception(exc))
            return ""
        if not result.get("success"):
            self.ctx.logger.warning("LLM 总结失败：%s", result.get("error") or "未知错误")
            return ""
        return (result.get("response") or "").strip()

    # ------------------------------------------------------------------ #
    # fetch_url 工具
    # ------------------------------------------------------------------ #
    async def _invoke_fetch_url(
        self,
        *,
        url: str,
        start_char: int,
        end_char: int,
        on_exceed: str,
        summary_focus: str,
        return_image: bool,
    ) -> dict[str, Any]:
        """Tool / API 共用入口：执行抓取并把异常转成 Tool 形返回。"""
        try:
            return await self._fetch_url_impl(
                url=str(url or "").strip(),
                start_char=_safe_int(start_char, 0),
                end_char=_safe_int(end_char, -1),
                on_exceed=str(on_exceed or "summarize").strip().lower(),
                summary_focus=str(summary_focus or ""),
                return_image=bool(return_image),
            )
        except FetchUrlError as exc:
            reason = str(exc)
        except httpx.HTTPStatusError as exc:
            reason = f"目标服务器返回 HTTP {exc.response.status_code}（{url}）"
        except (httpx.TimeoutException, TimeoutError):  # 后者是整个抓取超过总时限
            reason = f"请求超时（{url}）"
        except Exception as exc:
            reason = _format_exception(exc)
            self.ctx.logger.error("fetch_url 执行异常：url=%s, error=%s", url, reason)
        # 异常文字里可能有对方发来的内容（如不合法的状态行、重定向到的域名），同样截断
        return {"success": False, "content": f"抓取失败：{_clip(reason, _MAX_URL_CHARS)}"}

    @Tool(
        "fetch_url",
        brief_description="抓取任意 URL：网页/PDF 转为 Markdown 文本返回，图片直接以图像形式返回，支持分页读取与超长内容自动总结。",
        detailed_description=(
            "抓取一个 URL 并返回其内容。会自动根据响应类型分流：图片直接以图像形式回传供你观察；"
            "网页 / PDF 等转为 Markdown 文本。\n"
            "参数说明：\n"
            "- url：string，必填。要抓取的完整 URL（http/https）。\n"
            "- start_char：integer，可选，默认 0。返回文本窗口的起始字符位置。\n"
            "- end_char：integer，可选，默认 -1（文档末尾）。返回文本窗口的结束字符位置。\n"
            "- on_exceed：string，可选，summarize 或 truncate，默认 summarize。窗口内容超过长度上限时，"
            "summarize 表示调用 LLM 总结，truncate 表示直接截断返回原文。\n"
            "- summary_focus：string，可选。总结时需要特别关注的方面。\n"
            "结果中会标注文档总长与本次返回的窗口范围；当内容被总结或截断时，"
            "可通过 start_char / end_char 指定不超过长度上限的窗口来分段获取未删改的原文。"
        ),
        parameters=[
            ToolParameterInfo(
                name="url",
                param_type=ToolParamType.STRING,
                description="要抓取的完整 URL（http/https）",
                required=True,
            ),
            ToolParameterInfo(
                name="start_char",
                param_type=ToolParamType.INTEGER,
                description="返回文本窗口的起始字符位置，默认 0",
                required=False,
                default=0,
            ),
            ToolParameterInfo(
                name="end_char",
                param_type=ToolParamType.INTEGER,
                description="返回文本窗口的结束字符位置，默认 -1 表示文档末尾",
                required=False,
                default=-1,
            ),
            ToolParameterInfo(
                name="on_exceed",
                param_type=ToolParamType.STRING,
                description="窗口内容超过长度上限时的处理方式：summarize=LLM 总结（默认），truncate=截断返回原文",
                required=False,
                enum_values=["summarize", "truncate"],
                default="summarize",
            ),
            ToolParameterInfo(
                name="summary_focus",
                param_type=ToolParamType.STRING,
                description="总结时需要特别关注的方面（可选）",
                required=False,
                default="",
            ),
        ],
        timeout_ms=DEFAULT_INVOKE_TIMEOUT_MS,
    )
    async def fetch_url(
        self,
        url: str = "",
        start_char: int = 0,
        end_char: int = -1,
        on_exceed: str = "summarize",
        summary_focus: str = "",
        **kwargs: Any,
    ) -> dict[str, Any]:
        del kwargs
        return await self._invoke_fetch_url(
            url=url,
            start_char=start_char,
            end_char=end_char,
            on_exceed=on_exceed,
            summary_focus=summary_focus,
            return_image=True,
        )

    @API(
        "fetch_url",
        description="抓取 URL 并返回内容（供其他插件调用；图片默认返回文字描述）",
        version="1",
        public=True,
        timeout_ms=DEFAULT_INVOKE_TIMEOUT_MS,
    )
    async def api_fetch_url(
        self,
        url: str = "",
        start_char: int = 0,
        end_char: int = -1,
        on_exceed: str = "summarize",
        summary_focus: str = "",
        return_image: bool = False,
        **kwargs: Any,
    ) -> dict[str, Any]:
        del kwargs
        return await self._invoke_fetch_url(
            url=url,
            start_char=start_char,
            end_char=end_char,
            on_exceed=on_exceed,
            summary_focus=summary_focus,
            return_image=return_image,
        )

    @API(
        "describe_procedures",
        description="列出 Fetch URL 提供给 Lunagentic Research Swarm 的 Procedure",
        version="1",
        public=True,
        lunagentic_extension="procedures",
        lunagentic_contract="1",
    )
    async def describe_procedures(self) -> dict[str, Any]:
        return {
            "contract_version": "1",
            "procedures": [deepcopy(FETCH_PROCEDURE_DEFINITION)],
        }

    @API(
        "invoke_procedure",
        description="按 LRS Procedure contract 调用 Fetch URL",
        version="1",
        public=True,
        timeout_ms=DEFAULT_INVOKE_TIMEOUT_MS,
    )
    async def invoke_procedure(
        self,
        procedure_id: str,
        request_id: str,
        arguments: dict[str, Any],
        scoped_metadata: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        del scoped_metadata
        started = time.monotonic()
        if procedure_id != FETCH_PROCEDURE_ID:
            return _procedure_error(
                "procedure_unavailable",
                f"未知 Procedure：{procedure_id}",
                started,
            )
        try:
            parsed = FetchProcedureArguments.model_validate(arguments or {})
        except ValidationError as exc:
            return _procedure_error(
                "invalid_arguments",
                "Fetch URL Procedure 参数无效",
                started,
                exc.errors(),
            )
        result = await self._invoke_fetch_url(
            url=parsed.url,
            start_char=parsed.start_char,
            end_char=parsed.end_char,
            on_exceed=parsed.on_exceed,
            summary_focus=parsed.summary_focus,
            return_image=False,
        )
        return _normalize_lrs_procedure_result(request_id, parsed.url, result, started)

    async def _fetch_url_impl(
        self,
        *,
        url: str,
        start_char: int,
        end_char: int,
        on_exceed: str,
        summary_focus: str,
        return_image: bool = True,
    ) -> dict[str, Any]:
        """fetch_url 的主流程。"""
        if not url:
            raise FetchUrlError("缺少必要参数 url")
        # 与浏览器一样，“?” 与 “#” 之前的反斜杠当作斜杠。否则 http://a\@b/ 的主机各家看法不同：为 b 配的
        # Cookie 会随这个地址交给 jina，而它看到的主机是 a
        address_end = re.search(r"[?#]|$", url).start()
        url = url[:address_end].replace("\\", "/") + url[address_end:]
        parsed = urlparse(url)
        if parsed.scheme not in {"http", "https"}:
            raise FetchUrlError("仅支持 http/https 协议的 URL")
        if not parsed.hostname:
            raise FetchUrlError("URL 缺少有效的主机名")

        cache_key = self._fetch_cache_key(url)
        if self._fetch_cache_enabled and self._fetch_cache is not None:
            cached = self._fetch_cache.get(cache_key)
            if cached is not None:
                if cached["kind"] == "image":
                    if return_image:
                        return await self._build_image_result(
                            url,
                            cached["probe"],
                            metadata=cached.get("metadata", {}),
                            from_cache=True,
                        )
                    return await self._build_image_describe_result(
                        url,
                        cached["probe"],
                        metadata=cached.get("metadata", {}),
                        from_cache=True,
                    )
                return await self._build_text_result(
                    markdown=cached["markdown"],
                    provider=cached["provider"],
                    url=url,
                    final_url=cached["final_url"],
                    metadata=cached.get("metadata", {}),
                    content_type=cached.get("content_type", ""),
                    start_char=start_char,
                    end_char=end_char,
                    on_exceed=on_exceed,
                    summary_focus=summary_focus,
                    from_cache=True,
                )

        async with self._build_client() as client:
            started = time.monotonic()
            try:
                probe = await self._probe_url(client, url)
            except (httpx.HTTPError, TimeoutError) as exc:
                if not self._jina_enabled:
                    raise
                # 目标拒绝我们或太慢（403、超时等）时 jina 往往仍读得到。安全拦截是 FetchUrlError，不在此列
                probe = {"kind": "defer", "content_type": "", "final_url": url, "error": exc}
            probe["elapsed"] = time.monotonic() - started

            if probe["kind"] == "image":
                metadata = {"content_type": probe.get("content_type", "image/*")}
                self._store_fetch_cache(
                    cache_key,
                    {"kind": "image", "probe": probe, "metadata": metadata},
                )
                if return_image:
                    return await self._build_image_result(url, probe, metadata=metadata)
                return await self._build_image_describe_result(url, probe, metadata=metadata)

            markdown, provider, final_url, metadata = await self._fetch_text_content(client, url, probe)

        if "error" not in probe:  # 直接抓取失败、由 jina 顶上的结果不缓存：下次再试原地址
            self._store_fetch_cache(
                cache_key,
                {
                    "kind": "text",
                    "markdown": markdown,
                    "provider": provider,
                    "final_url": final_url,
                    "metadata": metadata,
                    "content_type": metadata.get("content_type", ""),
                },
            )
        return await self._build_text_result(
            markdown=markdown,
            provider=provider,
            url=url,
            final_url=final_url,
            metadata=metadata,
            content_type=metadata.get("content_type", ""),
            start_char=start_char,
            end_char=end_char,
            on_exceed=on_exceed,
            summary_focus=summary_focus,
        )

    async def _fetch_text_content(
        self,
        client: httpx.AsyncClient,
        url: str,
        probe: dict[str, Any],
    ) -> tuple[str, str, str, dict[str, str]]:
        """获取非图片内容的 Markdown 文本。

        Returns:
            tuple: ``(markdown, provider, final_url, metadata)``。
        """
        is_pdf = probe["kind"] == "pdf"
        metadata: dict[str, str] = {"content_type": probe.get("content_type", "")}

        if self._jina_enabled:
            try:
                markdown, note = await self._fetch_via_jina(url)
                if markdown.strip():
                    if title := _MD_TITLE_RE.search(markdown):
                        metadata["title"] = title.group(1).strip()
                    if note:
                        metadata["note"] = note
                    return markdown.strip(), "jina", probe["final_url"], metadata
                raise FetchUrlError("jina 返回了空内容")
            except FetchUrlError as exc:
                self.ctx.logger.warning("jina 抓取失败，回退本地抓取：url=%s, error=%s", url, exc)
            except Exception as exc:
                self.ctx.logger.warning(
                    "jina 抓取失败，回退本地抓取：url=%s, error=%s", url, _format_exception(exc)
                )

        if "error" in probe:
            # 直接抓取已经失败、jina 也没拿到：报告原来的错误，不再重试
            raise probe["error"]
        # 直接抓取的总时限扣掉探测已经用掉的部分
        time_left = self._direct_deadline() - probe.get("elapsed", 0.0)

        if is_pdf:
            pdf_probe = await self._download_body(client, url, deadline=time_left, is_pdf=True)
            answer, body = await self._run_child("pdf", pdf_probe["data"])
            markdown, pdf_metadata = self._text_from_child(answer, body)
            metadata.update(pdf_metadata)
            return markdown, "pypdf", pdf_probe["final_url"], metadata

        if probe["kind"] == "text":
            markdown, content_metadata = await self._page_to_markdown(probe)
            metadata.update(content_metadata)
            return markdown, "markdownify", probe["final_url"], metadata

        markdown, final_url, content_metadata = await self._fetch_direct_markdown(client, url, time_left)
        metadata.update(content_metadata)
        return markdown, "markdownify", final_url, metadata

    async def _build_image_result(
        self,
        url: str,
        probe: dict[str, Any],
        *,
        metadata: dict[str, str] | None = None,
        from_cache: bool = False,
    ) -> dict[str, Any]:
        """图片路径：转码 / 压缩后通过 content_items 回传。"""
        info, encoded = await self._run_child(
            "inbound_image",
            probe["data"],
            acceptable_formats=sorted(self._acceptable_formats),
            convert_format=self._convert_format,
            max_image_size=self._max_image_size,
            max_dimension=self._max_dimension,
            quality_start=self._quality_start,
            quality_floor=self._quality_floor,
        )
        image_bytes = encoded if info["converted"] else probe["data"]

        digest = sha256(image_bytes).hexdigest()[:8]
        notes: list[str] = []
        if info["converted"]:
            notes.append(f"已从 {info['original_format']} 转换为 {info['format']}")
            if info["quality"] is not None:
                notes.append(f"压缩质量 {info['quality']}")
        if info["downscaled"]:
            notes.append("已缩小尺寸")
        note_text = f"（{'，'.join(notes)}）" if notes else ""
        fields = {"content_type": probe.get("content_type", "image/*"), **(metadata or {})}
        if info["animated"] and not info["animation_preserved"]:
            fields["note"] = "动图只取了首帧"
        page_metadata, meta_lines = _page_notice(
            fields,
            requested_url=url,
            final_url=probe["final_url"],
            provider="image",
            from_cache=from_cache,
        )

        content = "已获取图片：\n" + "\n".join(meta_lines) + (
            f"\n格式 {info['format']}，尺寸 {info['width']}x{info['height']}，"
            f"大小 {len(image_bytes)} 字节{note_text}。图片内容见对应的媒体消息。"
        )
        return {
            "success": True,
            "content": content,
            "final_url": _clip(probe["final_url"], _MAX_URL_CHARS),
            "metadata": page_metadata,
            "cached": from_cache,
            "content_items": [
                {
                    "content_type": "image",
                    "data": b64encode(image_bytes).decode("ascii"),
                    "mime_type": f"image/{info['format']}",
                    "name": f"fetch_{digest}.{info['format']}",
                    "description": f"通过 fetch_url 抓取的图片：{_clip(url, _MAX_URL_CHARS)}",
                    "metadata": {
                        "source_url": _clip(url, _MAX_URL_CHARS),
                        "final_url": _clip(probe["final_url"], _MAX_URL_CHARS),
                        "original_format": info["original_format"],
                        "original_size": info["original_size"],
                        "output_size": len(image_bytes),
                        "width": info["width"],
                        "height": info["height"],
                        "converted": info["converted"],
                        "animation_preserved": info["animation_preserved"],
                    },
                }
            ],
        }

    async def _build_image_describe_result(
        self,
        url: str,
        probe: dict[str, Any],
        *,
        metadata: dict[str, str] | None = None,
        from_cache: bool = False,
    ) -> dict[str, Any]:
        """API 图片默认路径：经 alt_text 管道 + VLM 生成文字描述；失败则 metadata_only。"""
        final_url = str(probe.get("final_url") or url)
        data = probe["data"]
        page_metadata, meta_lines = _page_notice(
            {"content_type": probe.get("content_type", "image/*"), **(metadata or {})},
            requested_url=url,
            final_url=final_url,
            provider="image",
            from_cache=from_cache,
        )

        source: dict[str, Any] = {}  # 原图的尺寸与格式
        description = ""
        cache_key = sha256(data).hexdigest()
        try:
            if self._alt_cache is None:
                skip_reason = "描述缓存未初始化"
                source, _ = await self._run_child("image_info", data)
            elif not await self._check_vlm_available():
                skip_reason = "VLM 模型不可用"
                source, _ = await self._run_child("image_info", data)
            elif cached := self._alt_cache.get(cache_key):
                description = cached
            else:
                source, payload = await self._prepare_vlm_image(data)
                if payload is None:
                    skip_reason = "图片尺寸过小"
                elif description := await self._describe_image_with_vlm(payload):
                    self._alt_cache.put(cache_key, description)
                else:
                    skip_reason = "VLM 图片描述失败"
        except FetchUrlError as exc:  # 图片无效，或转换超出上限
            skip_reason = str(exc)

        if description:
            notice = "【fetch_url】\n" + "\n".join(meta_lines) + "\n已生成图片文字描述（未回传原始图片）。"
            return {
                "success": True,
                "content": notice + "\n\n" + description,
                "final_url": _clip(final_url, _MAX_URL_CHARS),
                "metadata": page_metadata,
                "cached": from_cache,
                "processed": "described",
                "provider": "image",
            }

        dim_text = f"{source['width']}x{source['height']}" if source else "未知"
        fmt_text = source.get("format") or "未知"
        size_text = f"{len(data)} 字节"
        notice_lines = [
            "【fetch_url】",
            *meta_lines,
            f"格式 {fmt_text}，尺寸 {dim_text}，大小 {size_text}。",
            f"未回传原始图片；文字描述未生成（{skip_reason}）。",
        ]
        return {
            "success": True,
            "content": "\n".join(notice_lines),
            "final_url": _clip(final_url, _MAX_URL_CHARS),
            "metadata": page_metadata,
            "cached": from_cache,
            "processed": "metadata_only",
            "provider": "image",
        }

    async def _build_text_result(
        self,
        *,
        markdown: str,
        provider: str,
        url: str,
        final_url: str,
        metadata: dict[str, str] | None = None,
        content_type: str = "",
        start_char: int,
        end_char: int,
        on_exceed: str,
        summary_focus: str,
        from_cache: bool = False,
    ) -> dict[str, Any]:
        """文本路径：窗口切片 + VLM alt 替换 + 超长总结 / 截断。"""
        metadata = dict(metadata or {})
        if content_type:
            metadata.setdefault("content_type", content_type)
        page_metadata, meta_lines = _page_notice(
            metadata,
            requested_url=url,
            final_url=final_url,
            content_type=metadata.get("content_type", ""),
            provider=provider,
            from_cache=from_cache,
        )
        total_chars = len(markdown)
        start = max(0, min(start_char, total_chars))
        end = total_chars if end_char < 0 else max(start, min(end_char, total_chars))
        window = markdown[start:end]

        if not window:
            return {
                "success": True,
                "content": (
                    "【fetch_url】\n"
                    + "\n".join(meta_lines)
                    + f"\n文档总长 {total_chars} 字符，但请求的窗口 [{start}, {end}) 为空。"
                    + "请调整 start_char / end_char 后重试。"
                ),
                "total_chars": total_chars,
                "returned_range": [start, end],
                "processed": "empty",
                "provider": provider,
                "final_url": _clip(final_url, _MAX_URL_CHARS),
                "metadata": page_metadata,
                "cached": from_cache,
            }

        # 注意：VLM alt 替换会改变文本长度，因此截断 / 总结的决策一律基于原始窗口
        # （original markdown 坐标），alt 替换只作用于最终要展示的 body，避免上报的
        # [start, end) 范围与续读偏移量因长度变化而错位。
        notice_lines = ["【fetch_url】", *meta_lines, f"文档总长 {total_chars} 字符；本次窗口 [{start}, {end})。"]
        processed = "full"
        described_count = 0

        if len(window) > self._max_content_length:
            use_summarize = self._llm_summarize and on_exceed != "truncate"
            summary = ""
            if use_summarize:
                # 只搜索进得了总结提示词的部分；其余原样接在后面，让提示词里的总长照旧
                head = window[:_MAX_SUMMARIZE_INPUT_CHARS]
                enhanced_head, described_count = await self._apply_vlm_alt_text(head, final_url)
                enhanced_window = _append_alt_fetch_hint(enhanced_head) + window[_MAX_SUMMARIZE_INPUT_CHARS:]
                summary = await self._summarize(enhanced_window, final_url, summary_focus)
            if summary:
                processed = "summarized"
                body = summary
                notice_lines.append(
                    f"窗口内容超过上限 {self._max_content_length} 字符，以下为 LLM 总结的摘要；"
                    f"如需未删改原文，请用 start_char / end_char 指定不超过 "
                    f"{self._max_content_length} 字符的窗口分段获取。"
                )
            else:
                processed = "truncated"
                end = min(end, start + self._max_content_length)
                body, described_count = await self._apply_vlm_alt_text(
                    window[: self._max_content_length], final_url
                )
                body = _append_alt_fetch_hint(body)
                reason = "" if use_summarize is False else "（LLM 总结失败，已回退为截断）"
                notice_lines[-1] = f"文档总长 {total_chars} 字符；本次窗口 [{start}, {end})。"
                notice_lines.append(
                    f"窗口内容超过上限 {self._max_content_length} 字符，已截断至 [{start}, {end})"
                    f"{reason}；可用 start_char={end} 继续获取后续内容。"
                )
        else:
            body, described_count = await self._apply_vlm_alt_text(window, final_url)
            body = _append_alt_fetch_hint(body)

        if described_count:
            notice_lines.insert(2, f"已用视觉模型为 {described_count} 张图片生成描述并替换 alt 文本。")

        content = "\n".join(notice_lines) + "\n\n" + body
        return {
            "success": True,
            "content": content,
            "total_chars": total_chars,
            "returned_range": [start, end],
            "processed": processed,
            "provider": provider,
            "final_url": _clip(final_url, _MAX_URL_CHARS),
            "metadata": page_metadata,
            "cached": from_cache,
        }


def _safe_int(value: Any, default: int) -> int:
    """宽容地将 LLM 传入的参数转换为整数。"""
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


SHIPPED_CONFIG_TEMPLATE_NAME = "config.default.toml"


def _ensure_shipped_config_present(plugin_dir: Path) -> bool:
    """若缺少运行期 ``config.toml``，从 ``config.default.toml`` 复制一份。

    运行期 ``config.toml`` 不入库。Host Runner 在 ``on_load`` 之前读取配置，必须在
    ``create_plugin`` 阶段落盘带注释、留空字段跟随内置默认的模板，否则 Runner 会写入
    把全部默认值写死的无注释配置。已有配置绝不覆盖。
    """
    config_path = plugin_dir / "config.toml"
    template_path = plugin_dir / SHIPPED_CONFIG_TEMPLATE_NAME
    if config_path.exists() or not template_path.exists():
        return False
    shutil.copy2(template_path, config_path)
    return True


def create_plugin() -> FetchUrlPlugin:
    """创建插件实例。"""
    _ensure_shipped_config_present(Path(__file__).resolve().parent)
    return FetchUrlPlugin()
