"""离线冒烟测试：不依赖 MaiBot Host，验证插件可导入与纯逻辑部分行为。

运行方式（在仓库根目录）：
    PYTHONPATH=../maibot-plugin-sdk python tests/smoke_test.py
"""

from __future__ import annotations

import asyncio
import contextlib
import gzip
import ipaddress
import json
import os
import socket
import ssl
import sys
import time
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace

import tomllib

PLUGIN_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PLUGIN_DIR))

from PIL import Image

import plugin as fetch_plugin

_INBOUND = dict(
    acceptable_formats={"jpeg", "png", "gif", "webp"},
    convert_format="webp",
    max_image_size=16 * 1024 * 1024,
    max_dimension=4096,
    quality_start=80,
    quality_floor=10,
)

_VLM = dict(
    convert_format="webp",
    target_image_size=1024 * 1024,
    max_dimension=2048,
    max_quality=80,
    min_quality=10,
    animated_policy="keep_animated",
    max_animation_frames=512,
)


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
    raw = '{"title":"示例","description":"说明","count":3}'
    formatted = fetch_plugin._format_json_as_markdown(raw)
    assert formatted.startswith("```json")
    assert '"title": "示例"' in formatted
    metadata = fetch_plugin._metadata_from_json_text(raw)
    assert metadata["title"] == "示例"
    assert metadata["description"] == "说明"
    print("ok: JSON formatting + metadata extraction")


def test_html_metadata_extraction() -> None:
    html = (
        "<html><head><title>页面标题</title>"
        '<meta name="description" content="页面摘要">'
        '<meta property="article:published_time" content="2026-01-01T00:00:00Z">'
        "</head><body><p>正文</p></body></html>"
    )
    metadata = fetch_plugin._extract_html_metadata(html)
    assert metadata["title"] == "页面标题"
    assert metadata["description"] == "页面摘要"
    assert metadata["published_at"] == "2026-01-01T00:00:00Z"
    print("ok: HTML metadata extraction")


def test_pdf_to_markdown_blocking_blank_pdf() -> None:
    try:
        from pypdf import PdfWriter
    except ImportError:
        print("skip: pypdf not installed")
        return

    buffer = BytesIO()
    writer = PdfWriter()
    writer.add_blank_page(width=72, height=72)
    writer.write(buffer)
    try:
        fetch_plugin._pdf_to_markdown_blocking(buffer.getvalue())
    except fetch_plugin.FetchUrlError as exc:
        assert "未能从 PDF 提取到文本" in str(exc)
    else:
        raise AssertionError("空白 PDF 应触发可读错误")
    print("ok: blank PDF local extraction error path")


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
    result = fetch_plugin._normalize_inbound_image_blocking(data, **_INBOUND)
    assert result["converted"] is False
    assert result["data"] == data
    print("ok: acceptable small image passes through untouched")


def test_inbound_preprocess_oversized_dimension() -> None:
    # 体积与格式均可接受，但最长边超过 max_dimension → 预处理编码
    data = _make_image_bytes("png", (3000, 2000))
    result = fetch_plugin._normalize_inbound_image_blocking(
        data,
        **{**_INBOUND, "max_dimension": 2048},
    )
    assert result["converted"] is True
    assert result["format"] == "webp"
    assert max(result["width"], result["height"]) <= 2048
    print("ok: oversized dimension preprocessed and downscaled")


def test_inbound_preprocess_oversized_acceptable_format() -> None:
    # 可接受格式但超过 max_image_size → 预处理编码
    data = _make_image_bytes("png", (1200, 1200), noisy=True)
    result = fetch_plugin._normalize_inbound_image_blocking(
        data,
        **{**_INBOUND, "max_image_size": 200 * 1024},
    )
    assert result["converted"] is True
    assert result["format"] == "webp"
    assert len(result["data"]) < len(data)
    print("ok: oversized acceptable format preprocessed to webp")


def test_inbound_format_conversion() -> None:
    data = _make_image_bytes("bmp", (64, 64))
    result = fetch_plugin._normalize_inbound_image_blocking(data, **_INBOUND)
    assert result["converted"] is True
    assert result["format"] == "webp"
    with Image.open(BytesIO(result["data"])) as img:
        assert img.format == "WEBP"
    print("ok: unsupported format converted to webp")


def test_vlm_prepare_always_compresses() -> None:
    data = _make_image_bytes("png", (256, 256))
    passthrough = fetch_plugin._normalize_inbound_image_blocking(data, **_INBOUND)
    assert passthrough["converted"] is False

    payload = fetch_plugin._prepare_vlm_image_blocking(data, min_dimension=64, **_VLM)
    assert payload is not None
    assert payload["format"] == "webp"
    with Image.open(BytesIO(__import__("base64").b64decode(payload["base64"]))) as img:
        assert img.format == "WEBP"
    print("ok: VLM prepare always compresses via vlm pipeline")


def test_vlm_prepare_skips_small_icons() -> None:
    data = _make_image_bytes("png", (32, 32))
    payload = fetch_plugin._prepare_vlm_image_blocking(data, min_dimension=128, **_VLM)
    assert payload is None
    print("ok: VLM prepare skips icons below min_dimension")


def test_vlm_animated_keep_as_webp() -> None:
    data = _make_animated_gif_bytes((64, 64), frames=4)
    result = fetch_plugin._normalize_vlm_image_blocking(data, **_VLM)
    assert result["converted"] is True
    assert result["format"] == "webp"
    assert result["animation_preserved"] is True
    with Image.open(BytesIO(result["data"])) as img:
        assert img.format == "WEBP"
        assert getattr(img, "n_frames", 1) > 1
    print("ok: VLM animated gif kept as animated webp")


def test_vlm_animated_first_frame_policy() -> None:
    data = _make_animated_gif_bytes((64, 64), frames=4)
    result = fetch_plugin._normalize_vlm_image_blocking(data, **{**_VLM, "animated_policy": "first_frame"})
    assert result["animation_preserved"] is False
    with Image.open(BytesIO(result["data"])) as img:
        assert getattr(img, "n_frames", 1) == 1
    print("ok: VLM first_frame policy flattens animation")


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
        try:
            await fetch_plugin._resolve_public("127.0.0.1")
        except fetch_plugin.FetchUrlError:
            return
        raise AssertionError("内网地址未被拦截")

    asyncio.run(run())
    print("ok: SSRF guard blocks loopback")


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
        "<img src='/img/pic.png' alt='示意图'></body></html>"
    )
    markdown = fetch_plugin.FetchUrlPlugin._html_to_markdown_blocking(html, "https://example.com/base/")
    assert "evil" not in markdown
    assert "https://example.com/rel" in markdown
    assert "https://example.com/img/pic.png" in markdown
    assert "# 标题" in markdown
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


def test_api_image_describe_and_metadata_only() -> None:
    """API 默认图片路径：VLM 成功 → described；VLM 失败 → metadata_only；无 content_items。"""

    async def run() -> None:
        instance = fetch_plugin.create_plugin()
        instance.set_plugin_config(instance.build_default_config())
        instance._refresh_config()
        instance._alt_cache = fetch_plugin.AltTextCache(
            Path("/tmp/fetch-url-api-alt-cache-test.json"),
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
            Path("/tmp/fetch-url-api-alt-cache-test-2.json"),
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


def test_fetch_url_impl_respects_return_image_flag() -> None:
    async def run() -> None:
        instance = fetch_plugin.create_plugin()
        instance.set_plugin_config(instance.build_default_config())
        instance._refresh_config()
        instance._fetch_cache_enabled = False
        instance._alt_cache = fetch_plugin.AltTextCache(Path("/tmp/fetch-url-api-alt-cache-3.json"), 8)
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
    """DNS 重绑定：前两次回答公网地址，之后回答内网地址。"""
    answers = iter([[_PUBLIC], [_PUBLIC]])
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
        with authority.cert_pem.tempfile() as ca_path:
            old = os.environ.get("SSL_CERT_FILE")
            os.environ["SSL_CERT_FILE"] = ca_path
            try:
                async with _fake_net({"public.test": [_PUBLIC], "other.test": [_PUBLIC]}):
                    good = await _fetch(_direct_plugin(), f"https://public.test:{port}/")
                    assert good["success"] and "over tls" in good["content"], good["content"]
                    assert sni == ["public.test"], sni
                    assert hits[0][1]["host"] == f"public.test:{port}"

                    wrong = await _fetch(_direct_plugin(), f"https://other.test:{port}/")
                    assert not wrong["success"] and "CERTIFICATE_VERIFY_FAILED" in wrong["content"], wrong["content"]

                    hopped = await _fetch(_direct_plugin(), f"https://public.test:{port}/hop")
                    assert not hopped["success"] and "CERTIFICATE_VERIFY_FAILED" in hopped["content"], hopped["content"]
            finally:
                if old is None:
                    os.environ.pop("SSL_CERT_FILE", None)
                else:
                    os.environ["SSL_CERT_FILE"] = old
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
    """jina 失败后的本地抓取与探测共用同一个总时限。"""

    async def run() -> None:
        seen: list[str] = []

        async def on_client(reader, writer):
            head = (await reader.readuntil(b"\r\n\r\n")).decode("latin-1")
            seen.append(head.split(" ")[1])
            if len(seen) == 1:  # 探测：立即给出类型，交给 jina
                writer.write(
                    b"HTTP/1.1 200 OK\r\nContent-Type: text/html\r\nContent-Length: 20\r\n\r\n" + b"y" * 20
                )
                await writer.drain()
                writer.close()
            else:
                await _drip(writer)

        server = await asyncio.start_server(on_client, _PUBLIC, 0)
        port = server.sockets[0].getsockname()[1]
        jina, jina_port, _ = await _serve(_text("down", status=500))
        instance = _direct_plugin()
        instance._jina_enabled = True
        instance._timeout = 0.5
        with _patched("JINA_READER_BASE", f"http://jina.test:{jina_port}/"):
            async with _fake_net({"drip.test": [_PUBLIC], "jina.test": [_PUBLIC]}):
                result = await asyncio.wait_for(_fetch(instance, f"http://drip.test:{port}/"), 6)
        server.close()
        jina.close()
        assert len(seen) == 2 and not result["success"] and "超时" in result["content"], (seen, result["content"])

    asyncio.run(run())
    print("ok: the local fallback fetch is under the same total deadline")


def test_page_images_go_through_guard_and_deadline(tmp_dir: Path) -> None:
    """网页里给出的图片地址（HEAD 排序与下载）同样受内网拦截和总时限约束。"""

    async def run() -> None:
        inner, port, inner_hits = await _serve(_text("INTERNAL-SECRET"), host=_INTERNAL)

        async def on_client(reader, writer):
            await reader.readuntil(b"\r\n\r\n")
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
            f"![e](http://drip.test:{port}/e.png) ![f](http://drip.test:{port}/f.png)"
        )
        async with _fake_net(names):
            (body, described), _, elapsed = await _loop_gap(
                asyncio.wait_for(instance._apply_vlm_alt_text(markdown, "http://drip.test/"), 10)
            )
        inner.close()
        drip.close()
        assert not inner_hits, inner_hits
        assert described == 0 and body == markdown
        assert elapsed < 6, elapsed
        print(f"ok: page images are guarded and cut off after {elapsed:.1f}s")

    asyncio.run(run())


async def _loop_gap(coro) -> tuple[object, float, float]:
    """运行 coro，同时另一个协程每 10 ms 打点；返回 (结果, 最大打点间隔, 总耗时)。"""
    worst = [0.0]

    async def beat() -> None:
        last = time.monotonic()
        while True:
            await asyncio.sleep(0.01)
            now = time.monotonic()
            worst[0] = max(worst[0], now - last)
            last = now

    task = asyncio.create_task(beat())
    await asyncio.sleep(0.05)
    started = time.monotonic()
    result = await coro
    elapsed = time.monotonic() - started
    await asyncio.sleep(0.05)
    task.cancel()
    return result, worst[0], elapsed


def test_hostile_markdown_line_is_not_quadratic() -> None:
    async def run() -> None:
        instance = _direct_plugin()
        instance._llm_summarize = True

        async def fake_summarize(text: str, url: str, focus: str) -> str:
            return "摘要"

        instance._summarize = fake_summarize  # type: ignore[method-assign]
        for unit in ("![", "![](", '![](a "', "!", "![!", "![](x!"):
            document = unit * (40000 // len(unit))
            _, gap, elapsed = await _loop_gap(
                instance._build_text_result(
                    markdown=document, provider="jina", url="https://e.com", final_url="https://e.com",
                    start_char=0, end_char=-1, on_exceed="summarize", summary_focus="",
                )
            )
            assert elapsed < 1.0, f"{unit!r}: {elapsed:.2f}s"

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
            result, gap, elapsed = await _loop_gap(_fetch(_direct_plugin(), f"http://big.test:{port}/"))
        server.close()
        assert result["success"] and "大页面" in result["content"], result["content"][:200]
        assert gap < 1.0, f"事件循环被阻塞 {gap:.2f}s（总耗时 {elapsed:.2f}s）"
        print(f"ok: 1.5 MB page converted off the loop ({elapsed:.1f}s, longest loop stall {gap:.2f}s)")

    asyncio.run(run())


def test_text_download_has_its_own_limit() -> None:
    async def run() -> None:
        from pypdf import PdfWriter

        buffer = BytesIO()
        writer = PdfWriter()
        writer.add_blank_page(width=72, height=72)
        writer.write(buffer)

        def respond(path, headers):
            if path == "/doc.pdf":
                return 200, {"Content-Type": "application/pdf"}, buffer.getvalue()
            if path == "/bomb":  # 整个解压结果在第一个数据块里到达
                body = gzip.compress(b"a" * 50000)
                return 200, {"Content-Type": "text/plain", "Content-Encoding": "gzip"}, body
            return 200, {"Content-Type": "text/plain"}, b"a" * 50000

        server, port, _ = await _serve(respond)
        jina, jina_port, _ = await _serve(_text("j" * 50000))
        names = {"big.test": [_PUBLIC], "jina.test": [_PUBLIC]}
        with _patched("_MAX_TEXT_DOWNLOAD_SIZE", 200):
            async with _fake_net(names):
                for path in ("/plain", "/bomb"):
                    out = await _fetch(_direct_plugin(), f"http://big.test:{port}{path}")
                    assert not out["success"] and "超过下载大小上限" in out["content"], out["content"][:200]
                # PDF 不受文本上限约束（仍用 fetch.max_download_size）
                out = await _fetch(_direct_plugin(), f"http://big.test:{port}/doc.pdf")
                assert "未能从 PDF 提取到文本" in out["content"], out["content"]
                # jina 返回的正文同样受限，超过则回退本地抓取
                instance = _direct_plugin()
                instance._jina_enabled = True
                with _patched("JINA_READER_BASE", f"http://jina.test:{jina_port}/"):
                    out = await _fetch(instance, f"http://big.test:{port}/plain")
                assert not out["success"] and "页面超过下载大小上限" in out["content"], out["content"][:200]
        server.close()
        jina.close()

    asyncio.run(run())
    print("ok: text downloads have their own size limit")


def test_pathological_html_converts_in_bounded_time() -> None:
    convert = fetch_plugin.FetchUrlPlugin._html_to_markdown_blocking
    normal = convert(
        "<ol start='3'><li>a</li><li>b</li></ol>"
        "<table><thead><tr><th>h</th></tr></thead><tbody><tr><td colspan='2'>v</td></tr></tbody></table>",
        "http://x/",
    )
    assert "3. a" in normal and "4. b" in normal and "| h |\n| --- |" in normal and "| v |" in normal, normal

    pages = {
        "ordered list": ("<ol>" + "<li>x</li>" * 10000 + "</ol>", 10000),
        "rows in thead": ("<table><thead>" + "<tr><td>x</td></tr>" * 4000 + "</thead></table>", 4000),
        "many tbodies": ("<table>" + "<tbody><tr><td>x</td></tr></tbody>" * 4000 + "</table>", 4000),
        "nested quotes": ("<blockquote>" * 150 + "<p>x</p>" * 20000, 20000),
        "too deep to recurse": ("<div>" * 3000 + "x", 1),
    }
    with _patched("_MARKDOWNIFY_DEADLINE_S", 1.0):
        for name, (page, count) in pages.items():
            started = time.monotonic()
            out = convert(page, "http://x/")
            elapsed = time.monotonic() - started
            assert out.count("x") == count, (name, out.count("x"))
            assert elapsed < 5, f"{name}: {elapsed:.1f}s"

    out = convert("<table><tr>" + "<td colspan=1000>x</td>" * 10000 + "</tr></table>", "http://x/")
    assert out.count("x") == 10000 and len(out) < 1_000_000, len(out)
    print("ok: pathological HTML converts in bounded time and keeps its text")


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


def test_growing_gif_canvas_is_counted() -> None:
    gif = _gif_with_growing_canvas((16, 16), (200, 200), 3)
    with Image.open(BytesIO(gif)) as image:
        assert image.size == (16, 16) and image.n_frames == 4 and image.size == (16, 16)
        image.seek(1)
        assert image.size == (200, 200)
    with _patched("_MAX_DECODE_PIXELS", 64 * 64 * 3):  # 按首帧算 4 帧只有 1024 像素
        out = fetch_plugin._normalize_vlm_image_blocking(gif, **_VLM)
        assert out["animation_preserved"] is False and out["width"] == 16, (out["animation_preserved"], out["width"])
        out = fetch_plugin._normalize_inbound_image_blocking(gif, **{**_INBOUND, "acceptable_formats": {"png"}})
        assert out["animation_preserved"] is False and out["width"] == 16, (out["animation_preserved"], out["width"])
    print("ok: frames that enlarge the GIF canvas count against the pixel budget")


def test_image_pixel_budget() -> None:
    gif = _make_animated_gif_bytes((64, 64), frames=4)
    to_webp = {**_INBOUND, "acceptable_formats": {"png"}}
    with _patched("_MAX_DECODE_PIXELS", 64 * 64 * 3):
        out = fetch_plugin._normalize_inbound_image_blocking(gif, **to_webp)
        assert out["animation_preserved"] is False and out["width"] == 64, out["animation_preserved"]
        with Image.open(BytesIO(out["data"])) as image:
            assert getattr(image, "n_frames", 1) == 1
        out = fetch_plugin._normalize_vlm_image_blocking(gif, **_VLM)
        assert out["animation_preserved"] is False
        # 原样回传不解码其余帧，动图保持原样
        out = fetch_plugin._normalize_inbound_image_blocking(gif, **_INBOUND)
        assert out["data"] == gif and out["animation_preserved"] is True

        big = _make_image_bytes("png", (200, 200))
        try:
            fetch_plugin._normalize_inbound_image_blocking(big, **_INBOUND)
        except fetch_plugin.FetchUrlError as exc:
            assert "像素" in str(exc)
        else:
            raise AssertionError("超过像素预算的单帧图应被拒绝")
        assert fetch_plugin._prepare_vlm_image_blocking(big, min_dimension=1, **_VLM) is None

        # 多页 TIFF 各页尺寸不同：按逐页总和计算
        pages = [Image.new("RGB", (8, 8)), Image.new("RGB", (64, 64)), Image.new("RGB", (64, 64)),
                 Image.new("RGB", (64, 64))]
        buffer = BytesIO()
        pages[0].save(buffer, format="TIFF", save_all=True, append_images=pages[1:])
        out = fetch_plugin._normalize_inbound_image_blocking(buffer.getvalue(), **_INBOUND)
        assert out["animation_preserved"] is False and out["width"] == 8

    out = fetch_plugin._normalize_inbound_image_blocking(gif, **to_webp)
    assert out["animation_preserved"] is True
    print("ok: images are judged by width x height x frames before decoding")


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


def main() -> None:
    import tempfile

    test_get_components_planner_visibility()
    test_api_fetch_url_component_registered()
    test_lrs_procedure_provider_apis_registered()
    test_fetch_url_entries_wire_image_defaults()
    test_api_image_describe_and_metadata_only()
    test_fetch_url_impl_respects_return_image_flag()
    test_resolve_llm_route_prefers_task_names()
    test_resolve_llm_route_uses_model_name_when_not_a_task()
    test_resolve_llm_route_listing_unavailable_falls_back_to_task()
    test_llm_generate_uses_task_name_not_model()
    test_llm_generate_uses_model_name_for_concrete_model()
    test_llm_generate_listing_failure_keeps_task_name()
    test_plugin_importable()
    test_normalize_omits_none_for_toml_persist()
    test_webui_blank_optional_scalars_normalize()
    test_resolve_effective_defaults()
    test_fetch_result_cache_ttl()
    test_json_format_and_metadata()
    test_html_metadata_extraction()
    test_pdf_to_markdown_blocking_blank_pdf()
    test_config_migration_from_1_2_0()
    test_config_migration_alt_text_image_renames()
    test_config_migration_max_images_default_off()
    test_inbound_passthrough_acceptable_format()
    test_inbound_preprocess_oversized_dimension()
    test_inbound_preprocess_oversized_acceptable_format()
    test_inbound_format_conversion()
    test_vlm_prepare_always_compresses()
    test_vlm_prepare_skips_small_icons()
    test_vlm_animated_keep_as_webp()
    test_vlm_animated_first_frame_policy()
    test_alt_text_regex_and_sanitize()
    with tempfile.TemporaryDirectory(dir=str(PLUGIN_DIR)) as tmp:
        test_alt_text_cache_persistence(Path(tmp))
    with tempfile.TemporaryDirectory() as tmp:
        test_shipped_config_template_copied_only_when_missing(Path(tmp))
    test_private_address_detection()
    test_ssrf_guard()
    test_cookie_matching()
    test_html_to_markdown()
    test_windowing_semantics()
    test_ssrf_idna_name_checked_is_name_connected()
    test_ssrf_dns_answer_changes_between_lookups()
    test_ssrf_carrier_grade_nat_refused()
    test_ssrf_any_private_answer_refused()
    test_ssrf_redirect_to_internal_refused()
    test_ssrf_ipv6_forms()
    test_tls_certificate_checked_against_name()
    test_public_fetch_through_guard()
    test_ipv4_tried_before_ipv6()
    test_cached_private_page_not_served_after_guard_turned_on()
    test_slow_drip_hits_total_deadline()
    test_fallback_fetch_shares_the_deadline()
    with tempfile.TemporaryDirectory() as tmp:
        test_page_images_go_through_guard_and_deadline(Path(tmp))
    test_hostile_markdown_line_is_not_quadratic()
    test_window_cut_before_search()
    test_big_html_page_does_not_block_loop()
    test_text_download_has_its_own_limit()
    test_pathological_html_converts_in_bounded_time()
    test_fetch_cache_byte_limit()
    test_growing_gif_canvas_is_counted()
    test_image_pixel_budget()
    test_truncation_keeps_metadata_lines()
    test_jina_tried_when_direct_probe_fails()
    test_charset_from_page_when_header_has_none()
    print("\n全部冒烟测试通过")


if __name__ == "__main__":
    main()
