# MaiBot 网页抓取插件 (Fetch URL)

为麦麦提供 `fetch_url` 工具：抓取任意 URL 并智能分流处理。

- **网页 / PDF** → 优先通过 [jina.ai Reader](https://jina.ai/reader/) 转为 Markdown（PDF 也支持）；jina 失败或关闭时回退到本地抓取 + markdownify，PDF 另支持 pypdf 本地提取文本
- **图片** → 下载后按配置自动转码 / 压缩，直接以图像形式回传给麦麦观察
- **抓取缓存** → 原始抓取结果内存缓存（默认 30 分钟 TTL、128 条上限），分页 / 总结在缓存命中后仍按参数执行
- **JSON API** → `application/json` 响应自动格式化为 Markdown 代码块
- **页面元信息** → 返回标题、摘要、发布时间、最终 URL 等
- **超长内容** → 默认调用 LLM（注入麦麦人设）总结，或按需截断；支持 `start_char` / `end_char` 分页读取原文
- **网页图片** → 自动用 VLM 为页面中最大的几张图片生成中文描述并替换 alt 文本，描述结果持久缓存

## 功能特性

### 内容类型自动判定

对目标 URL 发起流式请求，根据响应头 `Content-Type`（辅以魔数嗅探）判定内容类型：


| 类型        | 处理方式                                      |
| --------- | ----------------------------------------- |
| `image/`* | 下载 → 校验 → 可接受格式原样回传 / 不支持格式转码 → 以 `content_items` 回传 |
| PDF       | jina Reader 转 Markdown；jina 不可用时回退 pypdf 本地提取文本      |
| HTML / 文本 | jina Reader（默认）或本地 markdownify            |

开启 jina 时，直接访问目标失败（HTTP 错误、超时、连接失败）也会改用 jina 抓取，这样得到的结果不进缓存；被内网拦截的地址不会交给 jina。已经知道是图片、但下载没完成的，直接报告下载失败。

### 内网拦截

每一跳（含重定向与网页内嵌图）只解析一次域名，全部结果须为公网地址，并直接连接核验过的地址，证书仍按域名校验。同一域名有多个地址时逐个尝试，IPv4 在前。

经代理（`fetch.proxy`、环境变量 `HTTP(S)_PROXY` / `ALL_PROXY`，或没设这些变量时 Windows / macOS 的系统代理）时，域名由代理自己解析：这里只能在发出前按本机解析结果检查一次，代理实际连到哪里由代理决定。

是不是外网只按地址本身判断：自己机器或同一网络里的公网地址不拦（常见的是 IPv6；公网 IPv4 直接配在网卡上的云主机、VPS 也算）。这两点详见 [已知问题](docs/limitations.md)。

### 恶意内容与上限

网址谁都能发，内容由网页的主人决定。下载来的网页、PDF 与图片不在插件进程里解析：每次转换启动一个子进程（`convert_child.py`，约 0.1 秒），由操作系统限制它的时间和内存，全插件同时最多两个。怪内容在转换时最多让这一次抓取失败，不影响机器人和其他插件。下载与解压在插件进程里：gzip / deflate 一次只解一小段，每收到一块都让别的事先做。

碰到上限时尽量给出有用的结果。正文只取了开头、只读到部分页、只给了纯文本或回传的动图只取了首帧时，返回内容里有一行「注意：……」，API 的 `metadata.note` 是同一句。

| 上限 | 数值 | 超过时 |
| --- | --- | --- |
| 网页 / 文本 / jina 正文 | 4 MB | 只取开头 |
| 图片、PDF | `fetch.max_download_size`（默认 64 MB） | 报错 |
| 一次直接抓取（含重定向与整个正文） | `fetch.timeout` 的 2 倍，最多 45 秒（默认 30 秒） | 报错（大图片、大 PDF 在慢网络上下载不完也是）；开启 jina 且不是图片时改用 jina |
| jina | `jina.timeout`（默认 30 秒，整次请求） | 改用本地抓取 |
| 转换 | 15 秒 | 网页给纯文本，PDF 给已读完的页，动图给首帧 |
| 转换后的正文 | 约 419 万字符 | 只取开头 |
| 转换子进程 | 30 秒 CPU、1.5 GB 内存、连排队 45 秒 | 报错「页面 / 图片转换超出上限」；时间主要花在排队上则报排队超时 |
| 标题、摘要、发布时间、内容类型 / 网址 | 300 / 2000 字符 | 截断（前者还把换行与连续空白并成一个空格） |
| 抓取缓存 | 128 MB | 淘汰最久未用的 |

- 普通内容离上限很远：1 MB 的文章转换约 1 秒，1.08 亿像素的手机照片约 3 秒。
- 只向服务器要 gzip 与 deflate；套了两层压缩的响应与 br、zstd 会被拒绝，重定向自带的正文直接丢弃。
- 转换子进程的内存上限只在 Linux 上有效：macOS 不支持它（CPU 上限仍有效），Windows 两项都没有，只受 15 秒与 45 秒两个时限约束。

### 直接抓取图片（入站 content_items）

- 格式在 `acceptable_formats` 内 **且** 体积 ≤ `max_image_size`（默认 16 MB）**且** 最长边 ≤ `max_dimension`（默认 4096 px）→ 原样回传
- 超过 `max_image_size` 或 `max_dimension` → **无论格式** 均按 `convert_format`（默认 webp）、`quality_start` 预处理编码，以 `max_image_size` 为体积目标，并预缩到 `max_dimension`
- 不支持格式（如 BMP）→ 同上，始终预处理编码
- 只认 JPEG、PNG、GIF、WEBP、BMP、TIFF、AVIF（要 Pillow 带 AVIF）与 ICO；别的格式（如 EPS、PSD、JPEG 2000）按“不是图片”报错
- 重新编码时按相机方向转正。带第二张图的 JPEG（MPO，很多手机这样拍）当静态 JPEG；第二帧就读不出来的图当静态图，不加说明：不用转换时原样回传，转换时只用首帧

### VLM alt 图片压缩（`[alt_text.image]`，仅网页内嵌图送 VLM 描述）

- 始终经体积估算单次压缩管道转码（默认 WebP、目标 1 MB、最长边 2048 px）
- 动图由 `animated_policy`（默认 `keep_animated`）控制

### 超长内容窗口与总结

- 文档超过 `max_content_length`（默认 8192 字符）时：
  - `llm_summarize = true`（默认）→ 调用 LLM 总结，提示词注入麦麦的昵称 / 人格 / 表达风格
  - 关闭总结或工具调用时指定 `on_exceed=truncate` → 截断返回原文
- 麦麦可通过 `start_char` / `end_char` 指定窗口分段读取未删改原文；自定义窗口若仍超限，则只总结该窗口
- 返回结果始终标注文档总长、本次窗口范围以及内容被总结 / 截断的事实

### VLM 图片描述（alt 文本替换）

替换优先级：**VLM 描述 > jina 生成的 alt（需配置 `jina.api_key` 且开启 `with_generated_alt`）> 网页原始 alt**。

- `max_images` 默认 **0**，即关闭。打开后取正文里前 50 个写法不同的 http(s) 图片链接，按 HEAD `Content-Length` 排序优先描述**最大**的几张（跳过最短边小于 `min_dimension` 的图标 / Logo）。同一张图多次出现时只在第一处写描述
- 关闭 VLM 时仍保留 jina / 原始 alt，并为前 50 张图的 alt 追加提示：`You can call fetch_url again to obtain this image.`（可再调 `fetch_url` 拉取原图）
- 送入 VLM 前**始终**经体积估算单次压缩管道转码（由独立的 `[alt_text.image]` 配置，默认 WebP、目标 1 MB、最长边 2048 px）
- 描述结果以图片内容 sha256 为键持久缓存在 `data/alt_text_cache.json`（LRU，默认 1024 条），重复抓取不再消耗 VLM 调用
- VLM 任务未配置时自动跳过，保留 jina / 原始 alt
- 直接抓取的单张图片无需此机制——MaiBot 主程序会自动为工具回传的图片生成并缓存描述

## 安装

1. 将本插件目录放入 MaiBot 的 `plugins/` 目录：
  ```bash
   cd <MaiBot 根目录>/plugins
   git clone https://github.com/yufei-pan/maibot-fetch-url-plugin.git
  ```
2. 重启 MaiBot（依赖 `httpx`、`markdownify`、`beautifulsoup4`、`pillow`、`pypdf` 会按 `_manifest.json` 声明自动安装）
3. 在 WebUI 插件管理中确认插件已加载并启用

## 配置

完整配置项见 [config.default.toml](config.default.toml)（首次加载时复制为运行期 `config.toml`，后者不入库），均可在 WebUI 中编辑。常用项：


| 配置项                                      | 默认值               | 说明                             |
| ---------------------------------------- | ----------------- | ------------------------------ |
| `plugin.always_visible_for_planner`      | false             | 让 `fetch_url` 始终对 Planner 可见（无需 `tool_search`）；**修改后需重新加载插件** |
| `fetch.timeout`                          | 15                | 直接抓取单次读写超时（秒）；总时限为 2 倍、最多 45 秒 |
| `fetch.user_agent`                       | Chrome 风格 UA    | 抓取时使用的 User-Agent              |
| `fetch.proxy`                            | （空）               | 代理地址，如 `http://127.0.0.1:7890` |
| `fetch.cookies` / `fetch.domain_cookies` | （空）               | 全局 / 按域名 Cookie                |
| `fetch.allow_private_networks`           | false             | 是否允许抓取内网地址（SSRF 防护）            |
| `jina.enabled`                           | true              | 优先使用 jina Reader               |
| `jina.api_key`                           | （空）               | jina API Key（可选，不填有频率限制）       |
| `jina.timeout`                           | 30                | jina 整次请求的时限（秒），超时回退本地抓取      |
| `jina.engine`                            | browser           | jina 渲染引擎（质量最好）                |
| `image.acceptable_formats`               | jpeg/png/gif/webp | 可原样回传的格式（须同时 ≤ max_image_size）   |
| `image.convert_format`                   | webp              | 预处理编码目标格式                         |
| `image.max_image_size`                   | 16 MB             | 原样回传上限；超过则一律预处理并以之为压缩目标       |
| `image.max_dimension`                    | 4096              | 原样回传最长边上限；超过则预处理并预缩到该尺寸         |
| `content.max_content_length`             | 8192              | 单次返回文本上限（字符）                   |
| `content.llm_summarize`                  | true              | 超长内容是否 LLM 总结                  |
| `llm.model`                              | planner           | 总结用的模型**任务名**（非原始模型 ID）        |
| `llm.rpc_timeout_ms`                     | 120000            | 总结 / VLM `llm.generate` 的 cap.call RPC 超时（毫秒） |
| `alt_text.max_images`                    | 0                 | 每次抓取最多 VLM 描述的图片数（0 关闭，默认关闭） |
| `alt_text.cache_size`                    | 1024              | 持久描述缓存条目上限                     |
| `alt_text.image.convert_format`          | webp              | VLM 输入转码目标格式                     |
| `alt_text.image.target_image_size`       | 1 MB              | 体积估算目标（始终走估算算法）                |
| `alt_text.image.max_dimension`           | 2048              | VLM 输入最长边上限                       |
| `alt_text.image.max_quality`             | 80                | webp/jpeg 最高质量                       |
| `alt_text.image.min_quality`             | 10                | webp/jpeg 最低质量                       |
| `alt_text.image.animated_policy`         | keep_animated     | VLM 动图策略                           |
| `cache.enabled`                          | true              | 是否缓存抓取原始结果                     |
| `cache.ttl_seconds`                      | 1800              | 抓取缓存 TTL（秒）                      |
| `cache.max_entries`                      | 128               | 抓取缓存条目上限                         |

`fetch_url` 向 Host 声明的整次调用超时是 jina 超时 + 本地抓取超时 + 上述 LLM 超时 + 30 秒余量（默认 195 秒）。Host 对未声明超时的工具只等 60 秒。

> **安全提醒**：`fetch.cookies`、`fetch.domain_cookies`、`jina.api_key` 属于敏感信息，请勿提交到版本库。
> 另外 jina 在转发 Cookie（`X-Set-Cookie`）时会绕过其缓存，请求可能稍慢。

### Planner 常显（可选）

默认情况下 `fetch_url` 在 **deferred** 工具池里，麦麦需要先通过 `tool_search` 发现它才能调用。若希望 Planner 每轮都能直接看到并调用 `fetch_url`，在配置中开启：

```toml
[plugin]
always_visible_for_planner = true
```

开启后等同于声明 `core_tool=True`。请谨慎使用——常显工具会增加 Planner 的选择成本。修改此项后，需要在 WebUI 中**禁用并重新启用插件**（或重启 MaiBot）才能生效；仅保存配置不会更新已注册的工具元数据。

## 工具用法（麦麦视角）

```text
fetch_url(url, start_char=0, end_char=-1, on_exceed="summarize", summary_focus="")
```

- 抓取整页：`fetch_url(url="https://example.com/article")`
- 内容太长被总结后，分页读原文：`fetch_url(url=..., start_char=0, end_char=7000)`，下一页 `start_char=7000`
- 强制要原文不要摘要：`fetch_url(url=..., on_exceed="truncate")`
- 定向总结：`fetch_url(url=..., summary_focus="价格和发布时间")`
- 抓图片：`fetch_url(url="https://example.com/photo.png")` → 图片直接出现在上下文中

## 插件间 API（其他插件调用）

本插件暴露公开 API `fetch_url`（完整名：`com.0-hz.fetch-url.fetch_url`）。

```python
result = await self.ctx.api.call(
    "com.0-hz.fetch-url.fetch_url",
    url="https://example.com/page",
    start_char=0,
    end_char=-1,
    on_exceed="summarize",
    summary_focus="",
    return_image=False,
)
# SDK 已解包 Host 的 {success, result}，result 即 API 处理函数返回的字典
```

参数与工具大体一致，额外：

| 参数 | 默认 | 说明 |
|------|------|------|
| `return_image` | `false` | 仅 API。`false`：图片走 VLM/alt_text 文字描述（失败则 metadata-only）；`true`：与工具相同，经 `content_items` 回传图片字节 |

API **不会**向 Maisaka 上下文追加内容；调用方只使用返回值。SDK 成功调用时直接返回处理函数字典，形如
`{success, content, ...}`，无需再读取 `result["result"]`。失败有两种形态：

- Host 级调用失败可能返回 `{success: False, error: ...}`，不含 `content`；
- 抓取处理函数的软失败返回 `{success: False, content: "抓取失败：…"}`。

下载或转换碰到上限（只取了开头、只读到部分页、只给了纯文本、回传的动图只取了首帧）时，`metadata.note` 里有一句说明。窗口超过 `max_content_length` 而被截断或总结的情况看 `processed`，不写 `note`。

API 对单张图片的文字描述会调用 VLM，不受 `alt_text.max_images` 限制；该配置只控制网页内嵌图片的 alt 文本替换数量。

## Lunagentic Research Swarm（可选集成）

本插件是 [麦麦深度调查组（LRS）](https://github.com/yufei-pan/maibot-lunagentic-research-swarm) 的**推荐**网页全文抓取 Procedure 提供方，**不是**硬依赖：

- 同时安装并启用两个插件后，LRS 会扫描带 `lunagentic_extension=procedures` 的公开 API，自动发现本插件的 `describe_procedures@1` / `invoke_procedure@1`。
- **不需要**在 LRS 配置中复制 Jina key、Cookie、代理等；密钥与抓取策略仍完全由本插件 `config.toml` 管理。
- Procedure ID：`fetch_url.fetch`。参数与工具对齐：`url`（必填）、`start_char` / `end_char`、`on_exceed`（`summarize`|`truncate`）、`summary_focus`。
- LRS 调用固定 `return_image=false`：图片只返回文字描述/元数据，不把 base64 图片塞进 Procedure payload；普通 MaiBot `fetch_url` Tool 仍可按原样回传图片。
- 结果带 provenance metadata（请求 URL / 最终 URL / provider / cached），**不**承诺对网页内容真实性背书。
- 卸载或禁用本插件后，LRS 本身继续运行；对新调用返回结构化 `procedure_unavailable`，`/swarm health` 可显示缺少推荐集成。

## 测试

```bash
# 离线冒烟测试（不需要 MaiBot Host；网络测试只用本机 127.0.0.1 / 127.0.0.2，需要 Linux；约 1 分钟）
# TLS 测试另需 trustme，未安装时跳过
cd maibot-fetch-url-plugin
PYTHONPATH=<maibot-plugin-sdk 路径> python tests/smoke_test.py
```

本地加载测试：将插件放入 `MaiBot/plugins/` 后启动 MaiBot，观察日志中的
`fetch_url 插件已加载`；随后在聊天中让麦麦抓取一个网页 / 图片 / PDF 验证各路径。

## 常见问题

- **抓取内网地址被拦截**：默认开启 SSRF 防护，确有需要时打开 `fetch.allow_private_networks`
- **返回的是纯文本，没有链接和格式**：页面太大或结构异常，15 秒内没能转成 Markdown，见「恶意内容与上限」
- **提示「转换子进程没有就绪」**：括号里是原因，多半是缺少某个依赖
- **PDF 抓取失败**：优先确认 `jina.enabled = true` 且 jina 可达；jina 不可用时插件会尝试 pypdf 本地提取（扫描件 / 图片型 PDF 仍可能需要 jina）
- **图片描述没有生效**：确认 Host 已配置 `vlm` 模型任务（与麦麦收图识别共用），且 `alt_text.max_images > 0`
- **总结质量不佳**：可调整 `llm.model`（如换成 `replyer`）或自定义 `llm.summarize_prompt_template`
- **需要登录的页面**：在 `fetch.domain_cookies` 中为对应域名配置 Cookie

## License

MIT