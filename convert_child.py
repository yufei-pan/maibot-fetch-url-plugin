"""在子进程里处理抓到的字节：网页 / JSON / PDF 转 Markdown，图片转码。

由 plugin.py 的 ``_run_child`` 以脚本方式启动，一次转换一个进程；插件进程从不导入本文件。内容由网页的主人
决定，所以时间、内存由内核限制，超出时死的是子进程，不是所有插件共用的那个进程。

协议：参数是任务名、上限（JSON）、父进程的 sys.path（JSON）。就绪后输出一行 ``ready``，再从 stdin 读一行
JSON（任务的参数）和原始字节；回答是一行 JSON，后面接结果字节。
"""

from __future__ import annotations

import _thread
import codecs
import contextlib
import gc
import importlib
import json
import math
import signal
import sys
import threading
import time
from collections.abc import Callable, Iterator
from html.parser import HTMLParser
from io import BytesIO
from itertools import groupby
from typing import Any
from urllib.parse import urljoin

_STARTED = time.monotonic()

# 上限由父进程给出，数值与理由见 plugin.py 的 _CHILD_LIMITS
_limits: dict[str, int] = {}

_IMAGE_TASKS = ("inbound_image", "vlm_image", "image_info")

# 抓来的图片只按这些格式打开，别的和“不是图片”一样报错。Pillow 解码 EPS（也可以藏在 IPTC 文件里）是调用外部的
# Ghostscript 执行里面的 PostScript，而且它继承子进程的标准输出，脚本能替子进程写出整个回答。
# MPO（带第二张图的 JPEG）经 JPEG 认出来。由 load_libraries 填写
_IMAGE_FORMATS: list[str] = []

# 直接抓取图片（入站 content_items）的质量搜索 / 尺寸缩放迭代上限
_MAX_INBOUND_QUALITY_ITERATIONS = 6
_MAX_INBOUND_DOWNSCALE_ITERATIONS = 8

# VLM alt 体积估算用的试编码像素数上限（编码耗时大致与像素数成正比，
# 试编码成本仅为全尺寸压缩的几个百分点）
_PROBE_MAX_PIXELS = 65536

# VLM 单次估算模式的目标比例：估算目标 = target_image_size × 该比例，预留些许上下浮动空间
_SINGLE_PASS_TARGET_RATIO = 0.9

# 动图帧缺省时长（毫秒），与 Pillow 对 GIF 的常见缺省值一致
_DEFAULT_FRAME_DURATION_MS = 100

# 能承载动画的输出格式：webp→动态 WebP，png→APNG，gif→动态 GIF；jpeg 不支持
_ANIMATED_CAPABLE_FORMATS = {"webp", "png", "gif"}


class Refused(Exception):
    """可直接展示给 LLM 的可读错误。"""


class _TooSlow(BaseException):
    """软时限到了。不继承 Exception，免得被 bs4、pypdf、Pillow 里的 ``except Exception`` 吞掉。"""


@contextlib.contextmanager
def _soft_deadline() -> Iterator[None]:
    """进程启动满 soft_seconds 时，在 with 块里抛出 ``_TooSlow``，让调用方改给次一等的结果。

    打断发生在 Python 代码里；单次 C 调用（正则替换、一帧的编码）要等它返回，拖得更久的由内核上限收场。
    """
    done = threading.Event()

    def interrupt(*_: Any) -> None:
        if not done.is_set():
            raise _TooSlow

    def watch() -> None:
        wait = _STARTED + _limits["soft_seconds"] - time.monotonic()
        while not done.wait(max(0.0, wait)):
            _thread.interrupt_main()
            wait = 1.0  # 析构函数里抛出的异常会丢：没停下来就一秒后再打断一次

    signal.signal(signal.SIGINT, interrupt)
    try:
        threading.Thread(target=watch, daemon=True).start()
        yield
    finally:
        done.set()


def _normalize_image_format(fmt: str | None) -> str:
    """规范化图片格式名（jpg -> jpeg，统一小写）。

    MPO 是带第二张图（预览、景深等）的 JPEG，很多手机这样拍：当静态 JPEG，不用转换时原样回传。
    """
    normalized = str(fmt or "").strip().lower()
    return "jpeg" if normalized in {"jpg", "mpo"} else normalized


# --------------------------------------------------------------------------- #
# 网页 / JSON / 文本
# --------------------------------------------------------------------------- #


def _decode_text(data: bytes, charset: str | None, content_type: str) -> str:
    """按响应头的 charset 解码；头里没有时用页面自己的声明（<meta charset> / XML 声明），再退回 UTF-8。"""
    is_markup = "html" in content_type or "xml" in content_type or content_type in {"", "application/octet-stream"}
    declared = None
    if not charset and is_markup:
        # HTML 标准要求声明写在前 1024 字节内，放宽到 4 KB 容忍不规范页面。
        # 不扫更长：bs4 的匹配在大量未闭合的 “<meta” 上是平方级的
        declared = EncodingDetector.find_declared_encoding(data[:4096], is_html=True, search_entire_document=True)
    try:
        codec = codecs.lookup(charset or declared or "utf-8").name
        if codec in {"gb2312", "gbk"}:  # WHATWG 编码标准：按超集解码（网页常在 gb2312 下用 GBK 字）
            codec = "gb18030"
        elif codec in {"punycode", "idna"}:  # 不是网页编码
            codec = "utf-8"
        elif declared and codec.startswith(("utf-16", "utf-32")):
            codec = "utf-8"  # HTML 标准：能按 ASCII 读到这句声明，页面就不可能是 UTF-16 / 32
        return data.decode(codec, errors="replace")
    except (LookupError, ValueError):
        return data.decode("utf-8", errors="replace")


def _json_metadata(document: Any) -> dict[str, str]:
    """从 JSON 文档中提取常见展示字段。"""
    metadata: dict[str, str] = {}
    if not isinstance(document, dict):
        return metadata
    field_map = (
        ("title", ("title",)),
        ("description", ("description", "summary", "abstract")),
        ("published_at", ("published_at", "publish_time", "date", "created_at", "updated_at")),
    )
    for target, keys in field_map:
        for key in keys:
            value = document.get(key)
            if value not in (None, ""):
                metadata[target] = str(value).strip()
                break
    return metadata


def _json_to_markdown(text: str, metadata: dict[str, str]) -> str:
    """将 JSON 文本格式化为 Markdown 代码块；解析失败时原样返回。"""
    pieces: list[str] = []
    size = 0
    try:
        document = json.loads(text.lstrip("\ufeff").strip())
        metadata.update(_json_metadata(document))
        # 缩进随嵌套层数放大（40 KB、300 层会变成 12 MB），写到文本上限为止
        for piece in json.JSONEncoder(ensure_ascii=False, indent=2).iterencode(document):
            pieces.append(piece)
            size += len(piece)
            if size > _limits["text_chars"]:
                break
    except (ValueError, RecursionError):  # 不是 JSON、整数太长或嵌套太深
        return text
    return "```json\n" + "".join(pieces) + "\n```"


def _html_metadata(soup: BeautifulSoup) -> dict[str, str]:
    """从 HTML 提取标题与常见 meta 字段。"""
    metadata: dict[str, str] = {}
    if soup.title and soup.title.string:
        title = soup.title.string.strip()
        if title:
            metadata["title"] = title

    tags = soup.find_all("meta")

    def meta_value(*names: str) -> str:
        for name in names:
            found = [tag for key in ("name", "property") for tag in tags if tag.get(key) == name]
            if found and found[0].get("content"):
                return str(found[0]["content"]).strip()
        return ""

    description = meta_value("description", "og:description", "twitter:description")
    if description:
        metadata["description"] = description
    published_at = meta_value(
        "article:published_time",
        "og:article:published_time",
        "pubdate",
        "date",
        "publishdate",
    )
    if published_at:
        metadata["published_at"] = published_at
    og_title = meta_value("og:title", "twitter:title")
    if og_title and "title" not in metadata:
        metadata["title"] = og_title
    return metadata


def _join_url(base_url: str, link: str) -> str:
    """补全相对链接；拼不出来的（如 ``http://[your-server]/``）原样保留。"""
    try:
        return urljoin(base_url, link)
    except ValueError:
        return link


class _PlainText(HTMLParser):
    """只取正文文字，不建树：再怪的 HTML 也是一遍扫完。"""

    def __init__(self) -> None:
        super().__init__()
        self.pieces: list[str] = []
        self._tag = ""

    def handle_starttag(self, tag: str, attrs: Any) -> None:
        self._tag = tag

    def handle_endtag(self, tag: str) -> None:
        self._tag = ""

    def handle_data(self, data: str) -> None:
        if self._tag not in {"script", "style"} and (text := data.strip()):
            self.pieces.append(text)


def _is_text(node: Any) -> bool:
    return isinstance(node, NavigableString) and not isinstance(node, PreformattedString)


def _join_adjacent_text(soup: BeautifulSoup) -> None:
    """相邻的文字节点并成一段。

    与 bs4 的 ``smooth()`` 结果相同；它两两拼接，几万段相邻的文字（每行一个多余的 ``</br>``）要十几秒。
    """
    for tag in [soup, *soup.find_all(True)]:
        children = list(tag.contents)
        if any(_is_text(first) and _is_text(second) for first, second in zip(children, children[1:])):
            tag.clear()
            for is_text, run in groupby(children, _is_text):
                for child in ["".join(run)] if is_text else run:
                    tag.append(child)


def _tree_to_markdown(html: str, base_url: str, metadata: dict[str, str]) -> str:
    """剔除噪声标签、补全相对链接后将 HTML 转为 Markdown。"""
    soup = BeautifulSoup(html, "html.parser")
    metadata.update(_html_metadata(soup))
    for tag in soup(["script", "style", "noscript", "template"]):
        tag.decompose()
    _join_adjacent_text(soup)  # 剔除标签后相邻的两段文字并成一段，空白才会按一段处理
    for anchor in soup.find_all("a", href=True):
        anchor["href"] = _join_url(base_url, anchor["href"])
    for img in soup.find_all("img"):
        if img.get("src"):
            img["src"] = _join_url(base_url, img["src"])
    return MarkdownConverter(heading_style="ATX").convert_soup(soup).strip()


def _html_to_markdown(html: str, base_url: str, metadata: dict[str, str]) -> tuple[str, str]:
    """HTML 转 Markdown，转不成时给纯文本。返回 (正文, 说明)。"""
    try:
        with _soft_deadline():
            return _tree_to_markdown(html, base_url, metadata), ""
    except (Exception, _TooSlow):
        pass  # 太慢、内存不够、嵌套太深，或写法让 markdownify 出错
    gc.collect()  # bs4 的树是循环引用，先把内存还掉
    parser = _PlainText()
    parser.feed(html)
    parser.close()
    return "\n".join(parser.pieces), "页面太大或结构异常，没能转成 Markdown，以下是纯文本（没有链接和格式）"


def page(
    data: bytes, *, content_type: str, charset: str | None, base_url: str
) -> tuple[dict[str, Any], str]:
    """把文本 / HTML / JSON 正文转为 Markdown，并提取元信息。"""
    text = _decode_text(data, charset, content_type)
    metadata: dict[str, str] = {"content_type": content_type or "text/plain"}
    note = ""
    if content_type == "application/json" or text.lstrip("\ufeff").strip()[:1] in {"{", "["}:
        text = _json_to_markdown(text, metadata)
    elif "html" in content_type or content_type in {"", "application/octet-stream"}:
        text, note = _html_to_markdown(text, base_url, metadata)
    elif not (content_type.startswith("text/") or content_type == "application/xml"):
        raise Refused(f"不支持直接解析的内容类型：{content_type}（可尝试启用 jina）")
    return {"metadata": metadata, "note": note}, text


# --------------------------------------------------------------------------- #
# PDF
# --------------------------------------------------------------------------- #


def pdf(data: bytes) -> tuple[dict[str, Any], str]:
    """用 pypdf 从 PDF 字节提取文本并转为分页 Markdown；中途停下时给出已读完的页。"""
    metadata: dict[str, str] = {"content_type": "application/pdf"}
    parts: list[str] = []
    note = ""
    index = total = size = 0
    try:
        with _soft_deadline():
            reader = PdfReader(BytesIO(data))
            for field in ("title", "author"):
                value = getattr(reader.metadata, field, None)
                if value:
                    metadata[field] = str(value).strip()
            total = len(reader.pages)
            for index in range(total):
                text = (reader.pages[index].extract_text() or "").strip()
                if text:
                    parts.append(f"## 第 {index + 1} 页\n\n{text}")
                    size += len(text)
                    if size > _limits["text_chars"]:
                        break
    except (Exception, _TooSlow):
        if not parts:
            raise
        note = f"PDF 太大或内容异常，共 {total} 页，只读到第 {index} 页"
    if not parts:
        raise Refused("未能从 PDF 提取到文本（可能是扫描件或图片型 PDF），请启用 jina 后重试")
    return {"metadata": metadata, "note": note}, "\n\n".join(parts)


# --------------------------------------------------------------------------- #
# 图片
# --------------------------------------------------------------------------- #


def _open_image(data: bytes) -> Image.Image:
    """校验图片并解码首帧。"""
    with Image.open(BytesIO(data), formats=_IMAGE_FORMATS) as probe:
        probe.verify()
    image = Image.open(BytesIO(data), formats=_IMAGE_FORMATS)
    image.load()
    return image


def _has_second_frame(data: bytes) -> bool:
    """是不是动图 / 多页图。不问总帧数：TIFF 要逐帧走完才知道，几十万帧要走很久。

    第二帧读不出来（帧序错乱、索引里的第二张图被删掉了等）就当静态图，用首帧。
    """
    try:
        with Image.open(BytesIO(data), formats=_IMAGE_FORMATS) as image:
            if image.format == "MPO":  # 第二张不是下一帧
                return False
            image.seek(1)
    except Exception:  # 只有一帧时是 EOFError，坏掉的后续帧什么异常都有
        return False
    return True


def _flatten_for_jpeg(image: Image.Image) -> Image.Image:
    """JPEG 不支持透明通道，将带 alpha 的图片平铺到白色背景。"""
    if image.mode in {"RGBA", "LA", "PA"} or (image.mode == "P" and "transparency" in image.info):
        rgba_image = image.convert("RGBA")
        background = Image.new("RGB", rgba_image.size, (255, 255, 255))
        background.paste(rgba_image, mask=rgba_image.split()[-1])
        return background
    return image.convert("RGB")


def _coerce_rgb_like(image: Image.Image) -> Image.Image:
    """将冷门色彩模式（CMYK / P / I;16 等）规范到 webp/png 可编码的模式。"""
    if image.mode in {"RGB", "RGBA", "L", "LA"}:
        return image
    if image.mode == "P":
        return image.convert("RGBA" if "transparency" in image.info else "RGB")
    return image.convert("RGBA" if "A" in image.getbands() else "RGB")


def _transpose_by_exif(image: Image.Image) -> Image.Image:
    """按相机方向把像素转正。

    原图的 EXIF 本来就不进结果，先从 info 里摘掉：exif_transpose 会把它写回去，里面有写不回去的标签
    （例如 ResolutionUnit 记成了文字）时整张图就失败了。方向在摘掉之前读出来，Pillow 记着。
    """
    image.getexif()
    for key in ("exif", "Raw profile type exif"):
        image.info.pop(key, None)
    return ImageOps.exif_transpose(image)


def _resize_keep_aspect(image: Image.Image, factor: float) -> Image.Image:
    """按比例缩小图片，保持纵横比，最小边长 16 像素。"""
    new_width = max(16, round(image.width * factor))
    new_height = max(16, round(image.height * factor))
    # reducing_gap：先整数倍缩小再重采样。3.0 是 Pillow 文档给出的、与直接重采样几乎无差别的值；
    # 1600 万 x 1 的图直接重采样要多占 732 MB，这样只要 1 MB
    return _coerce_rgb_like(image).resize(
        (new_width, new_height), Image.Resampling.LANCZOS, reducing_gap=3.0
    )


def _quality_adjustable(fmt: str) -> bool:
    """输出是否能通过降质量缩小体积：png / gif 不行，只能缩像素尺寸。"""
    return fmt in {"webp", "jpeg"}


def _encode_static_image(image: Image.Image, fmt: str, quality: int | None) -> bytes:
    """将单帧静态图编码为目标格式字节（png / gif 忽略 quality）。"""
    buffer = BytesIO()
    if fmt == "jpeg":
        _flatten_for_jpeg(image).save(buffer, format="JPEG", quality=quality or 80, optimize=True)
    elif fmt == "webp":
        _coerce_rgb_like(image).save(buffer, format="WEBP", quality=quality or 80, method=4)
    elif fmt == "png":
        _coerce_rgb_like(image).save(buffer, format="PNG", optimize=True)
    elif fmt == "gif":
        image.convert("RGB").save(buffer, format="GIF")
    else:
        raise Refused(f"不支持的转换目标格式：{fmt}")
    return buffer.getvalue()


def _encode_source_animation(image: Image.Image, fmt: str, quality: int | None) -> bytes:
    """把多帧原图直接存为动态 WebP / GIF（入站路径）。"""
    buffer = BytesIO()
    options = {"quality": quality or 80} if fmt == "webp" else {}
    image.save(buffer, format=fmt.upper(), save_all=True, **options)
    return buffer.getvalue()


def _encode_to_fit(
    encode: Callable[[int | None], bytes],
    fmt: str,
    target_size: int,
    quality_start: int,
    quality_floor: int,
) -> tuple[bytes, int | None, bool]:
    """编码到不超过 target_size：webp / jpeg 按 ``q × sqrt(target/actual)`` 启发式跳跃，png / gif 只编一次。

    Returns:
        (编码结果, 最终质量, 是否满足大小目标)
    """
    if not _quality_adjustable(fmt):
        encoded = encode(None)
        return encoded, None, len(encoded) <= target_size
    quality = max(quality_floor, min(100, quality_start))
    encoded = b""
    for _ in range(_MAX_INBOUND_QUALITY_ITERATIONS):
        encoded = encode(quality)
        if len(encoded) <= target_size:
            return encoded, quality, True
        if quality <= quality_floor:
            break
        estimated = int(quality * math.sqrt(target_size / len(encoded)))
        quality = max(quality_floor, min(quality - 5, estimated))
    return encoded, quality, False


def _image_answer(encoded: bytes, fmt: str, **extra: Any) -> tuple[dict[str, Any], bytes]:
    with Image.open(BytesIO(encoded)) as probe:
        width, height = probe.size
    return {"format": fmt, "width": width, "height": height, **extra}, encoded


def inbound_image(
    data: bytes,
    *,
    acceptable_formats: list[str],
    convert_format: str,
    max_image_size: int,
    max_dimension: int,
    quality_start: int,
    quality_floor: int,
) -> tuple[dict[str, Any], bytes]:
    """直接抓取图片 URL 时的转码 / 预处理（入站 content_items 路径）。

    同时满足「格式在 ``acceptable_formats`` 内」「体积 ≤ ``max_image_size``」
    「最长边 ≤ ``max_dimension``」时原样回传（回答里不带字节，父进程用它手里的）；否则按
    ``convert_format``、``quality_start`` / ``quality_floor`` 预处理编码，以 ``max_image_size`` 为体积目标，
    并遵守 ``max_dimension`` 预缩放。
    """
    image = _open_image(data)
    animated = _has_second_frame(data)
    source = {
        "original_format": _normalize_image_format(image.format) or "unknown",
        "original_size": len(data),
        "animated": animated,
    }
    oversized = max(image.size) > max_dimension
    if source["original_format"] in acceptable_formats and len(data) <= max_image_size and not oversized:
        return {
            "format": source["original_format"],
            "width": image.width,
            "height": image.height,
            "converted": False,
            "quality": None,
            "downscaled": False,
            "animation_preserved": animated,
            **source,
        }, b""

    if animated and not oversized and convert_format in {"webp", "gif"}:
        try:
            with _soft_deadline():
                encoded, quality, fits = _encode_to_fit(
                    lambda q: _encode_source_animation(image, convert_format, q),
                    convert_format, max_image_size, quality_start, quality_floor,
                )
            if fits:
                return _image_answer(
                    encoded, convert_format,
                    converted=True, quality=quality, downscaled=False, animation_preserved=True, **source,
                )
        except (Exception, _TooSlow):
            pass  # 太慢、内存不够或各帧尺寸不一：只取首帧
        image = _open_image(data)

    # 重新编码后 EXIF 不在了：先按相机方向转正
    image = _transpose_by_exif(image)
    downscaled = False
    if oversized:
        image = _resize_keep_aspect(image, max_dimension / max(image.size))
        downscaled = True
    encoded, quality, fits = _encode_to_fit(
        lambda q: _encode_static_image(image, convert_format, q),
        convert_format, max_image_size, quality_start, quality_floor,
    )
    for _ in range(_MAX_INBOUND_DOWNSCALE_ITERATIONS):
        if fits or min(image.size) <= 16:
            break
        factor = max(0.3, min(0.95, math.sqrt(max_image_size / len(encoded))))
        image = _resize_keep_aspect(image, factor)
        downscaled = True
        quality = quality_floor if _quality_adjustable(convert_format) else None
        encoded = _encode_static_image(image, convert_format, quality)
        fits = len(encoded) <= max_image_size
    return _image_answer(
        encoded, convert_format,
        converted=True, quality=quality, downscaled=downscaled, animation_preserved=False, **source,
    )


def _encode_animated(image: Image.Image, fmt: str, quality: int) -> bytes:
    """把多帧图片整体转为动画，保留每帧时长与循环次数。

    webp 输出为动态 WebP，png 输出为 APNG，gif 输出为动态 GIF；均保留逐帧时长与 loop。
    一次性整图编码（不做多轮质量搜索），符合单次压缩的资源约束。
    """
    frames: list[Image.Image] = []
    durations: list[int] = []
    for frame in ImageSequence.Iterator(image):
        frames.append(frame.convert("RGBA"))
        durations.append(int(frame.info.get("duration", _DEFAULT_FRAME_DURATION_MS)) or _DEFAULT_FRAME_DURATION_MS)

    options: dict[str, Any] = {
        "webp": {"quality": quality, "method": 4},
        "png": {"optimize": True, "compress_level": 9},  # APNG：PNG 无损，固定最高压缩率
        "gif": {"disposal": 2},  # Pillow 会把 RGBA 帧量化到调色板
    }[fmt]
    buffer = BytesIO()
    frames[0].save(
        buffer,
        format=fmt.upper(),
        save_all=True,
        append_images=frames[1:],
        duration=durations,
        loop=int(image.info.get("loop", 0)),
        **options,
    )
    return buffer.getvalue()


def _estimate_quality_and_scale(
    image: Image.Image,
    fmt: str,
    target_size: int,
    quality_start: int,
    quality_floor: int,
) -> tuple[int, float]:
    """单次估算满足目标体积所需的质量，必要时附加一个等比缩放比例。

    做法：把图片等比缩到不超过 ``_PROBE_MAX_PIXELS`` 像素做一次试编码，按像素数
    外推全尺寸体积，再用 ``q × sqrt(目标/实际)`` 启发式反解质量。质量下限仍不够时，
    按“体积近似随质量平方变化”的同一模型补一个缩放比例，保证仍然只做单次全尺寸编码。

    png / gif 没有质量可调，超出目标时直接按“体积随像素数线性变化”反解缩放比例。

    Returns:
        (估算质量, 缩放比例)；比例为 1.0 表示无需缩放。
    """
    pixels = image.width * image.height
    probe = image
    if pixels > _PROBE_MAX_PIXELS:
        probe = _resize_keep_aspect(image, math.sqrt(_PROBE_MAX_PIXELS / pixels))
    probe_encoded = _encode_static_image(probe, fmt, quality_start)
    estimated_full = len(probe_encoded) * pixels / (probe.width * probe.height)

    if estimated_full <= target_size:
        return quality_start, 1.0

    if not _quality_adjustable(fmt):
        # png / gif：只能缩小像素尺寸
        scale = math.sqrt(target_size / estimated_full)
        return quality_start, max(0.1, min(1.0, scale))

    estimated_quality = int(quality_start * math.sqrt(target_size / estimated_full))
    if estimated_quality >= quality_floor:
        return estimated_quality, 1.0

    # 质量压到下限仍不够：按 q² 体积模型估算下限时的体积，反解需要的缩放比例
    estimated_at_floor = estimated_full * (quality_floor / quality_start) ** 2
    scale = math.sqrt(target_size / estimated_at_floor)
    return quality_floor, max(0.1, min(1.0, scale))


def vlm_image(
    data: bytes,
    *,
    min_dimension: int,
    convert_format: str,
    target_image_size: int,
    max_dimension: int,
    max_quality: int,
    min_quality: int,
    animated_policy: str,
    max_animation_frames: int,
) -> tuple[dict[str, Any], bytes]:
    """VLM 图片描述前的转码 / 压缩（始终按 ``target_image_size`` 估算体积、单次编码）。

    ``source`` 是原图的尺寸与格式；最短边小于 ``min_dimension``（疑似图标）时只有它，没有图片字节。
    """
    image = _open_image(data)
    source = {
        "width": image.width, "height": image.height, "format": _normalize_image_format(image.format),
    }
    if min(image.size) < min_dimension:
        return {"source": source}, b""

    if (
        animated_policy == "keep_animated"
        and convert_format in _ANIMATED_CAPABLE_FORMATS
        and _has_second_frame(data)
    ):
        encoded = b""
        try:
            with _soft_deadline():
                if not max_animation_frames or image.n_frames <= max_animation_frames:
                    encoded = _encode_animated(image, convert_format, max_quality)
        except (Exception, _TooSlow):
            pass  # 太慢、内存不够或各帧尺寸不一：只取首帧
        if encoded and len(encoded) <= target_image_size:
            return _image_answer(encoded, convert_format, source=source)
        image = _open_image(data)

    # EXIF 方向必须先转正：转码后 EXIF 会丢失
    image = _transpose_by_exif(image)
    image = _flatten_for_jpeg(image) if convert_format == "jpeg" else _coerce_rgb_like(image)
    if max(image.size) > max_dimension:
        image = _resize_keep_aspect(image, max_dimension / max(image.size))
    target_size = int(target_image_size * _SINGLE_PASS_TARGET_RATIO)
    quality, scale = _estimate_quality_and_scale(image, convert_format, target_size, max_quality, min_quality)
    if scale < 1.0:
        image = _resize_keep_aspect(image, scale)
    return _image_answer(_encode_static_image(image, convert_format, quality), convert_format, source=source)


def image_info(data: bytes) -> tuple[dict[str, Any], bytes]:
    """图片的尺寸与格式（来自文件头）。"""
    with Image.open(BytesIO(data), formats=_IMAGE_FORMATS) as image:
        return {
            "width": image.width, "height": image.height, "format": _normalize_image_format(image.format),
        }, b""


# --------------------------------------------------------------------------- #
# 子进程入口
# --------------------------------------------------------------------------- #


def load_libraries(task: str) -> None:
    """只导入这项任务用到的库：启动快约 0.1 秒，缺一个库也不影响其它任务。"""
    global BeautifulSoup, EncodingDetector, NavigableString, PreformattedString, MarkdownConverter
    global PdfReader, Image, ImageOps, ImageSequence
    if task in _IMAGE_TASKS:
        from PIL import Image, ImageOps, ImageSequence

        for name in ("Jpeg", "Png", "Gif", "WebP", "Bmp", "Tiff", "Avif", "Ico"):
            with contextlib.suppress(ImportError):  # AVIF 从 Pillow 11.3 起才有
                importlib.import_module(f"PIL.{name}ImagePlugin")
                _IMAGE_FORMATS.append(name.upper())
    elif task == "pdf":
        from pypdf import PdfReader
    else:
        from bs4 import BeautifulSoup
        from bs4.dammit import EncodingDetector
        from bs4.element import NavigableString, PreformattedString
        from markdownify import MarkdownConverter


def _set_kernel_limits(cpu_seconds: int, memory_bytes: int) -> None:
    """CPU 时间、地址空间与核心转储的内核上限。Windows 没有 resource 模块，只剩父进程的总时限。"""
    # 整机或容器内存不够时，让内核先杀这个子进程，而不是所有插件共用的进程（只有 Linux 有这个文件）
    with contextlib.suppress(OSError), open("/proc/self/oom_score_adj", "w") as file:
        file.write("1000")
    try:
        import resource
    except ImportError:
        return
    # 软硬上限相同：CPU 超时内核直接 SIGKILL，不产生带页面内容的核心转储
    for name, value in (("RLIMIT_CPU", cpu_seconds), ("RLIMIT_AS", memory_bytes), ("RLIMIT_CORE", 0)):
        with contextlib.suppress(ValueError, OSError):  # 系统不支持这一项（macOS 的 RLIMIT_AS），或已有更低的硬上限
            resource.setrlimit(getattr(resource, name), (value, value))


def _run(task: str, options: dict[str, Any], data: bytes) -> tuple[dict[str, Any], bytes]:
    try:
        answer, result = {
            "page": page,
            "pdf": pdf,
            "inbound_image": inbound_image,
            "vlm_image": vlm_image,
            "image_info": image_info,
        }[task](data, **options)
    except Refused as exc:
        return {"error": str(exc)}, b""
    except (MemoryError, _TooSlow):
        return {"over_limit": True}, b""
    except Exception as exc:
        label = "图片解析失败，可能不是有效的图片文件" if task in _IMAGE_TASKS else "解析失败"
        return {"error": f"{label}（{type(exc).__name__}: {str(exc)[:300]}）"}, b""
    if isinstance(result, bytes):
        return answer, result
    limit = _limits["text_chars"]
    if len(result) > limit:
        cut = f"转换后的正文超过 {limit} 字符，只保留了开头部分"
        answer["note"] = f"{answer['note']}；{cut}" if answer["note"] else cut
    return answer, result[:limit].encode("utf-8", "replace")


def _main() -> int:
    task, limits, parent_path = sys.argv[1], json.loads(sys.argv[2]), json.loads(sys.argv[3])
    _limits.update(limits)
    # 父进程的路径只补缺的（它从用户的 site-packages 与 PYTHONPATH 找到的依赖），排在子进程自己的后面：
    # 别的插件目录里叫 html.py 的文件不能顶掉标准库
    sys.path[:] = dict.fromkeys([*sys.path, *parent_path])
    out = sys.stdout.buffer
    try:
        load_libraries(task)
    except Exception as exc:
        out.write(f"{type(exc).__name__}: {exc}\n".encode("utf-8", "replace"))
        return 1
    _set_kernel_limits(limits["cpu_seconds"], limits["memory_bytes"])
    out.write(b"ready\n")
    out.flush()
    options = json.loads(sys.stdin.buffer.readline())
    answer, result = _run(task, options, sys.stdin.buffer.read())
    # 元信息里可能有落单的代理字符（JSON 的 "\ud800"），与正文一样换成 “?”
    out.write(json.dumps(answer, ensure_ascii=False).encode("utf-8", "replace") + b"\n")
    out.write(result)
    return 0


if __name__ == "__main__":
    sys.exit(_main())
