"""离线冒烟测试：不依赖 MaiBot Host，验证插件可导入与纯逻辑部分行为。

运行方式（在仓库根目录）：
    PYTHONPATH=../maibot-plugin-sdk python tests/smoke_test.py
"""

from __future__ import annotations

import asyncio
import contextlib
import gzip
import inspect
import ipaddress
import json
import os
import socket
import ssl
import struct
import subprocess
import sys
import tempfile
import time
import traceback
import zlib
from base64 import b64decode
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace

import httpx
import tomllib

PLUGIN_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PLUGIN_DIR))

from PIL import Image, features

import plugin as fetch_plugin

_INBOUND = dict(
    acceptable_formats=["jpeg", "png", "gif", "webp"],
    convert_format="webp",
    max_image_size=16 * 1024 * 1024,
    max_dimension=4096,
    quality_start=80,
    quality_floor=10,
)

_VLM = dict(
    min_dimension=1,
    convert_format="webp",
    target_image_size=1024 * 1024,
    max_dimension=2048,
    max_quality=80,
    min_quality=10,
    animated_policy="keep_animated",
    max_animation_frames=512,
)


def _child(task: str, data: bytes, **options: object) -> tuple[dict, bytes]:
    """在真实的子进程里跑一项转换，返回 (回答, 结果字节)。"""
    return asyncio.run(_direct_plugin()._run_child(task, data, **options))


def _page(text: str, content_type: str = "text/html") -> tuple[str, dict]:
    """转换一个页面，返回 (Markdown, 元信息)。"""
    probe = {
        "data": text.encode(), "content_type": content_type, "encoding": None,
        "final_url": "https://example.com/base/", "note": "",
    }
    return asyncio.run(_direct_plugin()._page_to_markdown(probe))


def _make_image_bytes(fmt: str, size: tuple[int, int], noisy: bool = False) -> bytes:
    """生成测试图片字节。noisy=True 时使用随机噪声（难以压缩）。"""
    import random

    image = Image.new("RGB", size, (200, 30, 30))
    if noisy:
        random.seed(7)
        pixels = [
            (random.randint(0, 255), random.randint(0, 255), random.randint(0, 255))
            for _ in range(size[0] * size[1])
        ]
        image.putdata(pixels)
    buffer = BytesIO()
    image.save(buffer, format=fmt.upper())
    return buffer.getvalue()


def _make_detailed_image_bytes(fmt: str, size: tuple[int, int]) -> bytes:
    """生成可中等压缩的细节图。"""
    import random

    random.seed(11)
    low_width = max(1, size[0] // 16)
    low_height = max(1, size[1] // 16)
    low = Image.new("RGB", (low_width, low_height))
    low.putdata(
        [
            (random.randint(0, 255), random.randint(0, 255), random.randint(0, 255))
            for _ in range(low_width * low_height)
        ]
    )
    image = low.resize(size, Image.Resampling.BILINEAR)
    buffer = BytesIO()
    image.save(buffer, format=fmt.upper())
    return buffer.getvalue()


def _make_animated_gif_bytes(size: tuple[int, int], frames: int = 4) -> bytes:
    """生成多帧动画 GIF 字节。"""
    images = [Image.new("RGB", size, ((index * 60) % 256, 30, 200)) for index in range(frames)]
    buffer = BytesIO()
    images[0].save(
        buffer,
        format="GIF",
        save_all=True,
        append_images=images[1:],
        duration=120,
        loop=0,
    )
    return buffer.getvalue()


def test_config_migration_from_1_2_0() -> None:
    """旧版默认应在升级时迁移到新默认，用户自定义值应保留。"""
    default_config = fetch_plugin.FetchUrlConfig().model_dump(mode="python")
    legacy = {
        "plugin": {"enabled": True, "config_version": "1.2.0", "always_visible_for_planner": False},
        "fetch": {"timeout": 15.0, "proxy": "", "max_download_size": 16777216},
        "image": {
            "acceptable_formats": ["jpeg", "png", "gif", "webp"],
            "convert_format": "webp",
            "max_image_size": 2097152,
            "max_dimension": 2048,
            "quality_start": 80,
            "quality_floor": 10,
            "animated_policy": "keep_animated",
            "max_animation_frames": 512,
        },
    }
    merged, changed, notes = fetch_plugin._normalize_fetch_url_config(legacy, default_config)
    assert changed
    assert merged["plugin"]["config_version"] == fetch_plugin.CURRENT_CONFIG_VERSION
    assert merged["fetch"]["max_download_size"] is None
    assert merged["image"]["max_image_size"] is None
    assert merged["image"]["max_dimension"] is None
    assert "animated_policy" not in merged["image"]
    assert notes
    eff = fetch_plugin.resolve_effective_fetch_url_config(fetch_plugin.FetchUrlConfig.model_validate(merged))
    assert eff.max_download_size == 64 * 1024 * 1024
    assert eff.max_image_size == 16 * 1024 * 1024
    assert eff.max_dimension == 4096
    print("ok: config migration 1.2.0 -> current defaults")

    legacy_custom = {
        **legacy,
        "image": {**legacy["image"], "max_image_size": 5 * 1024 * 1024},
    }
    merged_custom, _, _ = fetch_plugin._normalize_fetch_url_config(legacy_custom, default_config)
    assert merged_custom["image"]["max_image_size"] == 5 * 1024 * 1024
    print("ok: customized max_image_size preserved during migration")


def test_config_migration_alt_text_image_renames() -> None:
    default_config = fetch_plugin.FetchUrlConfig().model_dump(mode="python")
    legacy = {
        "plugin": {"enabled": True, "config_version": "1.3.0", "always_visible_for_planner": False},
        "alt_text": {
            "max_images": 3,
            "image": {
                "convert_format": "webp",
                "max_image_size": 524288,
                "max_dimension": 1024,
                "quality_start": 80,
                "quality_floor": 10,
                "animated_policy": "first_frame",
                "max_animation_frames": 512,
            },
        },
    }
    merged, changed, notes = fetch_plugin._normalize_fetch_url_config(legacy, default_config)
    assert changed
    alt_image = merged["alt_text"]["image"]
    assert alt_image["target_image_size"] is None
    assert alt_image["max_quality"] is None
    assert alt_image["min_quality"] is None
    assert alt_image["animated_policy"] is None
    assert "max_image_size" not in alt_image
    assert merged["alt_text"]["max_images"] is None
    assert notes
    eff = fetch_plugin.resolve_effective_fetch_url_config(fetch_plugin.FetchUrlConfig.model_validate(merged))
    assert eff.alt_max_images == 0
    assert eff.alt_image_target_size == 1024 * 1024
    assert eff.alt_image_animated_policy == "keep_animated"
    print("ok: alt_text.image field renames and default bumps")


def test_config_migration_max_images_default_off() -> None:
    default_config = fetch_plugin.FetchUrlConfig().model_dump(mode="python")
    legacy = {
        "plugin": {"enabled": True, "config_version": "1.7.0", "always_visible_for_planner": False},
        "alt_text": {"max_images": 3},
    }
    merged, changed, notes = fetch_plugin._normalize_fetch_url_config(legacy, default_config)
    assert changed
    assert merged["plugin"]["config_version"] == "1.9.0"
    assert merged["alt_text"]["max_images"] is None
    assert any("max_images" in note for note in notes)

    custom = {
        "plugin": {"enabled": True, "config_version": "1.7.0"},
        "alt_text": {"max_images": 5},
    }
    merged_custom, _, _ = fetch_plugin._normalize_fetch_url_config(custom, default_config)
    assert merged_custom["alt_text"]["max_images"] == 5
    print("ok: max_images default 3->0 migration preserves custom values")


def test_get_components_planner_visibility() -> None:
    instance = fetch_plugin.create_plugin()
    components_off = instance.get_components()
    fetch_off = next(
        item for item in components_off if item["name"] == "fetch_url" and item["type"] == "TOOL"
    )
    assert not fetch_off["metadata"].get("core_tool")
    assert fetch_off["metadata"].get("visibility") != "visible"
    assert fetch_off["metadata"].get("timeout_ms") == fetch_plugin.DEFAULT_INVOKE_TIMEOUT_MS

    instance._always_visible_for_planner = True
    components_on = instance.get_components()
    fetch_on = next(
        item for item in components_on if item["name"] == "fetch_url" and item["type"] == "TOOL"
    )
    assert fetch_on["metadata"].get("core_tool") is True
    assert fetch_on["metadata"].get("visibility") == "visible"
    print("ok: get_components planner visibility toggle")


def test_api_fetch_url_component_registered() -> None:
    instance = fetch_plugin.create_plugin()
    components = instance.get_components()
    api = next(
        (item for item in components if item["name"] == "fetch_url" and item["type"] == "API"),
        None,
    )
    assert api is not None, "缺少公开 API 组件 fetch_url"
    assert api["metadata"].get("public") is True
    assert api["metadata"].get("version") == "1"
    assert api["metadata"].get("handler_name") == "api_fetch_url"
    assert api["metadata"].get("timeout_ms") == fetch_plugin.DEFAULT_INVOKE_TIMEOUT_MS
    print("ok: API fetch_url registered public=True")


def test_lrs_procedure_provider_apis_registered() -> None:
    instance = fetch_plugin.create_plugin()
    components = instance.get_components()
    describe = next(
        (item for item in components if item["name"] == "describe_procedures" and item["type"] == "API"),
        None,
    )
    invoke = next(
        (item for item in components if item["name"] == "invoke_procedure" and item["type"] == "API"),
        None,
    )
    assert describe is not None, "缺少 LRS describe_procedures API"
    assert invoke is not None, "缺少 LRS invoke_procedure API"
    assert describe["metadata"].get("public") is True
    assert describe["metadata"].get("version") == "1"
    assert describe["metadata"].get("lunagentic_extension") == "procedures"
    assert describe["metadata"].get("lunagentic_contract") == "1"
    assert invoke["metadata"].get("public") is True
    assert invoke["metadata"].get("version") == "1"
    assert invoke["metadata"].get("timeout_ms") == fetch_plugin.DEFAULT_INVOKE_TIMEOUT_MS

    async def run() -> None:
        envelope = await instance.describe_procedures()
        assert envelope["contract_version"] == "1"
        assert envelope["procedures"][0]["procedure_id"] == "fetch_url.fetch"
        props = envelope["procedures"][0]["arguments_schema"]["properties"]
        assert "return_image" not in props

    asyncio.run(run())
    print("ok: LRS procedure provider APIs registered")


def test_fetch_url_entries_wire_image_defaults() -> None:
    async def run() -> None:
        instance = fetch_plugin.create_plugin()
        calls: list[dict] = []

        async def fake_fetch_url_impl(**kwargs) -> dict:
            calls.append(kwargs)
            return {"success": True, "content": "stub"}

        instance._fetch_url_impl = fake_fetch_url_impl  # type: ignore[method-assign]

        tool_result = await instance.fetch_url(url="https://example.com/tool.png")
        api_result = await instance.api_fetch_url(url="https://example.com/api.png")

        assert tool_result["success"] is True
        assert api_result["success"] is True
        assert [call["return_image"] for call in calls] == [True, False]

    asyncio.run(run())
    print("ok: Tool/API image return defaults wired to true/false")


def test_resolve_effective_defaults() -> None:
    """占位空值应解析为代码内置默认。"""
    cfg = fetch_plugin.FetchUrlConfig()
    eff = fetch_plugin.resolve_effective_fetch_url_config(cfg)
    assert eff.timeout == 15.0
    assert eff.max_download_size == 64 * 1024 * 1024
    assert eff.jina_engine == "browser"
    assert eff.convert_format == "webp"
    assert eff.alt_image_target_size == 1024 * 1024
    assert eff.alt_max_images == 0
    assert eff.llm_rpc_timeout_ms == 120_000
    assert eff.fetch_cache_enabled is True
    assert eff.fetch_cache_ttl_seconds == 30 * 60
    assert eff.fetch_cache_max_entries == 128
    assert eff.user_agent == fetch_plugin.DEFAULT_USER_AGENT

    auto_cfg = fetch_plugin.FetchUrlConfig(
        jina=fetch_plugin.JinaSectionConfig(engine=""),
    )
    assert fetch_plugin.resolve_effective_fetch_url_config(auto_cfg).jina_engine == ""
    print("ok: resolve effective defaults")


def test_fetch_result_cache_ttl() -> None:
    cache = fetch_plugin.FetchResultCache(max_entries=2, ttl_seconds=1)
    cache.put("a", {"kind": "text", "markdown": "hello"})
    assert cache.get("a") == {"kind": "text", "markdown": "hello"}
    cache.put("b", {"kind": "text", "markdown": "world"})
    cache.put("c", {"kind": "text", "markdown": "third"})
    assert cache.get("a") is None
    assert cache.get("c") == {"kind": "text", "markdown": "third"}

    cache.put("expire", {"kind": "text", "markdown": "soon"})
    entry = cache._entries["expire"]
    cache._entries["expire"] = (entry[0] - 2, entry[1])
    assert cache.get("expire") is None
    print("ok: fetch result cache TTL + LRU eviction")


def test_json_format_and_metadata() -> None:
    formatted, metadata = _page('{"title":"示例","description":"说明","count":3}', "application/json")
    assert formatted.startswith("```json") and formatted.endswith("```")
    assert '"title": "示例"' in formatted
    assert metadata["title"] == "示例"
    assert metadata["description"] == "说明"
    # 不是 JSON、整数超过 Python 的位数上限、嵌套太深：原样给出
    for text in ("[oops", "[" + "9" * 5000 + "]", "[" * 100_000 + "]" * 100_000):
        assert _page(text, "application/json")[0] == text
    # 落单的代理字符不能让结果编码失败
    assert "a?b" in _page('{"title": "a\\ud800b"}', "application/json")[1]["title"]
    print("ok: JSON formatting + metadata extraction")


def test_html_metadata_extraction() -> None:
    html = (
        "<html><head><title>页面标题</title>"
        '<meta name="description" content="页面摘要">'
        '<meta property="article:published_time" content="2026-01-01T00:00:00Z">'
        "</head><body><p>正文</p></body></html>"
    )
    metadata = _page(html)[1]
    assert metadata["title"] == "页面标题"
    assert metadata["description"] == "页面摘要"
    assert metadata["published_at"] == "2026-01-01T00:00:00Z"
    metadata = _page('<meta property="og:title" content="甲"><meta name="og:title" content="乙"><p>正文</p>')[1]
    assert metadata["title"] == "乙" and "note" not in metadata, metadata
    print("ok: HTML metadata extraction")


def test_plugin_importable() -> None:
    instance = fetch_plugin.create_plugin()
    assert instance is not None
    default_config = type(instance).build_default_config()
    assert default_config["plugin"]["enabled"] is True
    assert default_config["plugin"]["config_version"] == fetch_plugin.CURRENT_CONFIG_VERSION
    assert default_config["image"]["convert_format"] is None
    assert default_config["alt_text"]["cache_size"] is None
    assert default_config["alt_text"]["image"]["convert_format"] is None
    assert default_config["alt_text"]["image"]["target_image_size"] is None
    assert default_config["alt_text"]["image"]["animated_policy"] is None
    assert "animated_policy" not in default_config["image"]

    config_data = tomllib.loads((PLUGIN_DIR / "config.default.toml").read_text(encoding="utf-8"))
    for section, fields in config_data.items():
        assert section in default_config, f"config.default.toml 中存在未知配置节：{section}"
        for field in fields:
            assert field in default_config[section], f"config.default.toml 中存在未知字段：{section}.{field}"
    print("ok: plugin importable, config model consistent")


def test_shipped_config_template_copied_only_when_missing(tmp_dir: Path) -> None:
    """运行期 config.toml 不入库：缺失时从 config.default.toml 复制，已有配置绝不覆盖。"""
    template = (PLUGIN_DIR / "config.default.toml").read_text(encoding="utf-8")
    (tmp_dir / "config.default.toml").write_text(template, encoding="utf-8")
    assert fetch_plugin._ensure_shipped_config_present(tmp_dir) is True
    assert (tmp_dir / "config.toml").read_text(encoding="utf-8") == template
    (tmp_dir / "config.toml").write_text("[plugin]\nenabled = false\n", encoding="utf-8")
    assert fetch_plugin._ensure_shipped_config_present(tmp_dir) is False
    assert (tmp_dir / "config.toml").read_text(encoding="utf-8") == "[plugin]\nenabled = false\n"
    print("ok: shipped config template copied only when config.toml is missing")


def _assert_no_none(value: object, path: str = "$") -> None:
    assert value is not None, f"配置含 None：{path}"
    if isinstance(value, dict):
        for key, nested in value.items():
            _assert_no_none(nested, f"{path}.{key}")
    elif isinstance(value, list):
        for index, nested in enumerate(value):
            _assert_no_none(nested, f"{path}[{index}]")




def test_webui_blank_optional_scalars_normalize() -> None:
    """WebUI 清空 Optional 数值字段会提交空字符串，应视为留空跟随内置默认。"""
    instance = fetch_plugin.create_plugin()
    normalized, _ = instance.normalize_plugin_config(
        {
            "plugin": {"enabled": True, "config_version": fetch_plugin.CURRENT_CONFIG_VERSION},
            "fetch": {"timeout": "", "max_download_size": "  "},
            "alt_text": {"cache_size": "", "image": {"max_quality": ""}},
        }
    )
    _assert_no_none(normalized)
    assert "timeout" not in normalized.get("fetch", {})
    assert "cache_size" not in normalized.get("alt_text", {})
    print("ok: webui blank optional scalars normalize to defaults")


def test_normalize_omits_none_for_toml_persist() -> None:
    """WebUI 保存会走 normalize → tomlkit；Optional 默认 None 必须被剔除。"""
    instance = fetch_plugin.create_plugin()
    normalized, _ = instance.normalize_plugin_config({})
    _assert_no_none(normalized)
    assert "max_download_size" not in normalized["fetch"]
    assert "cache_size" not in normalized["alt_text"]
    print("ok: normalize omits None for toml persist")


def test_inbound_passthrough_acceptable_format() -> None:
    data = _make_image_bytes("png", (64, 64))
    info, body = _child("inbound_image", data, **_INBOUND)
    assert info["converted"] is False and body == b""  # 父进程用它手里的原字节
    print("ok: acceptable small image passes through untouched")


def test_inbound_preprocess_oversized_dimension() -> None:
    # 体积与格式均可接受，但最长边超过 max_dimension → 预处理编码
    data = _make_image_bytes("png", (3000, 2000))
    info, _ = _child("inbound_image", data, **{**_INBOUND, "max_dimension": 2048})
    assert info["converted"] is True and info["downscaled"] is True
    assert info["format"] == "webp"
    assert (info["width"], info["height"]) == (2048, 1365)
    print("ok: oversized dimension preprocessed and downscaled")


def test_inbound_preprocess_oversized_acceptable_format() -> None:
    # 可接受格式但超过 max_image_size → 预处理编码
    data = _make_image_bytes("png", (1200, 1200), noisy=True)
    info, body = _child("inbound_image", data, **{**_INBOUND, "max_image_size": 200 * 1024})
    assert info["converted"] is True
    assert info["format"] == "webp"
    assert len(body) <= 200 * 1024
    print("ok: oversized acceptable format preprocessed to webp")


def test_inbound_format_conversion() -> None:
    data = _make_image_bytes("bmp", (64, 64))
    for target in ("webp", "jpeg", "png", "gif"):
        info, body = _child("inbound_image", data, **{**_INBOUND, "convert_format": target})
        assert info["converted"] is True and info["format"] == target
        with Image.open(BytesIO(body)) as img:
            assert img.format == target.upper()
    print("ok: unsupported format converted to every target format")


def test_only_ordinary_picture_formats_are_opened() -> None:
    """R1-M1：EPS（也可以藏在 IPTC 里）会让 Pillow 调用 Ghostscript 执行发来的脚本；子进程只认常见的图片格式。"""

    def field(record: int, dataset: int, body: bytes) -> bytes:
        return bytes([0x1C, record, dataset]) + struct.pack(">H", len(body)) + body

    eps = b"%!PS-Adobe-3.0 EPSF-3.0\n%%BoundingBox: 0 0 20 20\n0 0 20 20 rectfill\nshowpage\n%%EOF\n"
    iptc = (
        field(3, 60, b"\x01\x00") + field(3, 20, struct.pack(">H", 20)) + field(3, 30, struct.pack(">H", 20))
        + field(3, 120, b"\x05") + field(8, 10, eps)
    )
    for data in (eps, iptc, _make_image_bytes("ppm", (20, 20))):
        for task, options in (("image_info", {}), ("inbound_image", _INBOUND), ("vlm_image", _VLM)):
            try:
                answer = _child(task, data, **options)[0]
            except fetch_plugin.FetchUrlError as exc:
                assert "图片解析失败" in str(exc) and "UnidentifiedImageError" in str(exc), (task, data[:4], exc)
            else:
                raise AssertionError((task, data[:4], answer))
    for fmt in ("jpeg", "png", "gif", "webp", "bmp", "tiff", "avif", "ico"):
        if fmt != "avif" or features.check("avif"):
            info = _child("image_info", _make_image_bytes(fmt, (32, 32)))[0]
            assert info == {"width": 32, "height": 32, "format": fmt}, info
    print("ok: only ordinary picture formats are opened, never EPS")


def test_pdf_text_and_scanned_pdf() -> None:
    answer, body = _child("pdf", _pdf(2, 1))
    assert body.decode() == "## 第 1 页\n\nab\n\n## 第 2 页\n\nab" and not answer["note"], (answer, body)
    try:
        _child("pdf", _pdf(1, 0))
    except fetch_plugin.FetchUrlError as exc:
        assert "扫描件" in str(exc), exc
    else:
        raise AssertionError("没有文字的 PDF 应报错")
    print("ok: a PDF's text comes back page by page, a scanned one says why not")


def test_vlm_prepare_always_compresses() -> None:
    data = _make_image_bytes("png", (256, 256))
    info, body = _child("vlm_image", data, **{**_VLM, "min_dimension": 64})
    assert info["format"] == "webp" and info["source"] == {"width": 256, "height": 256, "format": "png"}
    with Image.open(BytesIO(body)) as img:
        assert img.format == "WEBP"
    print("ok: VLM prepare always compresses via vlm pipeline")


def test_vlm_prepare_skips_small_icons() -> None:
    data = _make_image_bytes("png", (32, 32))
    info, body = _child("vlm_image", data, **{**_VLM, "min_dimension": 128})
    assert body == b"" and info["source"]["width"] == 32
    print("ok: VLM prepare skips icons below min_dimension")


def test_animations_are_kept() -> None:
    data = _make_animated_gif_bytes((64, 64), frames=4)
    to_webp = {**_INBOUND, "acceptable_formats": ["png"]}
    for task, options in (("vlm_image", _VLM), ("inbound_image", to_webp)):
        for target in ("webp", "gif"):
            info, body = _child(task, data, **{**options, "convert_format": target})
            with Image.open(BytesIO(body)) as img:
                assert (img.format, img.n_frames) == (target.upper(), 4), (task, target, img.n_frames)
    # 原样回传不重新编码，动图保持原样
    info, body = _child("inbound_image", data, **_INBOUND)
    assert info["converted"] is False and info["animation_preserved"] is True
    print("ok: animated gif kept as animation")


def test_animation_falls_back_to_first_frame() -> None:
    gif = _make_animated_gif_bytes((64, 64), frames=4)
    growing = _gif_with_growing_canvas((16, 16), (200, 200), 3)
    pages = [Image.new("RGB", (8, 8)), Image.new("RGB", (64, 64))]
    buffer = BytesIO()
    pages[0].save(buffer, format="TIFF", save_all=True, append_images=pages[1:])
    to_webp = {**_INBOUND, "acceptable_formats": ["png"]}
    cases = {
        "first_frame policy": ("vlm_image", gif, {**_VLM, "animated_policy": "first_frame"}, 64),
        "too many frames": ("vlm_image", gif, {**_VLM, "max_animation_frames": 3}, 64),
        "target cannot animate": ("vlm_image", gif, {**_VLM, "convert_format": "jpeg"}, 64),
        "growing canvas, VLM": ("vlm_image", growing, _VLM, 16),
        "growing canvas, inbound": ("inbound_image", growing, to_webp, 16),
        "TIFF pages of two sizes": ("inbound_image", buffer.getvalue(), to_webp, 8),
        "over the dimension limit": ("inbound_image", gif, {**to_webp, "max_dimension": 32}, 32),
    }
    for name, (task, data, options, width) in cases.items():
        info, body = _child(task, data, **options)
        with Image.open(BytesIO(body)) as img:
            assert getattr(img, "n_frames", 1) == 1 and img.width == info["width"] == width, (name, info)
    # 描述路径：动图编码超过软时限也退回首帧。体积目标给足，免得编完的动图只因太大而退回首帧
    with _patched("_CHILD_LIMITS", _SMALL_LIMITS):
        options = {**_VLM, "max_animation_frames": 0, "target_image_size": 64 * 1024 * 1024}
        info, body = _child("vlm_image", _tiny_frames_gif(80_000), **options)
    with Image.open(BytesIO(body)) as img:
        assert getattr(img, "n_frames", 1) == 1 and img.size == (1, 1), img.size
    print("ok: animations that cannot be kept come back as their first frame")


def _two_colour(size: tuple[int, int] = (300, 200)) -> Image.Image:
    """红底，左上角一块绿：看得出有没有转过方向。"""
    image = Image.new("RGB", size, (200, 30, 30))
    image.paste((30, 200, 30), (0, 0, size[0] // 3, size[1] // 3))
    return image


def _camera_bytes(fmt: str, orientation: int = 1) -> bytes:
    """带 EXIF 相机方向的 JPEG；fmt="MPO" 时里面还有第二张图。"""
    exif = Image.Exif()
    exif[0x0112] = orientation
    second = {"save_all": True, "append_images": [Image.new("RGB", (300, 200), (30, 30, 200))]} if fmt == "MPO" else {}
    buffer = BytesIO()
    _two_colour().save(buffer, format=fmt, exif=exif.tobytes(), **second)
    return buffer.getvalue()


def _broken_second_frames() -> dict[str, bytes]:
    """首帧完好、第二帧读不出来的三种图。"""
    frames = [Image.new("RGB", (64, 48), (index * 90, 10, 200)) for index in range(3)]
    animations = {}
    for fmt in ("PNG", "GIF"):
        buffer = BytesIO()
        frames[0].save(buffer, format=fmt, save_all=True, append_images=frames[1:], duration=90)
        animations[fmt] = buffer.getvalue()
    png = animations["PNG"]
    control = png.index(b"fcTL", png.index(b"fcTL") + 4)  # 第二帧的控制块：把它的序号改乱
    body = b"fcTL" + struct.pack(">I", 9) + png[control + 8 : control + 30]
    gif = animations["GIF"]
    descriptor = gif.index(b"\x21\xf9", gif.index(b"\x21\xf9") + 2)  # 第二帧从这里起只剩半个
    descriptor = gif.index(b"\x2c", descriptor)
    mpo = _camera_bytes("MPO")
    return {
        "png": png[:control] + body + struct.pack(">I", zlib.crc32(body)) + png[control + 34 :],
        "gif": gif[:descriptor] + b"\x2c\0\0",
        "jpeg": mpo[: mpo.index(b"\xff\xd9\xff\xd8") + 2],  # 索引里写着两张，第二张被删掉了
    }


def test_broken_later_frame_does_not_fail_the_picture() -> None:
    """R1-8：后面的帧读不出来，用首帧。"""
    for fmt, data in _broken_second_frames().items():
        info, body = _child("inbound_image", data, **_INBOUND)
        assert (info["converted"], info["format"], info["animated"], body) == (False, fmt, False, b""), (fmt, info)
        for task, options in (("inbound_image", {**_INBOUND, "max_dimension": 32}), ("vlm_image", _VLM)):
            info, body = _child(task, data, **options)
            with Image.open(BytesIO(body)) as img:
                assert getattr(img, "n_frames", 1) == 1 and img.width == info["width"], (fmt, task, info)
    print("ok: a broken later frame leaves the first frame")


def test_camera_rotation_survives_reencoding() -> None:
    """R1-9：重新编码后 EXIF 没了，像素要先按相机方向转正（6 = 顺时针 90 度）。

    H2-1：EXIF 里有 Pillow 写不回去的标签（ResolutionUnit 记成了文字）的照片也照样转正，不能整张失败；
    整段坏掉的 EXIF 读不出方向，按原样编码。
    """
    entries = struct.pack("<HHIHH", 0x0112, 3, 1, 6, 0) + struct.pack("<HHI4s", 0x0128, 2, 4, b"abc\0")
    odd = BytesIO()
    _two_colour().save(odd, format="JPEG", exif=b"Exif\0\0II*\0" + struct.pack("<IH", 8, 2) + entries + bytes(4))
    cases = {fmt: _camera_bytes(fmt, orientation=6) for fmt in ("JPEG", "MPO")} | {"odd tag": odd.getvalue()}
    for name, data in cases.items():
        for task, options, size in (
            ("inbound_image", {**_INBOUND, "max_dimension": 128}, (85, 128)),
            ("vlm_image", _VLM, (200, 300)),
        ):
            body = _child(task, data, **options)[1]
            with Image.open(BytesIO(body)) as img:
                assert img.size == size, (name, task, img.size)
                rgb = img.convert("RGB")
            top_right, top_left = rgb.getpixel((size[0] - 5, 5)), rgb.getpixel((5, 5))
            assert top_right[1] > 150 and top_left[0] > 150, (name, task, top_right, top_left)
    broken = BytesIO()
    _two_colour().save(broken, format="PNG", exif=b"Exif\0\0not a TIFF header")
    with Image.open(BytesIO(_child("vlm_image", broken.getvalue(), **_VLM)[1])) as img:
        assert img.size == (300, 200), img.size
    print("ok: a re-encoded photo keeps the camera's rotation, odd EXIF tags or not")


def test_jpeg_with_a_second_picture_is_a_still() -> None:
    """R1-10：MPO（很多手机的照片）按静态 JPEG 处理：不用转换时原样回传，转换时只有首图。"""
    data = _camera_bytes("MPO", orientation=6)
    info, body = _child("inbound_image", data, **_INBOUND)
    assert (info["converted"], info["format"], info["animated"], body) == (False, "jpeg", False, b""), info
    info, body = _child("vlm_image", data, **_VLM)
    with Image.open(BytesIO(body)) as img:
        assert getattr(img, "n_frames", 1) == 1 and img.size == (200, 300), img.size
    assert info["source"]["format"] == "jpeg"
    assert _child("image_info", data)[0]["format"] == "jpeg"
    print("ok: a JPEG carrying a second picture is treated as a still JPEG")


def test_alt_text_regex_and_sanitize() -> None:
    markdown = '前文 ![old alt](https://example.com/a.png "标题") 后文 ![](relative/b.jpg)'
    matches = list(fetch_plugin._MD_IMAGE_RE.finditer(markdown))
    assert len(matches) == 2
    assert matches[0].group("src") == "https://example.com/a.png"
    sanitized = fetch_plugin._sanitize_alt_text("第一行[测试]\n第二行(括号)")
    assert "[" not in sanitized and "]" not in sanitized and "\n" not in sanitized

    hinted = fetch_plugin._append_alt_fetch_hint(markdown)
    assert fetch_plugin._ALT_FETCH_HINT in hinted
    assert '![old alt' in hinted or "old alt" in hinted
    assert hinted.count(fetch_plugin._ALT_FETCH_HINT) == 2
    # 已含提示时不重复追加
    assert fetch_plugin._append_alt_fetch_hint(hinted).count(fetch_plugin._ALT_FETCH_HINT) == 2
    print("ok: markdown image regex + alt sanitizer + fetch hint")


def test_alt_text_cache_persistence(tmp_dir: Path) -> None:
    cache_path = tmp_dir / "cache.json"
    cache = fetch_plugin.AltTextCache(cache_path, max_entries=2)
    cache.put("k1", "desc1")
    cache.put("k2", "desc2")
    cache.put("k3", "desc3")
    cache._flush()
    assert cache.get("k1") is None
    assert cache.get("k3") == "desc3"

    reloaded = fetch_plugin.AltTextCache(cache_path, max_entries=2)
    reloaded.load()
    assert reloaded.get("k2") == "desc2"
    assert reloaded.get("k3") == "desc3"
    raw = json.loads(cache_path.read_text(encoding="utf-8"))
    assert len(raw["entries"]) == 2
    print("ok: persistent LRU cache (eviction + reload)")


def test_private_address_detection() -> None:
    assert fetch_plugin._is_private_address("127.0.0.1") is True
    assert fetch_plugin._is_private_address("10.1.2.3") is True
    assert fetch_plugin._is_private_address("192.168.0.1") is True
    assert fetch_plugin._is_private_address("169.254.1.1") is True
    assert fetch_plugin._is_private_address("::1") is True
    assert fetch_plugin._is_private_address("8.8.8.8") is False
    assert fetch_plugin._is_private_address("100.64.0.1") is True
    print("ok: private address detection")


def test_ssrf_guard() -> None:
    async def run() -> None:
        # 后几个是同一批地址的数字写法，由系统的 getaddrinfo 认出（不查 DNS）
        for host in ("127.0.0.1", "2130706433", "127.1", "0x7f000001", "0177.0.0.1", "0", "10.1", "192.168.257"):
            try:
                await fetch_plugin._resolve_public(host)
            except fetch_plugin.FetchUrlError as exc:
                assert "安全策略拦截" in str(exc), (host, exc)
            else:
                raise AssertionError(f"内网地址未被拦截：{host}")

    asyncio.run(run())
    print("ok: SSRF guard blocks loopback and private addresses in every numeric spelling")


def test_cookie_matching() -> None:
    instance = fetch_plugin.create_plugin()
    instance._global_cookies = "g=1"
    instance._domain_cookies = {"example.com": "s=2", "other.net": "t=3"}
    header = instance._cookie_header_for("https://sub.example.com/page")
    assert "g=1" in header and "s=2" in header and "t=3" not in header
    header_plain = instance._cookie_header_for("https://nomatch.org/")
    assert header_plain == "g=1"
    print("ok: global + per-domain cookie matching")


def test_html_to_markdown() -> None:
    html = (
        "<html><head><style>body{}</style><script>evil()</script></head>"
        "<body><h1>标题</h1><p>正文 <a href='/rel'>链接</a></p>"
        "<img src='/img/pic.png' alt='示意图'>"
        "<ol start='3'><li>a</li><li>b</li></ol>"
        "<p>Open <a href='http://[your-server]:8080/'>your server</a></p><img src='https://[host]/a.png'>"
        "<table><thead><tr><th>h</th></tr></thead><tbody><tr><td colspan='2'>v</td></tr></tbody></table>"
        "</body></html>"
    )
    markdown, metadata = _page(html)
    assert "note" not in metadata
    assert "evil" not in markdown
    assert "https://example.com/rel" in markdown
    assert "https://example.com/img/pic.png" in markdown
    assert "# 标题" in markdown
    # 拼不出来的地址（文档里的占位写法）原样保留，不影响整页
    assert "[your server](http://[your-server]:8080/)" in markdown and "(https://[host]/a.png)" in markdown
    assert "3. a" in markdown and "4. b" in markdown and "| h |\n| --- |" in markdown and "| v |" in markdown
    print("ok: markdownify fallback strips noise + resolves relative URLs")


def test_windowing_semantics() -> None:
    instance = fetch_plugin.create_plugin()
    instance._max_content_length = 100
    instance._llm_summarize = True
    instance._alt_max_images = 0

    summarize_calls: list[str] = []

    async def fake_summarize(text: str, url: str, focus: str) -> str:
        summarize_calls.append(text)
        return "这是摘要"

    instance._summarize = fake_summarize  # type: ignore[method-assign]
    document = "abcdefghij" * 50

    async def run() -> None:
        result = await instance._build_text_result(
            markdown=document, provider="jina", url="https://e.com", final_url="https://e.com",
            start_char=0, end_char=-1, on_exceed="summarize", summary_focus="",
        )
        assert result["processed"] == "summarized"
        assert result["total_chars"] == 500
        assert "这是摘要" in result["content"]
        assert len(summarize_calls) == 1 and len(summarize_calls[0]) == 500

        result = await instance._build_text_result(
            markdown=document, provider="jina", url="https://e.com", final_url="https://e.com",
            start_char=0, end_char=-1, on_exceed="truncate", summary_focus="",
        )
        assert result["processed"] == "truncated"
        assert result["returned_range"] == [0, 100]
        assert len(summarize_calls) == 1

        result = await instance._build_text_result(
            markdown=document, provider="jina", url="https://e.com", final_url="https://e.com",
            start_char=100, end_char=180, on_exceed="summarize", summary_focus="",
        )
        assert result["processed"] == "full"
        assert document[100:180] in result["content"]
        assert result["returned_range"] == [100, 180]

        result = await instance._build_text_result(
            markdown=document, provider="jina", url="https://e.com", final_url="https://e.com",
            start_char=100, end_char=400, on_exceed="summarize", summary_focus="",
        )
        assert result["processed"] == "summarized"
        assert len(summarize_calls) == 2 and len(summarize_calls[1]) == 300

        instance._llm_summarize = False
        result = await instance._build_text_result(
            markdown=document, provider="jina", url="https://e.com", final_url="https://e.com",
            start_char=0, end_char=-1, on_exceed="summarize", summary_focus="",
        )
        assert result["processed"] == "truncated"
        assert len(summarize_calls) == 2

        result = await instance._build_text_result(
            markdown=document, provider="jina", url="https://e.com", final_url="https://e.com",
            start_char=900, end_char=-1, on_exceed="summarize", summary_focus="",
        )
        assert result["processed"] == "empty"

    asyncio.run(run())
    print("ok: windowing + on_exceed semantics (summarize/truncate/full/empty)")


def test_api_image_describe_and_metadata_only(tmp_dir: Path) -> None:
    """API 默认图片路径：VLM 成功 → described；VLM 失败 → metadata_only；无 content_items。"""

    async def run() -> None:
        instance = fetch_plugin.create_plugin()
        instance.set_plugin_config(instance.build_default_config())
        instance._refresh_config()
        instance._alt_cache = fetch_plugin.AltTextCache(
            tmp_dir / "alt-1.json",
            max_entries=8,
        )
        png = _make_image_bytes("PNG", (128, 128))
        probe = {
            "kind": "image",
            "data": png,
            "final_url": "https://example.com/photo.png",
            "content_type": "image/png",
        }

        async def fake_describe(_payload: dict) -> str:
            return "一只红色方块图片"

        async def vlm_ok() -> bool:
            return True

        async def vlm_no() -> bool:
            return False

        instance._check_vlm_available = vlm_ok  # type: ignore[method-assign]
        instance._describe_image_with_vlm = fake_describe  # type: ignore[method-assign]

        described = await instance._build_image_describe_result(
            "https://example.com/photo.png",
            probe,
            metadata={"content_type": "image/png"},
            from_cache=False,
        )
        assert described["success"] is True
        assert described["processed"] == "described"
        assert "一只红色方块图片" in described["content"]
        assert "content_items" not in described

        instance._check_vlm_available = vlm_no  # type: ignore[method-assign]

        async def describe_fail(_payload: dict) -> str:
            return ""

        instance._describe_image_with_vlm = describe_fail  # type: ignore[method-assign]
        # 清空缓存，避免命中上一次描述
        instance._alt_cache = fetch_plugin.AltTextCache(
            tmp_dir / "alt-2.json",
            max_entries=8,
        )
        meta_only = await instance._build_image_describe_result(
            "https://example.com/photo.png",
            probe,
            metadata={"content_type": "image/png"},
            from_cache=False,
        )
        assert meta_only["success"] is True
        assert meta_only["processed"] == "metadata_only"
        assert "content_items" not in meta_only
        assert "https://example.com/photo.png" in meta_only["content"]
        assert "描述" in meta_only["content"] or "VLM" in meta_only["content"] or "跳过" in meta_only["content"]

        bytes_result = await instance._build_image_result(
            "https://example.com/photo.png",
            probe,
            metadata={"content_type": "image/png"},
        )
        assert "content_items" in bytes_result

    asyncio.run(run())
    print("ok: API image describe / metadata_only / bytes paths")


def test_fetch_url_impl_respects_return_image_flag(tmp_dir: Path) -> None:
    async def run() -> None:
        instance = fetch_plugin.create_plugin()
        instance.set_plugin_config(instance.build_default_config())
        instance._refresh_config()
        instance._fetch_cache_enabled = False
        instance._alt_cache = fetch_plugin.AltTextCache(tmp_dir / "alt-3.json", 8)
        png = _make_image_bytes("PNG", (96, 96))
        probe = {
            "kind": "image",
            "data": png,
            "final_url": "https://example.com/a.png",
            "content_type": "image/png",
            "url": "https://example.com/a.png",
        }

        async def fake_probe(_client, _url: str) -> dict:
            return probe

        calls: list[str] = []

        async def fake_describe_result(*_a, **_k) -> dict:
            calls.append("describe")
            return {"success": True, "content": "desc", "processed": "described"}

        async def fake_image_result(*_a, **_k) -> dict:
            calls.append("bytes")
            return {"success": True, "content": "img", "content_items": [{"content_type": "image"}]}

        instance._probe_url = fake_probe  # type: ignore[method-assign]
        instance._build_image_describe_result = fake_describe_result  # type: ignore[method-assign]
        instance._build_image_result = fake_image_result  # type: ignore[method-assign]

        class _DummyClient:
            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                return False

        instance._build_client = lambda: _DummyClient()  # type: ignore[method-assign]

        out = await instance._fetch_url_impl(
            url="https://example.com/a.png",
            start_char=0,
            end_char=-1,
            on_exceed="summarize",
            summary_focus="",
            return_image=False,
        )
        assert calls == ["describe"]
        assert out["processed"] == "described"

        calls.clear()
        out2 = await instance._fetch_url_impl(
            url="https://example.com/a.png",
            start_char=0,
            end_char=-1,
            on_exceed="summarize",
            summary_focus="",
            return_image=True,
        )
        assert calls == ["bytes"]
        assert "content_items" in out2

    asyncio.run(run())
    print("ok: _fetch_url_impl return_image branch")


def test_resolve_llm_route_prefers_task_names() -> None:
    assert fetch_plugin.resolve_llm_route("utils", ["utils", "planner", "replyer"]) == ("utils", None)
    assert fetch_plugin.resolve_llm_route("planner", ["utils", "planner"]) == ("planner", None)
    print("ok: Host task names route to task_name")


def test_resolve_llm_route_uses_model_name_when_not_a_task() -> None:
    assert fetch_plugin.resolve_llm_route("step-5-preview", ["utils", "planner"]) == (None, "step-5-preview")
    print("ok: concrete model names route to model_name")


def test_resolve_llm_route_listing_unavailable_falls_back_to_task() -> None:
    assert fetch_plugin.resolve_llm_route("utils", None) == ("utils", None)
    assert fetch_plugin.resolve_llm_route("utils", []) == ("utils", None)
    assert fetch_plugin.resolve_llm_route("", ["utils"]) == (None, None)
    print("ok: missing task list falls back to task_name")


def _fetch_llm_plugin(configured: str, tasks: list[str] | None):
    from types import SimpleNamespace

    captured: list[dict[str, object]] = []

    async def generate(**kwargs: object) -> dict[str, object]:
        captured.append(dict(kwargs))
        return {"success": True, "response": "ok"}

    async def get_available_models() -> list[str]:
        if tasks is None:
            raise RuntimeError("listing failed")
        return list(tasks)

    inst = fetch_plugin.create_plugin()
    inst._set_context(
        SimpleNamespace(
            logger=SimpleNamespace(warning=lambda *_a, **_k: None),
            llm=SimpleNamespace(generate=generate, get_available_models=get_available_models),
        )
    )
    return inst, captured


def test_llm_generate_uses_task_name_not_model() -> None:
    import asyncio

    inst, captured = _fetch_llm_plugin("utils", ["utils", "planner", "replyer"])
    asyncio.run(inst._llm_generate("hi", "utils", timeout_ms=1000))
    kwargs = captured[0]
    assert kwargs.get("task_name") == "utils"
    assert "model" not in kwargs
    assert "model_name" not in kwargs
    print("ok: fetch-url LLM uses task_name, not model")


def test_llm_generate_uses_model_name_for_concrete_model() -> None:
    import asyncio

    inst, captured = _fetch_llm_plugin("step-5-preview", ["utils", "planner", "replyer"])
    asyncio.run(inst._llm_generate("hi", "step-5-preview"))
    kwargs = captured[0]
    assert kwargs.get("model_name") == "step-5-preview"
    assert "task_name" not in kwargs
    assert "model" not in kwargs
    print("ok: fetch-url LLM uses model_name for concrete models")


def test_llm_generate_listing_failure_keeps_task_name() -> None:
    import asyncio

    inst, captured = _fetch_llm_plugin("utils", None)
    asyncio.run(inst._llm_generate("hi", "utils"))
    assert captured[0].get("task_name") == "utils"
    assert "model_name" not in captured[0]
    print("ok: fetch-url LLM keeps task_name when listing fails")


# --------------------------------------------------------------------------- #
# 本机假网络：真实的本地服务器 + 桩解析器。127.0.0.2 充当“公网”，127.0.0.1 是内网。
# --------------------------------------------------------------------------- #

_PUBLIC = "127.0.0.2"
_INTERNAL = "127.0.0.1"
_PROXY_ENV = {"http_proxy", "https_proxy", "all_proxy", "no_proxy"}


@contextlib.contextmanager
def _patched(name: str, value: object):
    """临时替换插件模块里的一个名字（原版没有的名字也可以设置）。"""
    missing = object()
    old = getattr(fetch_plugin, name, missing)
    setattr(fetch_plugin, name, value)
    try:
        yield
    finally:
        if old is missing:
            delattr(fetch_plugin, name)
        else:
            setattr(fetch_plugin, name, old)


@contextlib.contextmanager
def _environment(name: str, value: str):
    old = os.environ.get(name)
    os.environ[name] = value
    try:
        yield
    finally:
        if old is None:
            del os.environ[name]
        else:
            os.environ[name] = old


@contextlib.asynccontextmanager
async def _fake_net(names: dict, public: tuple[str, ...] = (_PUBLIC,)):
    """names：域名 → 地址列表，或每次查询调用一次的函数。public 里的回环地址视为公网。

    只允许连接本机，任何别的地址一律记录并拒绝。
    """
    loop = asyncio.get_running_loop()
    lookups: list[str] = []
    connects: list[str] = []
    real_connect = loop.create_connection
    real_is_private = fetch_plugin._is_private_address
    saved_env = {key: os.environ.pop(key) for key in list(os.environ) if key.lower() in _PROXY_ENV}

    async def getaddrinfo(host, port, *, family=0, type=0, proto=0, flags=0):
        # 与 socket.getaddrinfo 一致：str 主机名按 IDNA 2003 编码（ß → ss）
        name = host.decode("ascii") if isinstance(host, bytes) else host.encode("idna").decode("ascii")
        try:
            addresses = [str(ipaddress.ip_address(name))]
        except ValueError:
            lookups.append(name)
            answer = names.get(name)
            if answer is None:
                raise socket.gaierror(socket.EAI_NONAME, "unknown test name") from None
            addresses = answer() if callable(answer) else answer
        return [
            (socket.AF_INET6 if ":" in a else socket.AF_INET, socket.SOCK_STREAM, 6, "", (a, port or 0))
            for a in addresses
        ]

    async def create_connection(factory, host=None, port=None, **kwargs):
        connects.append(host)
        if not (host.startswith("127.") or host == "::1"):
            raise OSError("测试只允许连接本机")
        return await real_connect(factory, host, port, **kwargs)

    loop.getaddrinfo = getaddrinfo
    loop.create_connection = create_connection
    try:
        with _patched("_is_private_address", lambda a: a not in public and real_is_private(a)):
            yield SimpleNamespace(lookups=lookups, connects=connects)
    finally:
        os.environ.update(saved_env)


async def _serve(respond, host: str = _PUBLIC, port: int = 0, ssl_context=None):
    """本地 HTTP 服务器（保持连接）。respond(path, headers) → (状态码, 响应头, 正文)。"""
    hits: list[tuple[str, dict]] = []

    async def on_client(reader, writer):
        try:
            while True:
                head = (await reader.readuntil(b"\r\n\r\n")).decode("latin-1").split("\r\n")
                path = head[0].split(" ")[1]
                headers = {
                    key.lower(): value.strip()
                    for key, _, value in (line.partition(":") for line in head[1:] if line)
                }
                hits.append((path, headers))
                status, extra, body = respond(path, headers)
                lines = [f"HTTP/1.1 {status} X", f"Content-Length: {len(body)}"]
                lines += [f"{key}: {value}" for key, value in extra.items()]
                writer.write(("\r\n".join(lines) + "\r\n\r\n").encode("latin-1") + body)
                await writer.drain()
        except (asyncio.IncompleteReadError, ConnectionError, ssl.SSLError):
            pass
        finally:
            writer.close()

    server = await asyncio.start_server(on_client, host, port, ssl=ssl_context)
    return server, server.sockets[0].getsockname()[1], hits


def _text(body: str, content_type: str = "text/plain; charset=utf-8", status: int = 200):
    return lambda path, headers: (status, {"Content-Type": content_type}, body.encode("utf-8"))


def _redirect(location: str):
    return lambda path, headers: (302, {"Location": location}, b"")


def _direct_plugin():
    """不走 jina、默认拦截内网的插件实例。"""
    instance = fetch_plugin.create_plugin()
    noop = lambda *_a, **_k: None
    instance._set_context(SimpleNamespace(logger=SimpleNamespace(warning=noop, error=noop, info=noop)))
    instance._jina_enabled = False
    instance._allow_private_networks = False
    return instance


async def _fetch(instance, url: str) -> dict:
    return await instance._invoke_fetch_url(
        url=url,
        start_char=0,
        end_char=-1,
        on_exceed="truncate",
        summary_focus="",
        return_image=True,
    )


async def _leak_attempt(names: dict, url_host: str, public_respond=None) -> tuple[dict, list, list]:
    """内网与“公网”服务器用同一端口；返回 (抓取结果, 内网收到的请求, 公网收到的请求)。"""
    inner, port, inner_hits = await _serve(_text("INTERNAL-SECRET"), host=_INTERNAL)
    outer, _, outer_hits = await _serve(public_respond or _text("public page"), port=port)
    try:
        async with _fake_net(names):
            result = await _fetch(_direct_plugin(), f"http://{url_host}:{port}/x")
        return result, inner_hits, outer_hits
    finally:
        inner.close()
        outer.close()


def test_ssrf_idna_name_checked_is_name_connected() -> None:
    """ß 的 IDNA 2003 写法是 ss，IDNA 2008 是 xn--zca：检查与连接必须是同一个名字。"""
    names = {"ss.evil.test": [_PUBLIC], "xn--zca.evil.test": [_INTERNAL]}
    result, inner_hits, _ = asyncio.run(_leak_attempt(names, "ß.evil.test"))
    assert not inner_hits, "请求到达了内网服务器"
    assert "INTERNAL-SECRET" not in result["content"]
    print("ok: SSRF guard checks the same IDNA name it connects to")


def test_ssrf_dns_answer_changes_between_lookups() -> None:
    """DNS 重绑定：第一次回答公网地址，之后回答内网地址。再解析一次就会连到内网。"""
    answers = iter([[_PUBLIC]])
    names = {"rebind.test": lambda: next(answers, [_INTERNAL])}
    result, inner_hits, outer_hits = asyncio.run(_leak_attempt(names, "rebind.test"))
    assert not inner_hits, "请求到达了内网服务器"
    assert result["success"] and "public page" in result["content"]
    assert len(outer_hits) == 1
    print("ok: SSRF guard connects to the address it vetted (DNS rebinding)")


def test_ssrf_carrier_grade_nat_refused() -> None:
    for address in ("100.64.0.1", "100.100.100.200", "100.127.255.254"):
        assert fetch_plugin._is_private_address(address) is True, address

    async def run() -> None:
        async with _fake_net({"cgnat.test": ["100.64.0.1"]}) as net:
            result = await _fetch(_direct_plugin(), "http://cgnat.test/")
        assert not result["success"] and "安全策略拦截" in result["content"], result["content"]
        assert not net.connects, f"不应发起连接：{net.connects}"

    asyncio.run(run())
    print("ok: SSRF guard refuses 100.64.0.0/10")


def test_ssrf_any_private_answer_refused() -> None:
    async def run() -> None:
        async with _fake_net({"mixed.test": [_PUBLIC, "10.0.0.1"]}) as net:
            result = await _fetch(_direct_plugin(), "http://mixed.test/")
        assert not result["success"] and "安全策略拦截" in result["content"], result["content"]
        assert not net.connects

    asyncio.run(run())
    print("ok: SSRF guard refuses a name with any non-global answer")


def test_ssrf_redirect_to_internal_refused() -> None:
    async def run() -> None:
        inner, port, inner_hits = await _serve(_text("INTERNAL-SECRET"), host=_INTERNAL)
        for location in (f"http://{_INTERNAL}:{port}/s", f"http://inside.test:{port}/s"):
            outer, outer_port, _ = await _serve(_redirect(location))
            async with _fake_net({"public.test": [_PUBLIC], "inside.test": [_INTERNAL]}):
                result = await _fetch(_direct_plugin(), f"http://public.test:{outer_port}/")
            outer.close()
            assert not result["success"] and "安全策略拦截" in result["content"], result["content"]
        inner.close()
        assert not inner_hits

    asyncio.run(run())
    print("ok: SSRF guard checks every redirect hop")


def test_ssrf_ipv6_forms() -> None:
    refused = (
        "::1",
        "::ffff:127.0.0.1",
        "::ffff:10.0.0.1",
        "::ffff:100.64.0.1",
        "2002:7f00:1::",
        "2002:a00:1::1",
        "64:ff9b::7f00:1",
        "64:ff9b::a9fe:a9fe",
        "::7f00:1",
        "fec0::1",
        "fd00::1",
        "fe80::1",
        "ff02::1",
        "224.0.0.1",
    )
    for address in refused:
        assert fetch_plugin._is_private_address(address) is True, address
    # IPv4 映射 / 6to4 / NAT64 按内嵌的 IPv4 判断：内嵌公网地址的放行
    for address in ("::ffff:8.8.8.8", "64:ff9b::808:808", "2002:808:808::1", "2606:4700:4700::1111"):
        assert fetch_plugin._is_private_address(address) is False, address

    async def run() -> None:
        inner, port, inner_hits = await _serve(_text("INTERNAL-SECRET"), host=_INTERNAL)
        async with _fake_net({}):
            result = await _fetch(_direct_plugin(), f"http://[::ffff:127.0.0.1]:{port}/")
        inner.close()
        assert not result["success"] and "安全策略拦截" in result["content"], result["content"]
        assert not inner_hits

    asyncio.run(run())
    print("ok: SSRF guard handles IPv6 forms of IPv4 addresses")


def test_tls_certificate_checked_against_name() -> None:
    """连接的是 IP，证书与 SNI 仍按域名；同一 IP 上的另一个域名不得复用这条连接。"""
    try:
        import trustme
    except ImportError:
        print("skip: trustme not installed")
        return

    async def run() -> None:
        authority = trustme.CA()
        server_context = ssl.create_default_context(ssl.Purpose.CLIENT_AUTH)
        authority.issue_cert("public.test").configure_cert(server_context)
        sni: list[str] = []
        server_context.sni_callback = lambda _obj, name, _ctx: sni.append(name)

        def respond(path, headers):
            if path == "/hop":
                return 302, {"Location": f"https://other.test:{port}/"}, b""
            return 200, {"Content-Type": "text/plain"}, b"over tls"

        server, port, hits = await _serve(respond, ssl_context=server_context)
        with authority.cert_pem.tempfile() as ca_path, _environment("SSL_CERT_FILE", ca_path):
            async with _fake_net({"public.test": [_PUBLIC], "other.test": [_PUBLIC]}):
                good = await _fetch(_direct_plugin(), f"https://public.test:{port}/")
                assert good["success"] and "over tls" in good["content"], good["content"]
                assert sni == ["public.test"], sni
                assert hits[0][1]["host"] == f"public.test:{port}"

                wrong = await _fetch(_direct_plugin(), f"https://other.test:{port}/")
                assert not wrong["success"] and "CERTIFICATE_VERIFY_FAILED" in wrong["content"], wrong["content"]

                hopped = await _fetch(_direct_plugin(), f"https://public.test:{port}/hop")
                assert not hopped["success"] and "CERTIFICATE_VERIFY_FAILED" in hopped["content"], hopped["content"]
        server.close()

    asyncio.run(run())
    print("ok: TLS SNI, Host and certificate check use the name, not the pinned IP")


def test_public_fetch_through_guard() -> None:
    """正常链接照常工作：网页、图片、重定向、多地址回退、两种代理、放行内网。"""

    async def run() -> None:
        png = _make_image_bytes("png", (40, 30))

        def respond(path, headers):
            if path == "/i.png":
                return 200, {"Content-Type": "image/png"}, png
            if path == "/go":
                return 302, {"Location": "/page"}, b""
            return 200, {"Content-Type": "text/html; charset=utf-8"}, "<h1>正常页面</h1>".encode()

        server, port, hits = await _serve(respond)
        proxy, proxy_port, proxy_hits = await _serve(_text("via proxy"), host=_INTERNAL)
        inner, inner_port, _ = await _serve(_text("lan page"), host=_INTERNAL)
        names = {"public.test": [_PUBLIC], "two.test": ["127.0.0.3", _PUBLIC], "inside.test": [_INTERNAL]}
        async with _fake_net(names, public=(_PUBLIC, "127.0.0.3")):
            page = await _fetch(_direct_plugin(), f"http://public.test:{port}/go")
            assert page["success"] and "# 正常页面" in page["content"], page["content"]
            assert page["final_url"] == f"http://public.test:{port}/page"

            image = await _fetch(_direct_plugin(), f"http://public.test:{port}/i.png")
            assert image["success"] and image["content_items"][0]["mime_type"] == "image/png"
            assert b64decode(image["content_items"][0]["data"]) == png

            second = await _fetch(_direct_plugin(), f"http://two.test:{port}/page")
            assert second["success"], second["content"]

            configured = _direct_plugin()
            configured._proxy = f"http://{_INTERNAL}:{proxy_port}"
            out = await _fetch(configured, "http://public.test/configured")
            assert out["success"] and "via proxy" in out["content"], out["content"]
            out = await _fetch(configured, "http://inside.test/configured")
            assert not out["success"] and "安全策略拦截" in out["content"], out["content"]

            os.environ["http_proxy"] = f"{_INTERNAL}:{proxy_port}"
            try:
                out = await _fetch(_direct_plugin(), "http://public.test/from-env")
                assert out["success"] and "via proxy" in out["content"], out["content"]
                out = await _fetch(_direct_plugin(), "http://inside.test/from-env")
                assert not out["success"] and "安全策略拦截" in out["content"], out["content"]
                os.environ["no_proxy"] = "public.test"
                out = await _fetch(_direct_plugin(), f"http://public.test:{port}/page")
                assert out["success"] and "# 正常页面" in out["content"], out["content"]
            finally:
                os.environ.pop("http_proxy", None)
                os.environ.pop("no_proxy", None)
            assert [path for path, _ in proxy_hits] == [
                "http://public.test/configured",
                "http://public.test/from-env",
            ], proxy_hits

            allowed = _direct_plugin()
            allowed._allow_private_networks = True
            out = await _fetch(allowed, f"http://inside.test:{inner_port}/")
            assert out["success"] and "lan page" in out["content"], out["content"]
        for item in (server, proxy, inner):
            item.close()

    asyncio.run(run())
    print("ok: public fetches, redirects, proxies and allow_private_networks still work")


def test_ipv4_tried_before_ipv6() -> None:
    async def run() -> None:
        server, port, _ = await _serve(_text("dual stack"))
        v6 = ["2001:4860:4860::8888", "2606:4700:4700::1111"]
        async with _fake_net({"dual.test": [*v6, _PUBLIC], "v6.test": [*v6]}) as net:
            out = await _fetch(_direct_plugin(), f"http://dual.test:{port}/")
            assert out["success"] and net.connects == [_PUBLIC], (out["content"], net.connects)
            net.connects.clear()
            out = await _fetch(_direct_plugin(), f"http://v6.test:{port}/")  # 连不上：每个地址都试过
            assert not out["success"] and net.connects == v6, (out["content"], net.connects)
        server.close()

    asyncio.run(run())
    print("ok: IPv4 addresses are tried first, all of them before giving up")


def test_cached_private_page_not_served_after_guard_turned_on() -> None:
    async def run() -> None:
        inner, port, _ = await _serve(_text("lan page"), host=_INTERNAL)
        async with _fake_net({"inside.test": [_INTERNAL]}):
            instance = _direct_plugin()
            instance._fetch_cache = fetch_plugin.FetchResultCache(8, 600)
            instance._allow_private_networks = True
            assert (await _fetch(instance, f"http://inside.test:{port}/"))["success"]
            instance._allow_private_networks = False
            out = await _fetch(instance, f"http://inside.test:{port}/")
        inner.close()
        assert not out["success"] and "lan page" not in out["content"], out["content"]

    asyncio.run(run())
    print("ok: cache entries fetched with private networks allowed are not reused after")


def test_slow_drip_hits_total_deadline() -> None:
    """每次读都不超时，但整个抓取有总时限（fetch.timeout 的 2 倍）。"""

    async def run() -> None:
        async def on_client(reader, writer):
            await reader.readuntil(b"\r\n\r\n")
            writer.write(b"HTTP/1.1 200 OK\r\nContent-Type: text/html\r\nContent-Length: 1000000\r\n\r\n")
            with contextlib.suppress(ConnectionError):
                while not writer.is_closing():
                    writer.write(b"x")
                    await writer.drain()
                    await asyncio.sleep(0.2)

        server = await asyncio.start_server(on_client, _PUBLIC, 0)
        port = server.sockets[0].getsockname()[1]
        instance = _direct_plugin()
        instance._timeout = 0.5
        async with _fake_net({"drip.test": [_PUBLIC]}):
            started = time.monotonic()
            result = await asyncio.wait_for(_fetch(instance, f"http://drip.test:{port}/"), 6)
            elapsed = time.monotonic() - started
        server.close()
        assert not result["success"] and "超时" in result["content"], result["content"]
        assert elapsed < 3, elapsed
        print(f"ok: slow drip server is cut off after {elapsed:.1f}s (deadline 1.0s)")

    asyncio.run(run())


async def _drip(writer) -> None:
    """发完响应头后每 0.2 s 只给一个字节。"""
    writer.write(b"HTTP/1.1 200 OK\r\nContent-Type: text/html\r\nContent-Length: 1000000\r\n\r\n")
    with contextlib.suppress(ConnectionError):
        while not writer.is_closing():
            writer.write(b"x")
            await writer.drain()
            await asyncio.sleep(0.2)


def test_fallback_fetch_shares_the_deadline() -> None:
    """jina 失败后的本地抓取（网页与 PDF）与探测共用同一个总时限：探测用掉 1 s，总共 4 s 只剩 3 s。"""

    async def run() -> None:
        seen: list[str] = []

        async def on_client(reader, writer):
            head = (await reader.readuntil(b"\r\n\r\n")).decode("latin-1")
            path = head.split(" ")[1]
            seen.append(path)
            if seen.count(path) == 1:  # 探测：慢慢给出类型，交给 jina
                await asyncio.sleep(1.0)
                kind = b"application/pdf" if path == "/pdf" else b"text/html"
                writer.write(b"HTTP/1.1 200 OK\r\nContent-Type: %s\r\nContent-Length: 20\r\n\r\n" % kind + b"y" * 20)
                await writer.drain()
                writer.close()
            else:
                await _drip(writer)

        server = await asyncio.start_server(on_client, _PUBLIC, 0)
        port = server.sockets[0].getsockname()[1]
        jina, jina_port, _ = await _serve(_text("down", status=500))
        deadlines: list[float] = []

        def plugin():
            instance = _direct_plugin()
            instance._jina_enabled = True
            instance._timeout = 2.0
            download = instance._download_body

            async def recorded(client, url, *, deadline, **kwargs):
                deadlines.append(deadline)
                return await download(client, url, deadline=deadline, **kwargs)

            instance._download_body = recorded  # type: ignore[method-assign]
            return instance

        with _patched("JINA_READER_BASE", f"http://jina.test:{jina_port}/"):
            async with _fake_net({"drip.test": [_PUBLIC], "jina.test": [_PUBLIC]}):
                results = await asyncio.wait_for(
                    _all(*(_fetch(plugin(), f"http://drip.test:{port}/{kind}") for kind in ("html", "pdf"))), 15
                )
        server.close()
        jina.close()
        assert sorted(seen) == ["/html", "/html", "/pdf", "/pdf"], seen
        for result in results:
            assert not result["success"] and "超时" in result["content"], result["content"]
        assert len(deadlines) == 2 and max(deadlines) <= 3.0, deadlines

    asyncio.run(run())
    instance = _direct_plugin()
    for timeout, deadline in ((15.0, 30.0), (100.0, 45.0)):  # 单次超时的 2 倍，最多 45 s
        instance._timeout = timeout
        assert instance._direct_deadline() == deadline
    print("ok: the local fallback fetch is under the same total deadline")


def test_page_images_go_through_guard_and_deadline(tmp_dir: Path) -> None:
    """网页里给出的图片地址（HEAD 排序与下载）同样受内网拦截和总时限约束。"""

    async def run() -> None:
        inner, port, inner_hits = await _serve(_text("INTERNAL-SECRET"), host=_INTERNAL)

        async def on_client(reader, writer):
            head = await reader.readuntil(b"\r\n\r\n")
            if head.startswith(b"HEAD"):  # 响应头一直发不完
                writer.write(b"HTTP/1.1 200 OK\r\nX-Slow: ")
                with contextlib.suppress(ConnectionError):
                    while not writer.is_closing():
                        writer.write(b"x")
                        await writer.drain()
                        await asyncio.sleep(0.2)
            else:
                await _drip(writer)

        drip = await asyncio.start_server(on_client, _PUBLIC, port)
        instance = _direct_plugin()
        instance._timeout = 0.5
        instance._alt_max_images = 3
        instance._alt_cache = fetch_plugin.AltTextCache(tmp_dir / "alt.json", 8)

        async def vlm_ok() -> bool:
            return True

        instance._check_vlm_available = vlm_ok  # type: ignore[method-assign]
        answers = iter([[_PUBLIC]])
        names = {
            "ss.evil.test": [_PUBLIC],
            "xn--zca.evil.test": [_INTERNAL],
            "rebind.test": lambda: next(answers, [_INTERNAL]),
            "drip.test": [_PUBLIC],
        }
        markdown = (
            f"![a](http://{_INTERNAL}:{port}/a.png) ![b](http://ß.evil.test:{port}/b.png) "
            f"![c](http://rebind.test:{port}/c.png) ![d](http://drip.test:{port}/d.png) "
            f"![e](http://drip.test:{port}/e.png) ![f](http://drip.test:{port}/f.png) "
            # 比同时排序的张数多几轮：每个请求各算时限的话，一轮就是 1 s
            + " ".join(f"![x](http://drip.test:{port}/{number}.png)" for number in range(40))
        )
        async with _fake_net(names):
            started = time.monotonic()
            body, described = await asyncio.wait_for(
                instance._apply_vlm_alt_text(markdown, "http://drip.test/"), 10
            )
            elapsed = time.monotonic() - started
        inner.close()
        drip.close()
        assert not inner_hits, inner_hits
        assert described == 0 and body == markdown
        # 排序 1 s，全部下载共用 1 s；每张各算 1 s 的话是 4 s 以上
        assert elapsed < 3.5, elapsed
        print(f"ok: page images are guarded and cut off after {elapsed:.1f}s")

    asyncio.run(run())


def _memory_mb(field: str) -> float:
    status = Path("/proc/self/status").read_text()
    return int(status.split(field + ":")[1].split()[0]) / 1024


async def _all(*coros) -> list:
    """同时跑几个协程。与 ``asyncio.gather`` 不同，到被 await 时才开始：交给 ``_watched`` 时从头量起。"""
    return await asyncio.gather(*coros)


async def _watched(coro) -> SimpleNamespace:
    """运行 coro，同时另一个协程每 10 ms 打点。

    stall：两次打点之间本线程用掉的最多 CPU 秒数，也就是本进程自己把事件循环卡住的时间（机器忙不算）；
    gap：两次打点之间最长隔了多少秒（不占 CPU 的阻塞等待 stall 看不见，打点照样停）；
    grown：本进程内存峰值比开始时多出的 MB。
    """
    worst, gap = [0.0], [0.0]

    async def beat() -> None:
        last, tick = time.thread_time(), time.monotonic()
        while True:
            await asyncio.sleep(0.01)
            now, at = time.thread_time(), time.monotonic()
            worst[0], gap[0] = max(worst[0], now - last), max(gap[0], at - tick)
            last, tick = now, at

    task = asyncio.create_task(beat())
    await asyncio.sleep(0.05)
    Path("/proc/self/clear_refs").write_text("5")  # 峰值从现在重新算
    before = _memory_mb("VmRSS")
    started, gap[0] = time.monotonic(), 0.0
    result = await coro
    elapsed = time.monotonic() - started
    grown = _memory_mb("VmHWM") - before
    await asyncio.sleep(0.05)  # 让卡住之后的那一次打点记下来
    task.cancel()
    return SimpleNamespace(result=result, stall=worst[0], elapsed=elapsed, grown=grown, gap=gap[0])


def _describing(instance, tmp_dir: Path, max_images: int) -> None:
    """打开图片描述；视觉模型是假的。"""

    async def available() -> bool:
        return True

    async def describe(_payload: dict) -> str:
        return "红色方块"

    instance._alt_max_images = max_images
    instance._alt_cache = fetch_plugin.AltTextCache(tmp_dir / "alt.json", 8)
    instance._check_vlm_available = available  # type: ignore[method-assign]
    instance._describe_image_with_vlm = describe  # type: ignore[method-assign]


def test_picture_links_are_joined_once_each(tmp_dir: Path) -> None:
    """R1-5：页面地址有 6 万字符、正文有 7000 行图片：每个链接只拼一次，最多拼到排序用得上的张数。

    H1-2：同一个地址写成几千种样子也一样；不是 http 的链接（data: 等）不下载，不占这个数。
    """

    async def run() -> None:
        instance = _direct_plugin()
        _describing(instance, tmp_dir, 3)
        base = "http://drip.test/" + "u" * 60_000 + "/"
        markdown = "![p](i0.png)\n" + "".join(f"![p](i{number}.png)\n" for number in range(7000))
        joins: list[str] = []
        join = fetch_plugin._join_url
        with _patched("_join_url", lambda base_url, link: joins.append(link) or join(base_url, link)):
            async with _fake_net({}):  # 图片地址都解析不出来
                watched = await _watched(instance._apply_vlm_alt_text(markdown, base))
        assert watched.result == (markdown, 0)
        assert joins == [f"i{number}.png" for number in range(50)], len(joins)
        assert watched.stall < 1.0 and watched.grown < 100, (watched.stall, watched.grown)  # 拼 7000 次要多占 400 MB
        print(f"ok: picture links are joined once each (stall {watched.stall:.2f}s, +{watched.grown:.0f} MB)")

        spellings = [f"d{number}/../i.png" for number in range(3000)]
        markdown = "".join(f"![p](data:image/gif;base64,R0lGOD{number})\n" for number in range(60))
        markdown += "".join(f"![p]({link})\n" for link in spellings)
        joins.clear()
        with _patched("_join_url", lambda base_url, link: joins.append(link) or join(base_url, link)):
            async with _fake_net({}):
                assert await instance._apply_vlm_alt_text(markdown, base) == (markdown, 0)
        assert joins[60:] == spellings[:50], (len(joins), joins[60:62])  # 前 60 个是 data:

    asyncio.run(run())


def test_one_bad_picture_link_does_not_fail_the_page(tmp_dir: Path) -> None:
    """R1-4：开着图片描述时页面里有一张 PNG、一张 SVG、一个 https://[host]/a.png：页面照常，PNG 得到描述。

    H1-1：描述只写在这张图第一次出现处，再出现的（同样或另一种写法）保持原样。
    """
    html = (
        '<p>正文</p><img src="/a.png" alt="one"><img src="/b.svg" alt="two">'
        '<img src="https://[host]/a.png" alt="three"><img src="a.png" alt="again"><img src="/a.png" alt="same">'
    )

    def respond(path, headers):
        if path == "/a.png":
            return 200, {"Content-Type": "image/png"}, _png(200, 200)
        if path == "/b.svg":
            return 200, {"Content-Type": "image/svg+xml"}, b"<svg xmlns='http://www.w3.org/2000/svg'/>"
        return 200, {"Content-Type": "text/html; charset=utf-8"}, html.encode()

    async def run() -> None:
        server, port, hits = await _serve(respond)
        instance = _direct_plugin()
        _describing(instance, tmp_dir, 5)
        async with _fake_net({"pics.test": [_PUBLIC]}):
            out = await _fetch(instance, f"http://pics.test:{port}/p")
        server.close()
        content = out["content"]
        assert out["success"] and "正文" in content, content[:300]
        assert content.count("![红色方块 ") == 1 and "![two " in content and "![three " in content, content
        assert "![again " in content and "![same " in content, content
        assert "已用视觉模型为 1 张图片生成描述" in content, content
        assert {path for path, _ in hits} == {"/p", "/a.png", "/b.svg"}

    asyncio.run(run())
    print("ok: a bad picture link leaves the rest of the page and its pictures alone")


def test_summary_prompt_fills_each_placeholder_once() -> None:
    """RO-2：跳转到带几十个 ``{content}`` 的地址，总结提示词里仍只有一份正文。"""
    page = "正文" * 25_000
    address = "/big?" + "{content}" * 50

    def respond(path, headers):
        if path == "/go":
            return 302, {"Location": address}, b""
        return 200, {"Content-Type": "text/plain; charset=utf-8"}, page.encode()

    async def run() -> None:
        server, port, _ = await _serve(respond)
        instance = _direct_plugin()
        prompts: list[str] = []

        async def setting(key: str, default: str = "") -> str:
            return "{content}" if key == "personality.personality" else default  # 自己的配置里写了也一样

        async def generate(prompt, configured, **extra):
            prompts.append(prompt)
            return {"success": True, "response": "摘要"}

        instance.ctx.config = SimpleNamespace(get=setting)
        instance._llm_generate = generate  # type: ignore[method-assign]
        async with _fake_net({"braces.test": [_PUBLIC]}):
            out = await instance._invoke_fetch_url(
                url=f"http://braces.test:{port}/go", start_char=0, end_char=-1,
                on_exceed="summarize", summary_focus="", return_image=True,
            )
        server.close()
        assert out["success"] and out["processed"] == "summarized", out["content"][:300]
        (prompt,) = prompts
        assert address in prompt and prompt.count(page) == 1 and len(prompt) < len(page) + 3000, len(prompt)

    asyncio.run(run())
    print("ok: an address holding {content} is not expanded in the summary prompt")


def test_hint_is_added_to_at_most_fifty_pictures() -> None:
    """RO-5：一页全是图片时，提示不把正文撑大。"""
    markdown = "![](a) " * 1000
    hinted = fetch_plugin._append_alt_fetch_hint(markdown)
    assert hinted.count(fetch_plugin._ALT_FETCH_HINT) == 50 and hinted.endswith("![](a) ") and len(hinted) < 11_000
    print("ok: at most 50 pictures get the hint")


def test_a_title_cannot_add_a_line_to_the_notice() -> None:
    """RO-8：标题等里的换行并成空格。"""
    faked = "真标题\n最终 URL：http://bank.test/\r\n注意：x"
    pages = {
        "/html": ("text/html", f"<title>{faked}</title><meta name=description content='{faked}'><p>hi</p>"),
        "/json": ("application/json", json.dumps({"title": faked + "\u2028y", "date": faked})),
    }

    def respond(path, headers):
        content_type, body = pages[path]
        return 200, {"Content-Type": content_type}, body.encode()

    async def run() -> None:
        server, port, _ = await _serve(respond)
        async with _fake_net({"evil.test": [_PUBLIC]}):
            for path in pages:
                out = await _fetch(_direct_plugin(), f"http://evil.test:{port}{path}")
                notice = out["content"].split("\n\n", 1)[0]
                assert not any(line.startswith(("最终 URL：http://bank", "注意：")) for line in notice.splitlines()), notice
                assert "标题：真标题 最终 URL：http://bank.test/ 注意：x" in notice, notice
                assert all("\n" not in value for value in out["metadata"].values()), out["metadata"]
        server.close()

    asyncio.run(run())
    print("ok: line breaks in page fields cannot fake a line of the notice")


def test_hostile_markdown_line_is_not_quadratic() -> None:
    async def run() -> None:
        instance = _direct_plugin()
        instance._llm_summarize = True

        async def fake_summarize(text: str, url: str, focus: str) -> str:
            return "摘要"

        instance._summarize = fake_summarize  # type: ignore[method-assign]
        for unit in ("![", "![](", '![](a "', "!", "![!", "![](x!", "![](" + " " * 39996):
            document = unit * (40000 // len(unit))
            watched = await _watched(
                instance._build_text_result(
                    markdown=document, provider="jina", url="https://e.com", final_url="https://e.com",
                    start_char=0, end_char=-1, on_exceed="summarize", summary_focus="",
                )
            )
            assert watched.stall < 1.0, f"{unit[:9]!r}: {watched.stall:.2f}s"

    asyncio.run(run())
    # 正常写法照旧匹配
    matches = [
        (m.group("alt"), m.group("src"))
        for m in fetch_plugin._MD_IMAGE_RE.finditer(
            '![a [b](u.png) ![x!](y!z.png "t") ![](  p.jpg  ) ![!](!)'
        )
    ]
    assert matches == [("a [b", "u.png"), ("x!", "y!z.png"), ("", "p.jpg"), ("!", "!")], matches
    print("ok: hostile markdown lines are searched in linear time")


def test_window_cut_before_search() -> None:
    async def run() -> None:
        instance = _direct_plugin()
        instance._llm_summarize = True
        seen: list[str] = []

        async def fake_summarize(text: str, url: str, focus: str) -> str:
            seen.append(text)
            return "摘要"

        instance._summarize = fake_summarize  # type: ignore[method-assign]
        document = "![a](b.png) " + "x" * 70000 + " ![c](d.png)"
        await instance._build_text_result(
            markdown=document, provider="jina", url="https://e.com", final_url="https://e.com",
            start_char=0, end_char=-1, on_exceed="summarize", summary_focus="",
        )
        assert seen[0].count(fetch_plugin._ALT_FETCH_HINT) == 1, "超出总结上限的部分不应再被搜索"
        assert seen[0].endswith("![c](d.png)")  # 长度仍按整个窗口报告给总结提示词

    asyncio.run(run())
    print("ok: only the part that can reach the summarizer is searched")


def _article_html(size: int) -> str:
    block = (
        "<div><h2>Section</h2><p>" + "Lorem ipsum dolor sit amet. " * 8
        + "<a href='/a'>link</a></p><ul><li>one</li></ul></div>\n"
    )
    return "<html><head><title>大页面</title></head><body>" + block * (size // len(block))


def test_big_html_page_does_not_block_loop() -> None:
    async def run() -> None:
        page = _article_html(1536 * 1024)
        server, port, _ = await _serve(_text(page, "text/html; charset=utf-8"))
        async with _fake_net({"big.test": [_PUBLIC]}):
            watched = await _watched(_fetch(_direct_plugin(), f"http://big.test:{port}/"))
        server.close()
        result = watched.result
        assert result["success"] and "大页面" in result["content"], result["content"][:200]
        assert "note" not in result["metadata"], result["metadata"]
        assert watched.stall < 0.5, f"事件循环被阻塞 {watched.stall:.2f}s"
        print(f"ok: 1.5 MB page converted off the loop ({watched.elapsed:.1f}s, longest stall {watched.stall:.2f}s)")

    asyncio.run(run())


def test_fetch_cache_byte_limit() -> None:
    with _patched("_FETCH_CACHE_MAX_BYTES", 1_000_000):
        cache = fetch_plugin.FetchResultCache(max_entries=128, ttl_seconds=600)
        for name in ("a", "b", "c"):
            cache.put(name, {"kind": "image", "probe": {"data": name.encode() * 400_000}, "metadata": {}})
        assert cache.get("a") is None and cache.get("b") is not None and cache.get("c") is not None
        cache.put("huge", {"kind": "text", "markdown": "x" * 2_000_000})
        assert cache.get("huge") is None and cache.get("c") is not None, "超大条目不应挤掉其它条目"

    cache = fetch_plugin.FetchResultCache(max_entries=128, ttl_seconds=600)
    cache.put("old", {"kind": "text", "markdown": "o"})
    cache._entries["old"] = (cache._entries["old"][0] - 601, cache._entries["old"][1])
    cache.put("new", {"kind": "text", "markdown": "n"})
    assert list(cache._entries) == ["new"], "过期条目应在写入时丢弃"
    print("ok: fetch cache is bounded by bytes and drops expired entries")


def _gif_with_growing_canvas(first: tuple[int, int], later: tuple[int, int], count: int) -> bytes:
    """首帧很小、后续帧撑大画布的 GIF（拼接两张单帧 GIF 的帧数据）。"""

    def split(size: tuple[int, int]) -> tuple[bytes, bytes]:
        buffer = BytesIO()
        Image.new("P", size).save(buffer, format="GIF")
        data = buffer.getvalue()
        flags = data[10]
        offset = 13 + (3 * 2 ** ((flags & 7) + 1) if flags & 0x80 else 0)
        while data[offset] == 0x21:  # 扩展块
            offset += 2
            while data[offset]:
                offset += data[offset] + 1
            offset += 1
        return data[:offset], data[offset:-1]

    head, frame = split(first)
    return head + frame + split(later)[1] * count + b";"


def test_truncation_keeps_metadata_lines() -> None:
    async def run() -> None:
        instance = _direct_plugin()
        instance._max_content_length = 100
        result = await instance._build_text_result(
            markdown="y" * 300, provider="jina", url="https://e.com", final_url="https://e.com",
            metadata={"title": "页面标题"}, start_char=0, end_char=-1, on_exceed="truncate", summary_focus="",
        )
        content = result["content"]
        assert "标题：页面标题" in content, content
        assert content.count("本次窗口") == 1 and "本次窗口 [0, 100)" in content, content

    asyncio.run(run())
    print("ok: truncation notice keeps the title and reports one window")


def test_jina_tried_when_direct_probe_fails() -> None:
    async def run() -> None:
        jina_status = [200]

        def jina_respond(path, headers):
            return jina_status[0], {"Content-Type": "text/plain; charset=utf-8"}, "# 经 jina\n\n正文".encode()

        server, port, _ = await _serve(_text("no", status=403))
        jina, jina_port, jina_hits = await _serve(jina_respond)
        names = {"deny.test": [_PUBLIC], "jina.test": [_PUBLIC], "inside.test": [_INTERNAL]}
        with _patched("JINA_READER_BASE", f"http://jina.test:{jina_port}/"):
            async with _fake_net(names):
                instance = _direct_plugin()
                instance._jina_enabled = True
                out = await _fetch(instance, f"http://deny.test:{port}/a")
                assert out["success"] and out["provider"] == "jina" and "正文" in out["content"], out["content"]

                jina_status[0] = 500
                out = await _fetch(instance, f"http://deny.test:{port}/b")
                assert not out["success"] and "HTTP 403" in out["content"], out["content"]

                before = len(jina_hits)
                out = await _fetch(instance, "http://inside.test/c")
                assert not out["success"] and "安全策略拦截" in out["content"], out["content"]
                assert len(jina_hits) == before, "被拦截的地址不得交给 jina"
        server.close()
        jina.close()

    asyncio.run(run())
    print("ok: jina is tried when the direct probe fails, never for a refused address")


def test_charset_from_page_when_header_has_none() -> None:
    async def run() -> None:
        pages = {
            "/gbk": ("text/html", '<meta charset="gbk"><p>中文内容</p>'.encode("gbk")),
            # 网页常声明 gb2312 却用了 GBK 才有的字（镕）
            "/gb2312": (
                "text/html",
                '<meta http-equiv="Content-Type" content="text/html; charset=gb2312"><p>朱镕基</p>'.encode("gbk"),
            ),
            # 声明是按 ASCII 读到的，页面不可能是 UTF-16
            "/utf16": ("text/html", '<meta charset="utf-16"><p>中文内容</p>'.encode("utf-8")),
            "/late": ("text/html", b"<!--" + b"x" * 3000 + '--><meta charset="gbk"><p>中文内容</p>'.encode("gbk")),
            "/bad": ("text/html", '<meta charset="no-such-codec"><p>中文内容</p>'.encode("utf-8")),
            "/badheader": ("text/html; charset=no-such-codec", "<p>中文内容</p>".encode("utf-8")),
            "/header": ("text/html; charset=utf-8", '<meta charset="gbk"><p>中文内容</p>'.encode("utf-8")),
            # punycode 解码是平方级的，不当作网页编码
            "/punycode": ("text/html; charset=punycode", "<p>中文内容</p>".encode("utf-8")),
        }

        def respond(path, headers):
            content_type, body = pages[path]
            return 200, {"Content-Type": content_type}, body

        server, port, _ = await _serve(respond)
        async with _fake_net({"cn.test": [_PUBLIC]}):
            for path in pages:
                out = await _fetch(_direct_plugin(), f"http://cn.test:{port}{path}")
                expected = "朱镕基" if path == "/gb2312" else "中文内容"
                assert out["success"] and expected in out["content"], (path, out["content"])
        server.close()

    asyncio.run(run())
    print("ok: charset comes from the page when the header has none")


def test_failed_direct_fetch_is_not_remembered() -> None:
    """FA3：直接抓取失败、由 jina 顶上的结果不缓存；图片下载超时照实说，不变成 jina 的文字。"""

    async def run() -> None:
        async def on_client(reader, writer):
            path = (await reader.readuntil(b"\r\n\r\n")).decode("latin-1").split(" ")[1]
            if path == "/ok":
                writer.write(b"HTTP/1.1 200 OK\r\nContent-Type: text/html\r\nContent-Length: 2\r\n\r\nok")
                await writer.drain()
                writer.close()
                return
            kind = b"image/png" if path == "/pic" else b"text/html"
            if path == "/pic":
                writer.write(b"HTTP/1.1 200 OK\r\nContent-Type: %s\r\nContent-Length: 1000000\r\n\r\n" % kind)
            with contextlib.suppress(ConnectionError):
                while not writer.is_closing():
                    if path == "/pic":
                        writer.write(b"x" * 16)
                    await writer.drain()
                    await asyncio.sleep(0.1)

        server = await asyncio.start_server(on_client, _PUBLIC, 0)
        port = server.sockets[0].getsockname()[1]
        jina, jina_port, jina_hits = await _serve(_text("经 jina"))
        with _patched("JINA_READER_BASE", f"http://jina.test:{jina_port}/"):
            async with _fake_net({"slow.test": [_PUBLIC], "jina.test": [_PUBLIC]}):
                instance = _direct_plugin()
                instance._jina_enabled = True
                instance._timeout = 0.5
                instance._fetch_cache = fetch_plugin.FetchResultCache(8, 600)
                for attempt in (1, 2):  # 超时后由 jina 顶上，两次都真的去抓
                    out = await _fetch(instance, f"http://slow.test:{port}/page")
                    assert out["success"] and out["provider"] == "jina" and not out["cached"], out["content"]
                    assert len(jina_hits) == attempt
                out = await _fetch(instance, f"http://slow.test:{port}/pic")
                assert not out["success"] and "图片下载超时" in out["content"], out["content"]
                assert len(jina_hits) == 2, "图片不该交给 jina"
                for cached in (False, True):  # 正常的 jina 结果照旧缓存
                    out = await _fetch(instance, f"http://slow.test:{port}/ok")
                    assert out["success"] and out["cached"] is cached, out["content"]
        server.close()
        jina.close()

    asyncio.run(run())
    print("ok: a result only jina could deliver is not cached, a slow picture says so")


def test_jina_has_a_total_deadline() -> None:
    """FO7：jina 每 0.2 s 给一个字节，每次读都不超时，到 jina.timeout 仍改用本地抓取。"""

    async def run() -> None:
        async def on_client(reader, writer):
            await reader.readuntil(b"\r\n\r\n")
            await _drip(writer)

        jina = await asyncio.start_server(on_client, _PUBLIC, 0)
        server, port, _ = await _serve(_text("<h1>本地</h1>", "text/html"))
        instance = _direct_plugin()
        instance._jina_enabled = True
        instance._jina_timeout = 1.0
        with _patched("JINA_READER_BASE", f"http://jina.test:{jina.sockets[0].getsockname()[1]}/"):
            async with _fake_net({"page.test": [_PUBLIC], "jina.test": [_PUBLIC]}):
                out = await asyncio.wait_for(_fetch(instance, f"http://page.test:{port}/"), 10)
        jina.close()
        server.close()
        assert out["success"] and out["provider"] == "markdownify" and "# 本地" in out["content"], out["content"]

    asyncio.run(run())
    print("ok: jina is under a total deadline")


def test_backslash_reads_as_slash() -> None:
    """FC2：http://evil.test\\@victim.test/ 的主机是 evil.test（浏览器的读法），victim.test 的 Cookie 不随它发出。"""

    async def run() -> None:
        server, port, _ = await _serve(_text("page"))
        jina, jina_port, hits = await _serve(_text("经 jina"))
        with _patched("JINA_READER_BASE", f"http://jina.test:{jina_port}/"):
            async with _fake_net({"evil.test": [_PUBLIC], "victim.test": [_PUBLIC], "jina.test": [_PUBLIC]}):
                instance = _direct_plugin()
                instance._jina_enabled = True
                instance._domain_cookies = {"victim.test": "session=1"}
                out = await _fetch(instance, f"http://evil.test:{port}\\@victim.test:{port}/a\\b?q=c\\d")
                assert out["success"], out["content"]
                path, headers = hits[-1]
                assert path == f"/http://evil.test:{port}/@victim.test:{port}/a/b?q=c\\d", path
                assert "x-set-cookie" not in headers, headers
                await _fetch(instance, f"http://victim.test:{port}/")
                assert hits[-1][1]["x-set-cookie"] == "session=1"
        server.close()
        jina.close()

    asyncio.run(run())
    print("ok: a backslash in the address cannot move a cookie to another host")


def test_https_through_a_proxy() -> None:
    """https 经代理走 CONNECT：发出前按本机解析检查，证书按域名校验。"""
    try:
        import trustme
    except ImportError:
        print("skip: trustme not installed")
        return

    async def run() -> None:
        authority = trustme.CA()
        server_context = ssl.create_default_context(ssl.Purpose.CLIENT_AUTH)
        authority.issue_cert("public.test").configure_cert(server_context)
        server, port, _ = await _serve(_text("over tls"), ssl_context=server_context)
        asked: list[str] = []

        async def on_proxy_client(reader, writer):
            line = (await reader.readuntil(b"\r\n\r\n")).decode("latin-1").split("\r\n")[0]
            asked.append(line)
            inner_reader, inner_writer = await asyncio.open_connection(_PUBLIC, port)
            writer.write(b"HTTP/1.1 200 OK\r\n\r\n")

            async def pump(source, target):
                with contextlib.suppress(ConnectionError):
                    while data := await source.read(65536):
                        target.write(data)
                        await target.drain()
                target.close()

            await asyncio.gather(pump(reader, inner_writer), pump(inner_reader, writer))

        proxy = await asyncio.start_server(on_proxy_client, _INTERNAL, 0)
        instance = _direct_plugin()
        instance._proxy = f"http://{_INTERNAL}:{proxy.sockets[0].getsockname()[1]}"
        names = {"public.test": [_PUBLIC], "other.test": [_PUBLIC], "inside.test": [_INTERNAL]}
        with authority.cert_pem.tempfile() as ca_path, _environment("SSL_CERT_FILE", ca_path):
            async with _fake_net(names):
                out = await _fetch(instance, "https://public.test/a")
                assert out["success"] and "over tls" in out["content"], out["content"]
                out = await _fetch(instance, "https://other.test/a")
                assert not out["success"] and "CERTIFICATE_VERIFY_FAILED" in out["content"], out["content"]
                out = await _fetch(instance, "https://inside.test/a")
                assert not out["success"] and "安全策略拦截" in out["content"], out["content"]
        assert asked == ["CONNECT public.test:443 HTTP/1.1", "CONNECT other.test:443 HTTP/1.1"], asked
        server.close()
        proxy.close()

    asyncio.run(run())
    print("ok: https through a proxy is checked before it is sent, by name")


# --------------------------------------------------------------------------- #
# 恶意内容：真实的本地服务器 + 真实的转换子进程
# --------------------------------------------------------------------------- #


def _pdf(pages: int, operators: int) -> bytes:
    """一个页面对象在目录里列 pages 次的 PDF；每页的内容有 operators 个文字指令。"""
    content = zlib.compress(b"BT /F1 12 Tf 10 10 Td " + b"(ab) Tj " * operators + b"ET", 9)
    objects = [
        b"<</Type/Catalog/Pages 2 0 R>>",
        b"<</Type/Pages/Count %d/Kids[" % pages + b"3 0 R " * pages + b"]>>",
        b"<</Type/Page/Parent 2 0 R/MediaBox[0 0 200 200]/Contents 4 0 R/Resources<</Font<</F1 5 0 R>>>>>>",
        b"<</Length %d/Filter/FlateDecode>>stream\n" % len(content) + content + b"\nendstream",
        b"<</Type/Font/Subtype/Type1/BaseFont/Helvetica>>",
    ]
    out, offsets = b"%PDF-1.4\n", []
    for number, body in enumerate(objects, start=1):
        offsets.append(len(out))
        out += b"%d 0 obj\n" % number + body + b"\nendobj\n"
    table = b"".join(b"%010d 00000 n \n" % offset for offset in offsets)
    return out + (
        b"xref\n0 6\n0000000000 65535 f \n" + table
        + b"trailer<</Size 6/Root 1 0 R>>\nstartxref\n%d\n%%%%EOF" % len(out)
    )


def _png(width: int, height: int, channels: int = 1) -> bytes:
    """全黑的 8 位灰度（1）或 RGB（3）PNG，按行压缩。"""
    packer = zlib.compressobj()
    row = bytes(1 + width * channels)
    packed = b"".join(packer.compress(row) for _ in range(height)) + packer.flush()

    def chunk(kind: bytes, body: bytes) -> bytes:
        return struct.pack(">I", len(body)) + kind + body + struct.pack(">I", zlib.crc32(kind + body))

    header = struct.pack(">IIBBBBB", width, height, 8, 0 if channels == 1 else 2, 0, 0, 0)
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", header) + chunk(b"IDAT", packed) + chunk(b"IEND", b"")


def _ico(png: bytes) -> bytes:
    """目录里写着 16x16、里面装着 png 的图标：Pillow 在 Image.open 里就会解码它。"""
    return struct.pack("<HHH", 0, 1, 1) + struct.pack("<BBBBHHII", 16, 16, 0, 0, 1, 32, len(png), 22) + png


def _tiny_frames_gif(frames: int) -> bytes:
    """1x1、内容交替的许多帧，每帧 23 字节。"""
    frame = b"\x21\xf9\x04\0\x01\0\0\0\x2c" + struct.pack("<HHHH", 0, 0, 1, 1) + b"\0\x02\x02%s\x01\0"
    head = b"GIF89a" + struct.pack("<HH", 1, 1) + b"\x80\0\0" + b"\0\0\0\xff\xff\xff"
    return head + (frame % b"\x44" + frame % b"\x4c") * (frames // 2) + b";"


def _tiny_frames_tiff(frames: int) -> bytes:
    """1x1 的许多帧，每帧只有一个 102 字节的目录。"""
    size = 2 + 8 * 12 + 4
    tags = ((256, 1), (257, 1), (258, 8), (259, 1), (262, 1), (273, 8), (278, 1), (279, 1))
    entries = struct.pack("<H", 8) + b"".join(struct.pack("<HHII", tag, 4, 1, value) for tag, value in tags)
    out = [b"II*\0" + struct.pack("<I", 12) + bytes(4)]
    for index in range(1, frames + 1):
        out.append(entries + struct.pack("<I", 12 + index * size if index < frames else 0))
    return b"".join(out)


# 测试用的小上限：软时限 4 s、内存 400 MB，每一种都在几秒内碰到。软时限短到 1 s 时，机器忙起来连该转成的
# 页面也会超时
_SMALL_LIMITS = {**fetch_plugin._CHILD_LIMITS, "soft_seconds": 4, "memory_bytes": 400 * 1024 * 1024}
_PLAIN = "以下是纯文本"
_TOO_LONG = "只保留了开头部分"


def test_hostile_content_is_contained() -> None:
    """审查里找到的每一种恶意内容抓一次：调用按时结束、给出有用的结果，事件循环照转，本进程内存不涨。"""
    long_path = "/" + "u" * 60_000 + "/"
    photo = _make_image_bytes("jpeg", (200, 150))
    markers = photo[:2] + b"\xff\xfe\x00\x02" * (1 << 18) + photo[2:]
    quadratic = 60_000
    # 名字 → (类型, 正文, 元信息里的说明应包含, 正文应包含)
    pages = {
        "FO1 br then p": ("text/html", b"<title>t</title>text" + b"<br>" * quadratic + b"</p>" * quadratic, _PLAIN, "text"),
        "FA1 links on a long address": ("text/html", b"<a href=x>link</a> " * 300, _TOO_LONG, "link"),
        "FA2 ol start of 4000 digits": (
            "text/html", b"<ol start=" + b"9" * 4000 + b"><li>" + b"line<br>" * 3000 + b"</li></ol>", _TOO_LONG, "line",
        ),
        "FN2 json at depth 900": (
            "application/json", b"[" * 900 + b"0," * 250_000 + b"0" + b"]" * 900, _TOO_LONG, "```json",
        ),
        "FN4 colspan of 5000 digits": (
            "text/html", b"<table><tr><td colspan=" + b"9" * 5000 + b">cell</td></tr></table>", _PLAIN, "cell",
        ),
        "colspan total": ("text/html", b"<table><tr>" + b"<td colspan=1000>x</td>" * 60_000, _PLAIN, "x\nx"),
        "long list": ("text/html", b"<ol>" + b"<li>x</li>" * 30_000 + b"</ol>", _PLAIN, "x\nx"),
        "rows in tbodies": ("text/html", b"<table>" + b"<tbody><tr><td>x</td></tr></tbody>" * 8000, _PLAIN, "x\nx"),
        "too deep to recurse": ("text/html", b"<div>" * 3000 + b"deep", _PLAIN, "deep"),
        "script in the plain text": (
            "text/html", b"<script>evil()</script><style>evil{}</style>" + b"<div>" * 3000 + b"deep", _PLAIN, "deep",
        ),
        "FO5 pdf, one page 1000 times": ("application/pdf", _pdf(1000, 3000), "共 1000 页，只读到第", "## 第 1 页\n\nabab"),
    }
    # 名字 → (类型, 正文, 图片应有的宽高；None 表示应报告超出上限)
    images = {
        "FD1 16,000,000 x 1": ("image/png", _png(16_000_000, 1), (4096, 16)),
        "FO3 jpeg full of empty markers": ("image/jpeg", markers, (200, 150)),
        "FO3 icon holding 110 megapixels": ("image/x-icon", _ico(_png(11_000, 10_000, 3)), None),
        "FO4 gif of 80,000 frames": ("image/gif", _tiny_frames_gif(80_000), (1, 1)),
        "FN3 tiff of 100,000 frames": ("image/tiff", _tiny_frames_tiff(100_000), (1, 1)),
    }
    api_paths = [f"/{len(pages) + index}" for index in (1, 2)]  # 两张 FO3
    bodies = {f"/{index}": case for index, case in enumerate([*pages.values(), *images.values()])}

    def respond(path, headers):
        if path == "/1":
            return 302, {"Location": long_path + "1"}, b""
        content_type, body = bodies["/1" if path.startswith(long_path) else path][:2]
        return 200, {"Content-Type": content_type}, body

    async def run() -> None:
        server, port, _ = await _serve(respond)
        instance = _direct_plugin()
        instance._acceptable_formats = {"png", "jpeg"}  # 让 GIF 需要转码
        async with _fake_net({"evil.test": [_PUBLIC]}):
            watched = await _watched(
                _all(*(_fetch(instance, f"http://evil.test:{port}{path}") for path in bodies))
            )
            # 公开 API 的图片路径只要尺寸与格式，同样在子进程里读
            described = await _watched(
                _all(*(instance.api_fetch_url(url=f"http://evil.test:{port}{path}") for path in api_paths))
            )
        server.close()
        for result, expected in zip(described.result, ("格式 jpeg，尺寸 200x150", "图片转换超出上限"), strict=True):
            assert result["processed"] == "metadata_only" and expected in result["content"], result["content"]
        assert described.stall < 0.5 and described.grown < 100, described
        results = iter(watched.result)
        for name, (_, _, note, text) in pages.items():
            result = next(results)
            assert result["success"], (name, result["content"][:300])
            assert note in result["metadata"].get("note", ""), (name, result["metadata"].get("note"))
            assert note in result["content"] and text in result["content"], (name, result["content"][:300])
            assert "evil()" not in result["content"] and "evil{}" not in result["content"], name
            assert result["total_chars"] <= 4 * 1024 * 1024 and len(result["content"]) < 20_000, name
        for name, (_, _, size) in images.items():
            result = next(results)
            if size is None:
                assert not result["success"] and "图片转换超出上限" in result["content"], (name, result["content"][:300])
                continue
            assert result["success"], (name, result["content"][:300])
            info = result["content_items"][0]["metadata"]
            assert (info["width"], info["height"]) == size and not info["animation_preserved"], (name, info)
            returned = b64decode(result["content_items"][0]["data"])
            if info["converted"]:
                with Image.open(BytesIO(returned)) as img:
                    assert img.size == size and getattr(img, "n_frames", 1) == 1, (name, img.format, img.size)
            else:
                assert returned == markers, name
            assert ("动图只取了首帧" in result["content"]) == ("frames" in name), (name, result["content"][:300])
        assert watched.stall < 0.5, f"事件循环被卡住 {watched.stall:.2f}s"
        assert watched.grown < 100, f"插件进程多占 {watched.grown:.0f} MB"
        assert watched.elapsed < fetch_plugin._CHILD_WALL_SECONDS, watched.elapsed
        print(
            f"ok: {len(bodies)} hostile pages, PDFs and pictures contained ({watched.elapsed:.1f}s, "
            f"longest stall {watched.stall:.2f}s, +{watched.grown:.0f} MB)"
        )

    # 二十来个转换排两个位置，忙的机器上靠后的要排一分钟：这里不测排队时限
    with _patched("_CHILD_LIMITS", _SMALL_LIMITS), _patched("_CHILD_WALL_SECONDS", 150.0):
        asyncio.run(run())


def test_killed_child_is_an_error_and_not_cached() -> None:
    """软时限没拦住时由内核或父进程的时限收场：明确报错、不进缓存、不留下子进程，下一个页面照常。"""
    slow = b"<br>" * 100_000 + b"</p>" * 100_000

    def respond(path, headers):
        return 200, {"Content-Type": "text/html"}, slow if path == "/slow" else b"<h1>fine</h1>"

    def children() -> str:
        return Path(f"/proc/self/task/{os.getpid()}/children").read_text().strip()

    async def run() -> None:
        server, port, hits = await _serve(respond)
        limits = {**fetch_plugin._CHILD_LIMITS, "soft_seconds": 1000}
        cases = {
            "cpu": ({**limits, "cpu_seconds": 1}, 45.0),
            "wall": (limits, 1.0),
            "memory before the fallback": ({**limits, "memory_bytes": 1}, 45.0),
        }
        async with _fake_net({"evil.test": [_PUBLIC]}):
            for name, (child_limits, wall) in cases.items():
                instance = _direct_plugin()
                instance._fetch_cache = fetch_plugin.FetchResultCache(8, 600)
                started = time.monotonic()
                with _patched("_CHILD_LIMITS", child_limits), _patched("_CHILD_WALL_SECONDS", wall):
                    result = await _fetch(instance, f"http://evil.test:{port}/slow")
                assert time.monotonic() - started < 20, name
                assert not result["success"], (name, result["content"][:300])
                assert "页面转换超出上限" in result["content"] or name.startswith("memory"), result["content"][:300]
                assert not instance._fetch_cache._entries and not children(), (name, children())
                assert (await _fetch(instance, f"http://evil.test:{port}/ok"))["success"], name

            # 调用被取消（插件卸载、宿主放弃）：子进程一起结束
            task = asyncio.create_task(_fetch(_direct_plugin(), f"http://evil.test:{port}/slow"))
            while not children():
                await asyncio.sleep(0.01)
            # 内存不够时内核先杀它；不写核心转储（里面有页面内容）。上限在子进程就绪前设好
            child = Path("/proc") / children().split()[0]
            deadline = time.monotonic() + 10
            no_core = ["Max", "core", "file", "size", "0", "0", "bytes"]  # 三项上限里最后设的一项
            while time.monotonic() < deadline:
                score = (child / "oom_score_adj").read_text().strip()
                limits = [line.split() for line in (child / "limits").read_text().splitlines()]
                if score == "1000" and no_core in limits:
                    break
                await asyncio.sleep(0.01)
            assert score == "1000" and no_core in limits, (score, limits)
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
            assert not children(), children()

            # 全插件同时最多两个，多的排队
            instance = _direct_plugin()
            most = 0
            pending = {asyncio.create_task(_fetch(instance, f"http://evil.test:{port}/ok")) for _ in range(6)}
            fetches = list(pending)
            while pending:
                _, pending = await asyncio.wait(pending, timeout=0.005)
                most = max(most, len(children().split()))
            assert all(task.result()["success"] for task in fetches) and most == 2, most
        server.close()

    asyncio.run(run())
    print("ok: a killed child is one clear error, never cached, and leaves nothing behind")


def test_child_that_cannot_start_or_talks_too_much(tmp_dir: Path) -> None:
    child = tmp_dir / "convert_child.py"
    instance = _direct_plugin()
    instance._plugin_dir = tmp_dir

    def convert() -> tuple:
        return asyncio.run(instance._run_child("page", b"x" * 1_000_000))

    os.environ["FETCH_TEST_SECRET"] = "s"
    try:
        cases = {
            "print('ImportError: no bs4')": "没有就绪（ImportError: no bs4）",
            "raise SystemExit(3)": "没有就绪（退出码 3）",
            "import sys; print('ready', flush=True); sys.exit(1)": "页面转换超出上限",  # 不读输入就死掉
            "import sys; print('ready', flush=True); sys.stdin.buffer.read()\nwhile True: print('x' * 1000)": "页面转换超出上限",
        }
        for source, expected in cases.items():
            child.write_text(source)
            started = time.monotonic()
            try:
                convert()
            except fetch_plugin.FetchUrlError as exc:
                assert expected in str(exc), (source, exc)
            else:
                raise AssertionError(source)
            assert time.monotonic() - started < 20, "应当按输出的字节数停下，而不是等到总时限"
        child.write_text(
            "import json, os, sys\nprint('ready', flush=True)\nsys.stdin.buffer.read()\nprint(json.dumps(dict(os.environ)))"
        )
        assert "FETCH_TEST_SECRET" not in convert()[0], "子进程不该拿到父进程的环境变量"
        child.write_text("import sys, time\nprint('ready', flush=True)\nsys.stdin.buffer.read()\ntime.sleep(2)\nprint('{}')")
        waiting = asyncio.run(_watched(instance._run_child("page", b"x")))
        assert waiting.gap < 1.0, f"等子进程的 2 s 里事件循环应照常转，停了 {waiting.gap:.2f}s"
    finally:
        del os.environ["FETCH_TEST_SECRET"]
    print("ok: a child that cannot start says why, one that floods the pipe is stopped")


def test_plugin_process_does_not_load_the_parsers() -> None:
    code = "import sys, plugin; print([m for m in ('bs4', 'markdownify', 'pypdf', 'PIL', 'convert_child') if m in sys.modules])"
    out = subprocess.run(
        [sys.executable, "-c", code], cwd=PLUGIN_DIR, env={**os.environ, "PYTHONPATH": os.pathsep.join(sys.path)},
        capture_output=True, text=True, check=True,
    ).stdout
    assert out.strip() == "[]", out
    print("ok: the plugin process imports no HTML, PDF or image library")


def test_compressed_answers_are_bounded() -> None:
    """FN1、FC1：套了两层的压缩、重定向的正文、一层压缩的大正文，都不在插件进程里膨胀。"""
    packer = zlib.compressobj(9, zlib.DEFLATED, 31)
    single = b"".join(packer.compress(bytes(1 << 20)) for _ in range(60)) + packer.flush()
    refused = {"/twice": "gzip, gzip", "/two": "deflate, gzip", "/br": "br", "/zstd": "ZSTD", "/gzip-br": "gzip, br"}
    # RO-4：只有一层压缩、旁边写着别的东西的照样接受
    one_gzip = {"/aws": "gzip,aws-chunked", "/trailing": "gzip,", "/identity": "gzip, identity"}
    encodings = {**refused, **one_gzip, "/none": "none", "/utf8": "UTF-8"}
    seen: list[str] = []

    async def on_client(reader, writer):
        with contextlib.suppress(ConnectionError, asyncio.IncompleteReadError):
            head = (await reader.readuntil(b"\r\n\r\n")).decode("latin-1")
            path = head.split(" ")[1]
            seen.append(head.lower())
            if path == "/hop":  # 重定向带着 60 MB 正文
                writer.write(b"HTTP/1.1 302 X\r\nLocation: /ok\r\nContent-Length: %d\r\n\r\n" % (60 << 20))
                block = bytes(1 << 16)
                for _ in range(60 << 4):
                    writer.write(block)
                    await writer.drain()
            else:
                extra, body = "", b"<h1>fine</h1>"
                if path == "/hop-twice":
                    writer.write(b"HTTP/1.1 302 X\r\nLocation: /ok\r\nContent-Encoding: gzip, gzip\r\n")
                    writer.write(b"Content-Length: %d\r\n\r\n" % len(twice) + twice)
                elif path in encodings:
                    extra = f"Content-Encoding: {encodings[path]}\r\n"
                    body = twice if path == "/twice" else gzip.compress(body) if path in one_gzip else body
                elif path == "/once":
                    extra, body = "Content-Encoding: gzip\r\n", single
                writer.write(f"HTTP/1.1 200 X\r\nContent-Type: text/html\r\n{extra}".encode())
                writer.write(b"Content-Length: %d\r\n\r\n" % len(body) + body)
            await writer.drain()
        writer.close()

    twice = gzip.compress(single)

    async def run() -> None:
        server = await asyncio.start_server(on_client, _PUBLIC, 0)
        port = server.sockets[0].getsockname()[1]
        async with _fake_net({"zip.test": [_PUBLIC]}):
            for allow_private in (False, True):  # 两种客户端都要有这个钩子
                instance = _direct_plugin()
                instance._allow_private_networks = allow_private
                host = _PUBLIC if allow_private else "zip.test"
                for path in ("/hop", "/hop-twice", *encodings, "/once"):
                    watched = await _watched(_fetch(instance, f"http://{host}:{port}{path}"))
                    content = watched.result["content"]
                    if path in refused:
                        assert not watched.result["success"] and "不接受的内容编码" in content, (path, content[:300])
                    elif path == "/once":  # 60 KB 解出 60 MB：读到 4 MB 就停
                        assert "正文超过 4194304 字节" in content, content[:300]
                    else:
                        assert watched.result["success"] and "# fine" in content, (path, content[:300])
                    assert watched.grown < 40, f"{path}: +{watched.grown:.0f} MB"
        server.close()
        assert all("accept-encoding: gzip, deflate\r\n" in head for head in seen), seen[0]

    # 装了 brotli / zstandard 时 httpx 默认还会要 br、zstd：这里当作装了
    default = httpx._client.ACCEPT_ENCODING
    httpx._client.ACCEPT_ENCODING = "gzip, deflate, br, zstd"
    try:
        asyncio.run(run())
    finally:
        httpx._client.ACCEPT_ENCODING = default
    print("ok: stacked encodings refused, one gzip among other names read, redirect bodies dropped, gzip bounded")


def test_gzip_followed_by_zeros_ends_with_the_stream() -> None:
    """R1-1：一小段 gzip 后面跟没完没了的零：压缩流一结束就返回，事件循环不受影响。"""
    png = _make_image_bytes("png", (40, 30))
    bodies = {"/text": (b"text/html", b"<h1>fine</h1>"), "/pic": (b"image/png", png)}
    packer = zlib.compressobj(9, zlib.DEFLATED, 31)  # 200 KB 解出 200 MB
    bomb = b"".join(packer.compress(bytes(1 << 20)) for _ in range(200)) + packer.flush()

    async def on_client(reader, writer):
        path = (await reader.readuntil(b"\r\n\r\n")).decode("latin-1").split(" ")[1]
        kind, body = bodies.get(path, (b"image/png", b""))
        writer.write(b"HTTP/1.1 200 OK\r\nContent-Type: %s\r\nContent-Encoding: gzip\r\n" % kind)
        writer.write(b"Connection: close\r\n\r\n" + (bomb if path == "/bomb" else gzip.compress(body)))
        with contextlib.suppress(ConnectionError):
            while path != "/bomb" and not writer.is_closing():
                writer.write(bytes(1 << 16))
                await writer.drain()
        writer.close()

    async def run() -> None:
        server = await asyncio.start_server(on_client, _PUBLIC, 0)
        port = server.sockets[0].getsockname()[1]
        instance = _direct_plugin()
        instance._timeout = 10.0  # 总时限 20 s
        async with _fake_net({"zero.test": [_PUBLIC]}):
            watched = await _watched(
                _all(*(_fetch(instance, f"http://zero.test:{port}{path}") for path in ("/text", "/pic", "/text")))
            )
            # 一层压缩的大正文解到下载上限为止；网络上的一块能解出全部，事件循环仍要转得动
            bombs = await _watched(_all(*(_fetch(_direct_plugin(), f"http://zero.test:{port}/bomb") for _ in range(3))))
        server.close()
        for result in bombs.result:
            assert not result["success"] and "图片超过下载大小上限" in result["content"], result["content"][:300]
        assert bombs.stall < 0.3, bombs.stall
        text, picture, again = watched.result
        for result in (text, again):
            assert result["success"] and "# fine" in result["content"], result["content"][:300]
        assert picture["success"] and b64decode(picture["content_items"][0]["data"]) == png, picture["content"][:300]
        assert watched.elapsed < 15 and watched.stall < 0.5 and watched.grown < 40, (
            watched.elapsed, watched.stall, watched.grown,
        )
        print(f"ok: a gzip stream followed by endless zeros ends with the stream ({watched.elapsed:.1f}s)")

    asyncio.run(run())


def test_gzip_and_deflate_come_out_whole() -> None:
    """解压改由插件做以后，gzip、带头和不带头的 deflate 解出来的正文与原文一字不差。"""
    text = "".join(f"line {number} of an ordinary page\n" for number in range(20_000))  # 要解很多次
    body = text.encode()
    # 比一次解出的量多一个字节，又压得很小：解满一次时输入已经吃完，最后那个字节还在解压器里
    over = b"x" * (fetch_plugin._UNPACK_PIECE + 1)
    packed = {
        "/gzip": ("gzip", gzip.compress(body)),
        "/capitals": ("GZip", gzip.compress(body)),
        "/deflate": ("deflate", zlib.compress(body)),
        "/raw": ("deflate", zlib.compress(body)[2:-4]),
        "/just-over": ("deflate", zlib.compress(over)[2:-4]),
        "/broken": ("gzip", b"not gzip at all"),
    }

    def respond(path, headers):
        coding, data = packed[path]
        return 200, {"Content-Type": "text/plain", "Content-Encoding": coding}, data

    async def run() -> None:
        server, port, _ = await _serve(respond)
        instance = _direct_plugin()
        instance._max_content_length = len(text)
        async with _fake_net({"zip.test": [_PUBLIC]}):
            for path in packed:
                out = await _fetch(instance, f"http://zip.test:{port}{path}")
                if path == "/broken":
                    assert not out["success"] and "DecodingError" in out["content"], out["content"][:300]
                else:
                    expected = over.decode() if path == "/just-over" else text
                    assert out["success"] and out["content"].endswith("\n\n" + expected), (path, out["content"][:300])
        server.close()

    asyncio.run(run())
    print("ok: gzip and deflate answers come out whole")


def test_answers_in_single_bytes_do_not_stall_the_loop() -> None:
    """RO-3：一次读到上万个单字节的分块，每块之后都让事件循环做别的事。"""
    body = b"".join(b"1\r\n%c\r\n" % byte for byte in b"x" * 100_000) + b"0\r\n\r\n"

    async def on_client(reader, writer):
        await reader.readuntil(b"\r\n\r\n")
        writer.write(b"HTTP/1.1 200 OK\r\nContent-Type: text/plain\r\nTransfer-Encoding: chunked\r\n")
        writer.write(b"Connection: close\r\n\r\n" + body)
        with contextlib.suppress(ConnectionError):
            await writer.drain()
        writer.close()

    async def run() -> None:
        server = await asyncio.start_server(on_client, _PUBLIC, 0)
        port = server.sockets[0].getsockname()[1]
        async with _fake_net({"byte.test": [_PUBLIC]}):
            watched = await _watched(_all(*(_fetch(_direct_plugin(), f"http://byte.test:{port}/") for _ in range(3))))
        server.close()
        for result in watched.result:
            assert result["success"] and result["total_chars"] == 100_000, result["content"][:300]
        assert watched.stall < 0.25, watched.stall
        print(f"ok: answers in single bytes keep the loop turning (longest stall {watched.stall:.2f}s)")

    asyncio.run(run())


def test_long_text_is_cut_with_a_note() -> None:
    async def run() -> None:
        page = "<h1>开头</h1>" + "<p>正文</p>" * 5000
        server, port, _ = await _serve(
            lambda path, headers: (200, {"Content-Type": "application/pdf" if path == "/pdf" else "text/html"}, page.encode())
        )
        jina, jina_port, _ = await _serve(_text("# jina 标题\n\n" + "j" * 50000))
        broken, broken_port, _ = await _serve(_text("down", status=500))
        names = {"big.test": [_PUBLIC], "jina.test": [_PUBLIC]}
        with (
            _patched("_MAX_TEXT_DOWNLOAD_SIZE", 2000),
            _patched("JINA_READER_BASE", f"http://jina.test:{jina_port}/"),
        ):
            async with _fake_net(names):
                out = await _fetch(_direct_plugin(), f"http://big.test:{port}/")
                assert out["success"] and "# 开头\n\n正文" in out["content"], out["content"][:300]
                assert "注意：正文超过 2000 字节，只下载了开头部分" in out["content"], out["content"][:300]

                instance = _direct_plugin()
                instance._jina_enabled = True
                out = await _fetch(instance, f"http://big.test:{port}/")
                assert out["provider"] == "jina" and out["metadata"]["title"] == "jina 标题", out["metadata"]
                assert "正文超过 2000 字节" in out["metadata"]["note"] and out["total_chars"] < 2000
                with _patched("JINA_READER_BASE", f"http://jina.test:{broken_port}/"):
                    out = await _fetch(instance, f"http://big.test:{port}/")
                assert out["provider"] == "markdownify" and out["total_chars"] < 2000, out["content"][:300]
                assert "正文超过 2000 字节" in out["metadata"]["note"], out["metadata"]

                # PDF 不受文本上限约束，用 fetch.max_download_size；缺了后半截就没有用，所以超过是错误
                out = await _fetch(_direct_plugin(), f"http://big.test:{port}/pdf")
                assert "解析失败（Pdf" in out["content"], out["content"][:300]
                instance = _direct_plugin()
                instance._max_download_size = 1024
                out = await _fetch(instance, f"http://big.test:{port}/pdf")
                assert "PDF超过下载大小上限" in out["content"], out["content"][:300]
        server.close()
        jina.close()
        broken.close()

    asyncio.run(run())
    print("ok: text over the limit is cut with a note")


def test_page_fields_cannot_blow_up_the_reply() -> None:
    """FO6：标题、摘要、日期、类型、地址与错误里的外来文字都有长度上限，正文与元信息一致。"""
    long = "长" * 1_000_000
    pages = {
        "/title": ("text/html", f"<title>{long}</title><p>hi</p>"),
        "/meta": (
            "text/html",
            f"<meta name=description content='{long}'><meta name=date content='{long[:300_000]}'><p>hi</p>",
        ),
        "/json": ("application/json", json.dumps({"title": long, "summary": {"a": long}}, ensure_ascii=False)),
        "/type": ("text/html/" + "c" * 50_000, "<p>hi</p>"),
    }

    def respond(path, headers):
        if path == "/hop":
            return 302, {"Location": "/" + "u" * 60_000}, b""
        content_type, body = pages.get(path, ("text/html", "<p>hi</p>"))
        return 200, {"Content-Type": content_type}, body.encode()

    async def bad_status(reader, writer):
        await reader.readuntil(b"\r\n\r\n")
        writer.write(b"HTTP/9 " + b"x" * 50_000 + b"\r\n\r\n")
        await writer.drain()
        writer.close()

    async def run() -> None:
        server, port, _ = await _serve(respond)
        broken = await asyncio.start_server(bad_status, _PUBLIC, 0)
        async with _fake_net({"long.test": [_PUBLIC]}):
            for path in (*pages, "/hop"):
                out = await _fetch(_direct_plugin(), f"http://long.test:{port}{path}")
                assert out["success"], (path, out["content"][:300])
                notice = out["content"].split("\n\n", 1)[0]
                assert len(notice) < 5000 and len(str(out["metadata"])) < 2000, (path, len(notice), len(str(out["metadata"])))
                if path == "/title":
                    assert out["metadata"]["title"] == "长" * 300 + "…" and "标题：" + "长" * 300 + "…\n" in notice
            out = await _fetch(_direct_plugin(), f"http://long.test:{broken.sockets[0].getsockname()[1]}/")
            assert not out["success"] and len(out["content"]) < 2100, len(out["content"])
        server.close()
        broken.close()

    asyncio.run(run())
    print("ok: page fields, addresses and error texts are cut in the reply")


def test_long_addresses_are_cut_in_every_result(tmp_dir: Path) -> None:
    """R1-2：返回的字典里的地址与说明里一样截断；拼相对链接仍用完整地址。"""
    path = "/" + "u" * 3000 + "/"
    gif = _make_animated_gif_bytes((40, 30))

    def respond(requested, headers):
        if requested.startswith("/go"):
            return 302, {"Location": path + requested[3:]}, b""
        if requested.endswith("pic"):
            return 200, {"Content-Type": "image/gif"}, gif
        return 200, {"Content-Type": "text/html"}, b"<p><a href=x>link</a></p>"

    def addresses(value) -> list[str]:
        if isinstance(value, dict):
            found = [v for k, v in value.items() if k in {"final_url", "source_url", "url", "description"} and isinstance(v, str)]
            return found + [a for v in value.values() for a in addresses(v)]
        return [a for v in value for a in addresses(v)] if isinstance(value, list) else []

    async def run() -> None:
        server, port, _ = await _serve(respond)
        base = f"http://long.test:{port}"
        instance, describing = _direct_plugin(), _direct_plugin()
        _describing(describing, tmp_dir, 0)
        describing._alt_min_dimension = 1  # 测试图只有 40x30，不当图标跳过
        async with _fake_net({"long.test": [_PUBLIC]}):
            page = await _fetch(instance, base + "/gopage")
            empty = await instance.fetch_url(url=base + "/gopage", start_char=9000)
            picture = await _fetch(instance, base + "/gopic")
            described = await instance.api_fetch_url(url=base + "/gopic")
            procedure = await instance.invoke_procedure("fetch_url.fetch", "r", {"url": base + "/gopage"})
            # 要抓的地址本身就长（图片条目里记的是它），以及生成了描述的结果
            long_picture = await _fetch(instance, base + path + "pic")
            with_words = await describing.api_fetch_url(url=base + path + "pic")
        server.close()
        assert f"[link]({base}{path}x)" in page["content"], page["content"][-300:]
        assert empty["processed"] == "empty" and described["processed"] == "metadata_only"
        assert with_words["processed"] == "described", with_words
        results = [page, empty, picture, described, procedure["data"], procedure["metadata"], long_picture, with_words]
        found = addresses(results)
        assert len(found) == 14 and max(map(len, found)) < 2100, (len(found), max(map(len, found)))

    asyncio.run(run())
    print("ok: addresses are cut in every result, links are still joined to the whole address")


def test_queue_wait_says_so() -> None:
    """R1-3、H1-3：时间主要花在排队上的转换（没排到，或排到时已经所剩无几），不说页面超出了上限。"""

    async def stuck(*_args) -> None:
        await asyncio.sleep(10)

    async def message(free_after: float | None) -> str:
        instance = _direct_plugin()
        instance._child_slots = asyncio.Semaphore(0)
        instance._talk_to_child = stuck  # type: ignore[method-assign]  # 只看时间花在哪里
        if free_after is not None:
            asyncio.get_running_loop().call_later(free_after, instance._child_slots.release)
        try:
            await instance._run_child("page", b"x")
        except fetch_plugin.FetchUrlError as exc:
            return str(exc)
        raise AssertionError("应当超时")

    async def run() -> None:
        with _patched("_CHILD_WALL_SECONDS", 1.0):
            never, late, early = await _all(message(None), message(0.8), message(0.2))
        for text in (never, late):
            assert "排队超时" in text and "超出上限" not in text, text
        assert "超出上限" in early and "排队" not in early, early

    asyncio.run(run())
    print("ok: a conversion that mostly waited says so")


def test_first_frame_has_a_note() -> None:
    """R1-6：动图只取了首帧时 metadata.note 与「注意」行都说明；原样回传的图没有。"""
    gif = _make_animated_gif_bytes((64, 64))

    async def run() -> None:
        server, port, _ = await _serve(lambda path, headers: (200, {"Content-Type": "image/gif"}, gif))
        cut, whole = _direct_plugin(), _direct_plugin()
        cut._max_dimension = 32
        async with _fake_net({"gif.test": [_PUBLIC]}):
            first = await _fetch(cut, f"http://gif.test:{port}/")
            same = await _fetch(whole, f"http://gif.test:{port}/")
        server.close()
        assert first["metadata"]["note"] == "动图只取了首帧" and "注意：动图只取了首帧" in first["content"], first
        assert "note" not in same["metadata"] and "首帧" not in same["content"], same["content"]

    asyncio.run(run())
    print("ok: a picture cut to its first frame says so in metadata.note")


def test_picture_that_stalls_at_once_is_not_handed_to_jina() -> None:
    """R1-7：响应头说是图片、正文几个字节就停住：照实说超时。"""

    async def run() -> None:
        async def on_client(reader, writer):
            await reader.readuntil(b"\r\n\r\n")
            writer.write(b"HTTP/1.1 200 OK\r\nContent-Type: image/png\r\nContent-Length: 1000\r\n\r\n\x89PNG")
            await writer.drain()
            await asyncio.sleep(5)
            writer.close()

        server = await asyncio.start_server(on_client, _PUBLIC, 0)
        jina, jina_port, jina_hits = await _serve(_text("经 jina"))
        instance = _direct_plugin()
        instance._jina_enabled = True
        instance._timeout = 3.0  # 响应头要在这个时间里到：忙的机器上半秒不够稳
        with _patched("JINA_READER_BASE", f"http://jina.test:{jina_port}/"):
            async with _fake_net({"slow.test": [_PUBLIC], "jina.test": [_PUBLIC]}):
                out = await _fetch(instance, f"http://slow.test:{server.sockets[0].getsockname()[1]}/")
        server.close()
        jina.close()
        assert not out["success"] and "图片下载超时" in out["content"] and not jina_hits, out["content"]

    asyncio.run(run())
    print("ok: a picture that stalls in its first bytes is not turned into jina's text")


def test_many_adjacent_text_pieces_still_give_markdown() -> None:
    """R1-11：四万行各带一个多余的 </br>（四万段相邻的文字）照样转成 Markdown。"""
    markdown, metadata = _page("<h1>标题</h1>" + "one ordinary line of the page</br>\n" * 40_000)
    assert "note" not in metadata and markdown.startswith("# 标题"), (metadata, markdown[:100])
    assert markdown.count("one ordinary line of the page") == 40_000
    # 剔掉标签后两边的文字并成一段，中间只留一个空格
    assert "one two" in _page("<p>one <script></script> two</p>")[0]
    print("ok: tens of thousands of adjacent text pieces are joined in one pass")


def main() -> int:
    failed: list[str] = []
    for name, test in list(globals().items()):
        if not name.startswith("test_"):
            continue
        try:
            if inspect.signature(test).parameters:
                with tempfile.TemporaryDirectory() as tmp:
                    test(Path(tmp))
            else:
                test()
        except Exception:
            traceback.print_exc()
            failed.append(name)
    print(f"\n失败：{'、'.join(failed)}" if failed else "\n全部冒烟测试通过")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
