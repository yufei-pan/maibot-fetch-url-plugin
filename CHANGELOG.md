# Changelog

本文件记录 maibot-fetch-url-plugin 的版本变更。

格式基于 [Keep a Changelog](https://keepachangelog.com/zh-CN/)，
版本号遵循 [Semantic Versioning](https://semver.org/lang/zh-CN/)。

## [Unreleased]

## [0.4.5] - 2026-12-25

### 安全

- 修复内网拦截可被绕过：检查的地址现在就是实际连接的地址。此前检查与连接各解析一次域名，DNS 回答在两次之间改变，或域名含 `ß` 等字符（两次解析用的是不同的名字）时，请求可以到达内网。现在每一跳只解析一次、直接连接核验过的地址，证书仍按域名校验
- 内网拦截现在包含运营商级 NAT 段 `100.64.0.0/10`（Tailscale、部分云的元数据地址在此段）及站点本地地址；IPv4 映射 / 6to4 / NAT64 形式按内嵌的 IPv4 判断
- 下载来的网页、PDF 与图片改在单独的子进程里解析，时间与内存由操作系统限制，同时最多两个。此前几百 KB 的恶意网页、PDF 或图片就能占满内存或让所有插件一起卡住
- 下载时不再被压缩内容撑大：拒绝套了多层压缩的响应，丢弃重定向自带的正文
- 标题、摘要、发布时间、内容类型与网址进入回复前截断，网页不能再用几百万字的标题撑大回复
- 网址里的反斜杠按浏览器的规则当作斜杠：`http://甲\@乙/` 不会再把为乙配置的 Cookie 交给 jina

### 修复

- 一次直接抓取有总时限（默认 30 秒），jina 请求同样（`jina.timeout`）：逐字节慢发的服务器不再让调用一直挂着
- 转换超过 15 秒时给出次一等的结果并附一句说明：网页给纯文本，PDF 给已读完的页，动图给首帧。一个写错的链接或表格不再让整页失败
- 抓取缓存按总字节数（128 MB）封顶，写入时丢弃过期条目
- 超长内容截断时提示行不再覆盖标题等页面信息
- 响应头没有 charset 时按页面声明解码（GBK 页面不再乱码），未知的 charset 名不再导致抓取失败

### 变更

- 网页 / 文本 / jina 返回正文超过 **4 MB** 时只取开头并说明（图片与 PDF 仍用 `fetch.max_download_size`，默认 64 MB）
- 内容被截短或没能完整转换时，返回内容多一行「注意：……」，`metadata` 多一个 `note`
- 开启 jina 时，直接访问目标失败（HTTP 错误、超时、连接失败）也会改用 jina 抓取，结果不进缓存；被内网拦截的地址不会交给 jina，图片下载超时直接报告
- manifest 兼容上限：宿主 `max_version` 1.3.99 → **1.5.99**，SDK `max_version` 2.14.99 → **2.24.99**。插件测试在 SDK 2.24.0 上通过；宿主 1.5.0 的接口按源码核对，尚未实机运行

## [0.4.4] - 2026-10-16

### 修复

- 运行期 `config.toml` 不再入库：带注释的模板改名为 `config.default.toml`，`config.toml` 加入 `.gitignore`，`create_plugin` 在缺少 `config.toml` 时从模板复制一份（已有配置绝不覆盖）。此前 Host/WebUI 改写配置后会与仓库里的 `config.toml` 冲突（Mai-with-u/plugin-repo#809）。经插件市场更新的用户配置会被 Host 保留；用 `git` 安装且改过 `config.toml` 的用户，拉取前请先备份该文件

### 变更

- manifest 兼容上限改为实际验证过的范围：宿主 `max_version` 1.99.99 → **1.3.99**，SDK `max_version` 2.99.99 → **2.14.99**（宿主 1.3.8 + SDK 2.12.0 上实际运行，SDK 2.14.0 上测试通过）。插件仓库审核不再接受「永远兼容」式的上限（Mai-with-u/plugin-repo#809）

## [0.4.3] - 2026-10-14

### 变更

- 宿主最低版本升至 **1.2.5**：网页总结的 LLM 调用按 `task_name` / `model_name` 路由，宿主 1.2.5 才在公开 LLM 能力中区分二者；更早的宿主会忽略 `task_name`、把 `model_name` 当任务名解析，导致调用落到错误的任务。SDK 仍为 **≥2.8.1**

## [0.4.2] - 2026-10-06

### 修复

- `fetch_url` 工具、公开 API 与 LRS `invoke_procedure` 声明 Host RPC 超时（默认 195 秒）。未声明时 Host 对 `plugin.invoke_tool` 只等 60 秒；jina 超时回退后再做 LLM 总结会被掐成 `[E_TIMEOUT]`

## [0.4.1] - 2026-09-20

### 修复

- 总结与 VLM 描述的 LLM 调用改为按 Host 任务名走 `task_name`，具体模型走 `model_name`。SDK 2.8.1 会默认附带 `task_name="utils"`，若再把 `utils`/`planner` 放进 `model`，Host 会当成具体模型名并报「未找到名为 … 的模型」

## [0.4.0] - 2026-08-06

### 新增

- 可选 LRS Procedure provider：公开 `@API describe_procedures@1`（`lunagentic_extension=procedures`）与 `@API invoke_procedure@1`
- Procedure ID `fetch_url.fetch`：复用现有抓取管线；LRS 调用固定 `return_image=false`（只返回文字描述，不回传图片 binary）
- 提供方配置、Jina/VLM 密钥仍完全由本插件管理；不把 LRS 写成硬依赖

### 保持

- 原有 `@Tool fetch_url` 与公开 `@API fetch_url@1` 行为与参数兼容

## [0.3.0] - 2026-08-01

### 新增

- 公开 `@API fetch_url`（`com.0-hz.fetch-url.fetch_url`）：参数对齐工具，供其他插件调用
- API 图片默认 `return_image=false`：经 alt_text/VLM 返回文字描述；VLM 不可用或失败时返回 metadata-only；`return_image=true` 时与工具相同回传图片

## [0.2.9] - 2026-07-20

### 新增

- `[llm] rpc_timeout_ms`：本插件所有 `llm.generate`（内容总结与 VLM 图片描述）的 cap.call RPC 超时（毫秒），默认 120000（120 秒）；`config_version` 升至 1.9.0

## [0.2.8] - 2026-07-12

### 变更

- `alt_text.max_images` 默认改为 `0`（关闭自动 VLM alt，缩短单次工具调用耗时；`config_version` 1.8.0）
- 网页 Markdown 中每张图片的 alt 追加提示：`You can call fetch_url again to obtain this image.`

## [0.2.7] - 2026-07-11

### 修复

- 持久化配置前去除 `None`；WebUI 清空可选字段时按默认值处理

## [0.2.6] - 2026-07-10

### 变更

- 默认 summarize prompt 以具名 AI 生命体的「网页抓取」模块自居，并标注性格与表达风格

## [0.2.5] - 2026-06-14

### 新增

- 内存抓取缓存（30 分钟 TTL，128 条）
- 返回页面元数据与格式化 JSON 响应
- jina 不可用时回退到本地 `pypdf` 解析 PDF

## [0.2.4] - 2026-06-14

### 修复

- Content-Type 缺失时读取足够字节以识别 RIFF/WEBP
- VLM alt 替换仅在截断 / 摘要决策之后应用，保证 `returned_range` 与原始 markdown 偏移一致

## [0.2.3] - 2026-06-13

### 变更

- 未设置的配置字段跟随代码默认值；从 1.5.0 迁移时保留用户自定义（`config_version` 1.6.0）

## [0.2.2] - 2026-06-13

### 修复

- 将配置迁移内联进 `plugin.py`（Host 仅通过 importlib 加载该文件，独立迁移模块运行时不可导入）

## [0.2.1] - 2026-06-13

### 修复

- 拆分入站直抓与 VLM 图片路径：可接受格式且在尺寸限制内时直通，避免 v0.2.0 过度压缩
- 增加配置升级迁移

## [0.2.0] - 2026-06-13

### 变更

- 多遍图片压缩改为基于探测的单遍质量 / 缩放估算，降低 CPU
- 增加动图策略（`keep_animated` / `skip` / `first_frame`）

## [0.1.0] - 2026-06-11

### 新增

- 首次发布：`fetch_url` 工具
- 添加 MIT LICENSE；默认 `max_content_length` 提至 8192
