# 208 · Responses 增量传输证据索引

## 用途与范围

[已确认需求](requirement.md) · [技术方案](design.md) · [百次回放匿名数据](artifacts/media-replay.csv) · [原始问题的统计口径](../206-computer-use-tools/spike.md#日常请求与工具图片重传)

本页区分 2026-12-20 的真实会话观察、隔离代理实验、产品入口回放和真实上游验证。E-001 至 E-012 记录实施前的依据。E-016、E-018 记录 12 月 24 日修正前后的真实推理，E-017 记录两次之间的受控复现。

## 当前综合判断

明日方舟样本中，历史工具图占 AF 请求体约 91.56%。在本机 CPA 的受控实验里，客户端只发新增项仍可能由代理补回历史。两端都支持续接时，代理能把新增项单独送达模拟上游。需分别观察两段传输，同时验证完整上下文是否可以还原。

首次元数据修正只验证了 AF 到 CPA。12 月 25 日的[真实双段测量](#真实双段测量)确认，CPA 默认用 HTTP 转发时会补回旧图。凭据启用上游 WebSocket 且 AF 识别计时通知后，追问每轮 AF 发 376 字节，CPA 发 571 字节。空闲 75 秒后仍能沿用同一连接。省去重复图片不保证整轮更快。

## 证据账本

| ID | 日期 | 类型与主张 | 依据与边界 | 置信度 | 状态 |
| --- | --- | --- | --- | --- | --- |
| E-001 | 12-20 | 真实观察 · 旧图随历史重复上传 | [206 E-036、E-037](../206-computer-use-tools/evidence-index.md)。100 次 AF 请求中 72 个工具图项累计出现 1,765 次。没有逐包测量公网流量。 | confirmed | active |
| E-002 | 12-20 | 受控实验 · 两段传输都影响重传 | [传输组合](#传输组合)及 [CPA 选路](https://github.com/router-for-me/CLIProxyAPI/blob/7fac6b15bcfe5ea55c18c9eaec8e5b7e6457d974/internal/runtime/executor/codex_websockets_executor.go#L78-L147)。仅覆盖本机版本和模拟服务。 | confirmed | active |
| E-003 | 12-20 | 受控实验 · 重连或改写后可恢复 | [多图和失效](#多图和失效)。AF 真实构造与解析，临时程序管理续接，未覆盖完整会话调度。 | confirmed | active |
| E-004 | 12-20 | 受控实验 · 完成后空闲失效 | [五分钟实测](#多图和失效)、[定时常量](https://github.com/router-for-me/CLIProxyAPI/blob/v7.2.155/internal/runtime/executor/codex_websockets_connection.go#L23-L29)及[同类报告](https://github.com/router-for-me/CLIProxyAPI/issues/9181)。只描述已测代理。 | confirmed | active |
| E-005 | 12-20 | 合成回放 · 潜在收益 | [百次口径](#百次口径)。根据预标注的候选前缀推算，未实测产品的连续命中率。 | directional | active |
| E-006 | 12-23 | 公开实现 · 同一会话跨轮续接 | [Codex 三用户轮测试](https://github.com/openai/codex/blob/rust-v0.180.0/codex-rs/core/tests/suite/client_websockets.rs#L1579-L1638)、[指令变化反例](https://github.com/openai/codex/blob/rust-v0.180.0/codex-rs/core/tests/suite/client_websockets.rs#L2577-L2604)、[自定义连接缺省值](https://github.com/openai/codex/blob/rust-v0.180.0/codex-rs/core/config.schema.json#L3755-L3759)、[OpenCode 两轮测试](https://github.com/anomalyco/opencode/blob/v2.6.7/packages/core/test/session-model-transport-live.test.ts#L83-L104)。只说明对应开源客户端。 | confirmed | active |
| E-007 | 12-23 | 协议与代码 · 前缀包含上次输出 | [协议](https://developers.openai.com/api/docs/guides/websocket-mode/)、[Codex](https://github.com/openai/codex/blob/rust-v0.180.0/codex-rs/core/src/client.rs#L1984-L2047)、[OpenCode](https://github.com/anomalyco/opencode/blob/v2.6.7/packages/ai/src/protocols/open-responses-continuation.ts#L55-L117)。[AF 请求间比较](../../../llm_providers/src/llm_providers/request_witness.py#L94)单独不足以确认等价。 | confirmed | active |
| E-008 | 12-23 | 公开实现 · 失败后何时再试 | [Codex 的会话回退和冷却](https://github.com/openai/codex/blob/rust-v0.180.0/codex-rs/core/src/client.rs#L362-L369)、[冷却下限与服务端期限](https://github.com/openai/codex/blob/rust-v0.180.0/codex-rs/core/src/client.rs#L3165-L3179)、[OpenCode 的建连失败处理](https://github.com/anomalyco/opencode/blob/v2.6.7/packages/ai/src/route/transport/websocket-pool.ts#L345-L368)。跨会话记住失败是 AF 的产品选择。 | confirmed | active |
| E-009 | 12-23 | 受控实验 · 编辑后旧图被拼回 | [编辑首问](#编辑首问)。本机 CPA 两种账号配置各测旧连接和新连接，直接比较模拟上游收到的条目和图片。 | confirmed | active |
| E-010 | 12-23 | 受控实验 · 断开码无法说明送达状态 | [送达边界](#送达边界)。两次同样没有响应事件且客户端都看到 1006，模拟上游收到的业务请求分别为零次和一次。 | confirmed | active |
| E-011 | 12-23 | 基线回归 · 流中断和工具执行 | [AF 桌面断流用例](../../../agent/tests/test_tool_calling_integration.py#L1814)、[模型请求重试](../../../llm_providers/src/llm_providers/client.py#L742)及[送达边界](#送达边界)。覆盖已有行为，未接入新传输。 | confirmed | active |
| E-012 | 12-23 | 既有契约与基线回归 · 模型测试能证明什么 | [121 草稿测试约定](../121-model-connections-and-custom-models/design.md#L71)、[测试入口](../../../agent_bridge/src/agent_bridge/model_connections/inspection.py#L110)、[结果展示](../../../frontend/src/pages/settings/components/ConnectionModelPicker.tsx#L327)及[离线用例](../../../agent_bridge/tests/test_model_connections.py#L220)。生成与工具回传可以分别成功，现有结果没有记录末次请求是否省略了历史。 | confirmed | active |
| E-013 | 12-23 | 产品入口回放 · 双段续接 | [逐次对照](artifacts/replay-observed.csv)和[方法](#产品入口回放)。两段各 100 条还原结果与 HTTP 完整输入一致。 | confirmed | active |
| E-014 | 12-23 | 产品入口回放 · 仅首段续接 | [上游仅 HTTP](#产品入口回放)。末两次 AF 没发图片，模拟上游各收到 23 张。 | confirmed | active |
| E-015 | 12-24 | Windows 真实桌面交互 · 测试模型 | [窗口、交互和请求对账](#桌面模型测试)。五种传输结果均与回环接收端一致。未测试在线模型。 | confirmed | active |
| E-016 | 12-24 | 真实模型 · 三轮读图都答对但未续接 | [实测明细](artifacts/live-01.json)与[首次真实验证](#首次真实验证)。只确认 AF 出站。 | confirmed | active |
| E-017 | 12-24 | 受控复现 · 元数据阻止生成续接点 | [三轮对照](#元数据与续接)和[隔离 CPA 收件](artifacts/metadata-replay.json)。机制已证实，首次线上样本没有记录事件类别。 | confirmed | active |
| E-018 | 12-24 | 真实复验 · 后两轮只传新增文字 | [实测明细](artifacts/live-02.json)与[修正后真实验证](#修正后真实验证)。观察到三次元数据通知和两次正确的引用，未测第二段字节。 | confirmed | active |
| E-019 | 12-24 | Windows 修正后的冻结运行时 | [冻结验证报告](artifacts/windows-runtime-verification.json)及[构建核对](progress.md#元数据修正后的冻结检查)。doctor 及两项服务检查通过，后续封装中断。 | confirmed | active |
| E-020 | 12-25 | 真实上游 · HTTP 补回旧图，WebSocket 计时事件阻断续接 | [前三组明细](artifacts/live-cpa-upstream.json)及[接收端回归](../../../llm_providers/tests/test_responses_incremental_integration.py)。同一张图的追问仅需新增文字。 | confirmed | active |
| E-021 | 12-25 | 真实上游 · 修正后双段均只发一次图片 | [第四组明细](artifacts/live-cpa-upstream.json)及[测量口径](#真实双段测量)。同一连接、两次正确引用、三次成功终态。 | confirmed | active |
| E-022 | 12-24 | 此前请求的实际选路与隔离回退对照 | [用量匹配和模拟拒绝](artifacts/cpa-fallback.json)。单凭据遇到上游升级拒绝可能同时影响 HTTP。 | confirmed | active |

## 首次真实验证

Windows，2026-12-24，`c0a86909` 加 208 实现，早于 E-017 的修正。经本次授权，在临时数据目录使用 [ConnectionRuntime](../../../agent_bridge/src/agent_bridge/model_connections/runtime.py) 逐轮绑定既有本机 CPA 连接，调用 `gpt-6.3-astra`。单次实验采用 low 推理档，输出上限 512，关闭 AF 重试。没有改动已保存设置、日用会话或代理配置。

同一会话依次读取合成图片上、中、下三行的随机六位数字。首轮附图，后两轮业务输入仅新增文字。三次均答对，前一条回复没有提前透露后一行数字。在发送接口独立核对帧内容与产品诊断字节数。共三次生成，报告 1,782 Token，其中输入 1,764、输出 18，三次缓存命中输入均为 0。

| 用户轮 | 实发 JSON 字节 | 输入项数 | 图片数 | 首个流事件 ms | 首个文字 ms | 总耗时 ms |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| 1 | 134,368 | 1 | 1 | 7,688 | 8,875 | 8,952 |
| 2 | 134,648 | 3 | 1 | 3,390 | 4,495 | 4,523 |
| 3 | 134,928 | 5 | 1 | 2,656 | 4,175 | 4,271 |

三次均为 `ws_full / no_checkpoint`，各自新建连接，均未携带前次响应引用。AF 总计发出 403,944 字节 JSON，单份图片数据地址 133,994 字节，其中重复发送 267,988 字节。同期 CPA 普通日志记录三次客户端建连及正常关闭。日志没有客户端源端口，无法逐次关联上游传输，未测 CPA 到模型的字节数。后两轮首个流事件更快，但没有省掉旧图。

## 元数据与续接

当次实测保留了发送统计，未保存接收事件类别和终态字段。因此可以确认此前没有可复用的续接点，不能断言具体是哪类事件导致。另对本机四份既有 Bridge 日志只统计跳过事件类别，1,095 条均为 `response.metadata`。它们与 E-016 不是同一批请求。[代理源码](https://github.com/router-for-me/CLIProxyAPI/blob/7fac6b15bcfe5ea55c18c9eaec8e5b7e6457d974/internal/runtime/executor/codex_executor_terminal.go#L428-L447)还标识了两类无生成内容的 Codex 握手事件。

在[三轮集成回归](../../../llm_providers/tests/test_responses_incremental_integration.py)中分别插入 `response.metadata`、`codex.response.metadata` 和 `codex.rate_limits`。原处理把任意跳过事件视为可能漏失输出，三组均发图 1、1、1。修正后仅识别无输出的这三类通知，三组均为 1、0、0。携带未知条目的混合通知和未知增量事件仍发图 1、1、1。

另经同版本隔离 CPA 向模拟上游连续发送三轮。每轮收到一个 `response.metadata`。两段各用一个连接，只有首轮传图，后两轮均携带上次响应引用。AF 发送 319、197、205 字节，模拟上游收到 538、416、424 字节，完整历史分别还原出 1、3、5 项，逐项匹配。此处使用独立小样本，不用于估算真实网络收益。

## 修正后真实验证

用户再次授权三次生成。沿用 E-016 的模型、临时推理档、图片和题目，关闭 AF 重试。按轮记录事件种类、是否能生成续接点以及发送接口的统计，不保存图片、消息内容、凭据或响应引用原文。后两题所问的随机数字没有出现在此前的文字答案中。

| 用户轮 | 修正前实发字节 | 修正后实发字节 | 修正后图片数 | 首个流事件 ms | 首个文字 ms | 总耗时 ms |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| 1 | 134,368 | 134,368 | 1 | 3,531 | 4,536 | 4,787 |
| 2 | 134,648 | 376 | 0 | 4,578 | 6,112 | 6,113 |
| 3 | 134,928 | 376 | 0 | 4,985 | 6,514 | 6,577 |

AF 复用一条 WebSocket，实发帧均只有 1 个输入项。后两轮的前次响应引用分别与上一轮收到的 ID 一致。三次均答对，每次都观察到 1 条 `response.metadata`，没有跳过事件，三个终态均可生成续接点。与 E-017 的修正机制一致。

两次追问合计从 269,576 降至 752 字节，少传 99.72%。含首轮的合计从 403,944 降至 135,120 字节，少传 66.55%。两次实验的完整逻辑请求大小逐轮相等，模型用量也逐轮相同。每组共 1,782 Token，缓存命中输入均为 0。后两次追问首个流事件分别比 E-016 晚 1,188 和 2,329 毫秒。样本只有两组，不能据此判定增量传输造成或消除了延迟。

同期 CPA 普通日志观测到 1 个客户端连接，没有可关联的上游 WebSocket 建连记录。仅凭日志缺项无法判断上游使用哪种传输。这里的字节均为 AF 发给 CPA 的应用层 JSON，未计协议开销。

后续按两个时间窗口、模型、逐轮 Token 数及顺序匹配到本地用量库 6 条成功记录，均为 HTTP 执行器 `CodexExecutor`。见[脱敏结果](artifacts/cpa-fallback.json)。这些记录能确认通道，不能还原当时的请求体。

## 真实双段测量

Windows，`c0a86909` 加 208 工作区实现，CPA `v7.2.155-local.refresh1`。从同一 Responses 连接生成配置，在隔离实例复用日用代理与有效 OAuth 访问令牌，未携带刷新令牌。AF 和 CPA 均关闭自动请求重试。模型、推理档与题目沿用 E-016。每组三轮，首轮附图，后两轮只问其他行。第三组换一张随机图，其余三组同图。第三、四组在最后一轮前等待 75 秒。

| 组别 | AF 每轮 JSON 字节 | CPA 上游每轮 JSON 字节 | 上游每轮图片数 | 首个文字 ms | 整轮耗时 ms |
| --- | --- | --- | --- | --- | --- |
| 修正前 WS | 134368 / 134648 / 134928 | 134563 / 134843 / 135123 | 1 / 1 / 1 | 4263 / 4008 / 3766 | 5177 / 4748 / 4379 |
| 默认 HTTP 上游 | 134368 / 376 / 376 | 134538 / 134932 / 135326 | 1 / 1 / 1 | 3808 / 3688 / 3491 | 3877 / 3749 / 3556 |
| 修正前 WS，含等待 | 140016 / 140296 / 140576 | 140211 / 140491 / 140771 | 1 / 1 / 1 | 4311 / 4373 / 4186 | 4885 / 4965 / 4259 |
| 修正后 WS，含等待 | 134368 / 376 / 376 | 134563 / 571 / 571 | 1 / 0 / 0 | 3681 / 2181 / 1840 | 4418 / 6107 / 2619 |

第三组在 `response.completed` 前观察到 `responsesapi.websocket_timing`，顶层仅含类型和指标对象。回环测试单独加入这条通知，修正前图片数从 1 / 0 / 0 变成 1 / 1 / 1。修正后纯计时通知保持续接，混有输出、指标缺失或类型异常仍完整重建。第四组三次均收到该事件，跳过事件为零。两段各只建连一次，两次追问在各段都引用上一轮响应。四组 12 次均答对，无提前泄露后续行，合计 7,128 Token，缓存命中输入为零。

AF 在发送接口计数。CPA 在隔离请求日志中按发送前的 JSON 计数，将 WebSocket 请求与成功终态配对并核对响应 ID，HTTP 请求核对 POST 和成功状态。第三组用量队列默认保留 60 秒，取出时只剩末轮，但三个握手和三个终态均有记录。第四组只在临时实例延长统计保留时间，逐轮核对执行器。原始请求和凭据随隔离实例清理，保留[脱敏统计](artifacts/live-cpa-upstream.json)。

与 HTTP 上游相比，第四组两次追问的上游 JSON 合计从 270,258 降至 1,142 字节，减少 99.58%。含首轮从 404,796 降至 135,705 字节，减少 66.48%。均不含握手、压缩、TLS 等开销。首字更早，但第二轮总耗时更长。每种条件样本少，等待时间也不同，不能据此推断稳定加速或限速。

### 上游拒绝升级时的回退

同版隔离 CPA 使用一份模拟凭据。模拟上游拒绝 WebSocket 升级并返回 426，普通 HTTP 始终可用。拒绝前 CPA 的 HTTP 返回 200，拒绝后立即返回 503，此时没有新的请求到达上游。61 秒后再试恢复。仅在隔离对照中关闭临时错误冷却，HTTP 立即成功。见[分步计数](artifacts/cpa-fallback.json)。

在 AF 默认重试预算下，首次请求耗时 66,296 ms，回退到 HTTP 后完成。新会话从磁盘重新加载传输记录，未尝试 WebSocket，578 ms 完成。两次各产生一次模拟生成。只允许一次重试时未等到 CPA 恢复，返回 503。该实验说明单凭据代理可能连带影响 HTTP，不能推断真实上游发生过升级拒绝。

## 桌面模型测试

使用[本次隔离候选](progress.md#构建证据)的完整 Tauri 应用、冻结 Bridge 和本地模拟服务，独立的测试数据和 WebView2 目录。首次引导 820 × 660、设置页 1040 × 720。两处均实际选择 Responses，自动为默认值，测试后切到仅 HTTP，已选模型及上下文窗口仍在，旧测试结果消失。下拉菜单实际点击命中，结果可见且无横向溢出。无连接保存或外部推理。

[接收端明细](artifacts/desktop-probe.jsonl)依次为引导 2 次、设置 5 次。记录中的 mode 代表模拟端点，method 表示接收方式，previous 只记录是否含有前次响应引用。5 次模型发现和 6 次升级请求独立计数。7 次主动测试共触发 20 次生成，单次最多 3 次。

| 操作与范围 | 末次实际收件 | 真实界面 |
| --- | --- | --- |
| 自动，两处 | WebSocket，携带引用和 1 个新增项 | [已发送增量](artifacts/onboarding-incremental.png) |
| 仅 HTTP，两处 | HTTP，3 个完整输入项，无升级 | 仅 HTTP |
| 续接条件不满足，设置 | 新 WebSocket，3 个完整输入项，无引用 | WebSocket，完整发送 |
| 升级失败，设置 | HTTP，3 项，生成和工具均通过 | [已回退 HTTP](artifacts/settings-fallback.png)，无失败标记 |
| 未产生工具调用，设置 | 第二次生成后停止，未发工具回传 | [工具未通过，未验证续接](artifacts/settings-unverified.png) |

## 产品入口回放

Windows，基线 `c0a86909` 加 208 工作区实现。正式 [LLMClient](../../../llm_providers/src/llm_providers/client.py) 和[会话传输](../../../llm_providers/src/llm_providers/responses/session.py)连到独立的 CPA `v7.2.155-local.refresh1`。使用模拟凭据、固定工具输出和回环上游。一次走仅 HTTP，一次走自动并允许 CPA 使用上游 WebSocket。每一步都向 AF 提交完整有效历史。两端各自记录实收 JSON，按连接重建历史，将输入顺序、工具、指令与模型同各自的完整发送对照及独立期望比较。保留代理按协议补充的字段。两段各 100 次全部一致。

| 观测点 | 仅 HTTP 字节 | 自动字节 | 少传字节 |
| --- | ---: | ---: | ---: |
| AF 发给 CPA 的 JSON | 1,537,895,193 | 156,543,855 | 1,381,351,338 |
| CPA 发给模拟上游的 JSON | 1,537,914,693 | 156,564,755 | 1,381,349,938 |
| 两段各自的内联图片 | 1,537,680,814 | 156,513,264 | 1,381,167,550 |

按[原始序列](artifacts/media-replay.csv)合成等长数据地址，同一轮新增图片合并计字节，不还原原图、原文、原始图片张数或推理过程。第 1 次建立连接，第 17 次在原连接上首次带图。第 38、42、58、73、88 次模拟有效历史改写。第 91 次用主动关闭空闲连接模拟长等待，额外重发 17,405,702 字节旧图，第 92 次恢复增量。93 次增量合计传图 54,696,224 字节，首次和 6 次重建合计 101,817,040 字节，无回退。77 次少传图片，其中 17 次完整输入有图但本次无需发图。图片减少 89.82%，不含握手、压缩或网络开销，不推断真实命中率和延迟。

另用不同的 23 个合成图片项，每项 16,406 字节。让 CPA 只对上游走 HTTP。起始无图，随后四次工具结果在 AF 侧各传 22、1、0、0 项，在上游各传 22、23、23、23 项。含起始请求的 JSON 总量分别为 379,529 和 1,500,399 字节。比较时仅去掉代理留给历史函数调用的 ID 和状态，两端各 5 次完整内容一致。验证两端均续接时的图片项数及上下文还原，另见[回环集成测试](../../../llm_providers/tests/test_responses_incremental_integration.py)。

## 传输组合

Windows，Python 3.12.6，aiohttp 3.13.4。使用 [206 记录的 CPA 二进制](../206-computer-use-tools/spike.md#限流与计时边界) `v7.2.155-local.refresh1`，独立随机端口、空认证目录、模拟 Codex API Key 和回环上游。仅实验实例配置有变化。每个组合独立运行一次，初始文字请求后依次返回两项不同的合成图片 A、B，再仅返回文字。每个图片项使用 192 KiB 随机数据编码。表内为模拟上游收到的四次 JSON 合计，含首次无图请求，不含帧头、TLS 或响应。

| 客户端 | 账号允许 WS | 上游 | 后三次收到的图片 | 总字节 |
| --- | --- | --- | --- | ---: |
| HTTP 全量 | 否或是，分别测量 | HTTP | A、AB、AB | 各 1,313,765 |
| HTTP 仅增量 | 是 | HTTP | A、B、无 | 526,055 |
| WS 增量 | 否 | HTTP | A、AB、AB | 1,313,963 |
| WS 全量 | 是 | WS | A、AB、AB | 1,313,865 |
| WS 增量 | 是 | WS | A、B、无 | 526,425 |

HTTP 仅增量是负例。上游收到的请求中已无[前次响应 ID](https://github.com/router-for-me/CLIProxyAPI/blob/v7.2.155/internal/runtime/executor/codex_executor_stream.go#L52-L65)，固定回复仍会返回成功，不能据小包判断上下文正确。仅客户端走 WS 时，代理会[重组完整输入](https://github.com/router-for-me/CLIProxyAPI/blob/v7.2.155/sdk/api/handlers/openai/openai_responses_websocket_requests.go#L129-L173)。另测双模拟凭据的四次请求均沿用同一凭据，未覆盖强制换号。

## 多图和失效

AF `b17ebac85e277c1e875157244a709d21b75654a9` 的请求构造、流事件解析和助手消息回填配合临时客户端。初始无图请求之后，22 张、1 张、纯文字、纯文字依次作为工具结果。每张合成数据编码部分 1 MiB。第三次回传前分别断开连接或将首批图片替换为文字。

| 路径 | 四次图片数 | 五次 JSON 总字节 |
| --- | --- | ---: |
| HTTP 全量 | 22、23、23、23 | 95,430,247 |
| 连续增量 | 22、1、0、0 | 24,121,288 |
| 重连 | 22、1、23、0 | 48,240,449 |
| 清理首批图片 | 22、1、1、0 | 25,170,474 |

试跑中，模拟服务协商压缩后握手异常，正式样本关闭该协商。临时客户端最初把动态响应引用误计入固定参数，导致隔次全量，该失败样本未计入表格。修正后只在工具输出除记录 ID 和完成状态外一致时续接。多块正文及推理顺序等不能据此认定等价。

另测新连接带旧引用得到 409，模拟上游明确拒绝旧引用得到 400，二者均返回 `previous_response_not_found`。主动断开上游连接或拒绝升级时，下游观察到异常关闭。独立实时空闲测试中，上游每 19 秒发心跳，收到 15 次 Pong 后仍在完成后 300 秒读超时，下游观察到 1006。

## 百次口径

[CSV](artifacts/media-replay.csv) 取活动前 101 次准备记录，排除中断的第 37 次。每行按原序号记录上次完成到本次开始的间隔毫秒、完整内联图字节、可复用旧图字节、模拟连接顺序号、模拟发送图字节和上游 JSON 字节。第 1、38 次无连续间隔。图片计入数据地址前缀及 Base64。

原观察有 95 次请求输入追加，进一步按同一执行、已有输出留存字段与追加关系筛出 93 次候选。原始输出顺序、块边界等不完整，CSV 只保留字节结果，无法反证这 93 次均可续接。78 次有可省图片，第 91 次因间隔 414.432 秒按重连处理。回放按间隔判定，不逐次等待。每次把应发送的图片合为一个等长合成项，模拟上游按顺序返回固定结果。

复算时，间隔缺失或达到 300,000 毫秒的行取完整图片字节，其余取完整值减可复用值。合计从 1,537,680,814 B 降至 156,513,264 B，77 次少发，17 次降为零。差额相当于图片字节的 89.82%，约占历史 AF 全请求体的 85.55%。第 1 次建立连接，第 38、42、58、73、88、91 次重建。试验脚本打印的重建清单混入了首次有图的第 17 次，逐帧核对显示该次仍在第一条连接上续接。

## 编辑首问

在 E-002 相同的隔离条件下，模拟服务返回完整文字答复。首次请求为用户文字 A 和一项合成图片，第二次用单条纯文字 B 替换历史，省略前次响应 ID。每个组合独立运行一次。下表只计第二次请求。

| 账号允许 WS | 客户端连接 | 模拟上游收到的条目数 | 旧图片数 | JSON 字节 |
| --- | --- | ---: | ---: | ---: |
| 否 | 沿用 | 3 | 1 | 262,775 |
| 否 | 新建 | 1 | 0 | 356 |
| 是 | 沿用 | 1 | 0 | 381 |
| 是 | 新建 | 1 | 0 | 381 |

CPA 的[历史替换条件](https://github.com/router-for-me/CLIProxyAPI/blob/v7.2.155/sdk/api/handlers/openai/openai_responses_websocket_requests.go#L129-L210)未必能识别只含用户消息的新历史。因此，重写历史时只去掉旧 ID 不足以证明隔离。重建要脱离旧连接，验收要核对最终接收侧。

## 送达边界

沿用 E-002 的隔离实例配置，关闭代理配置中的请求重试。每次由模拟客户端在下游握手成功后发送一条请求。分别在模拟上游注入故障，每种一次。最后一行是正常对照。

| 模拟上游行为 | 上游收到的业务请求 | 客户端最后收到的事件 | 客户端结果 |
| --- | ---: | --- | --- |
| 拒绝握手，返回 426 | 0 | 无 | 1006 |
| 读到请求，首帧前断开 | 1 | 无 | 1006 |
| 发出创建事件后断开 | 1 | `response.created` | 1006 |
| 完整工具项后断开 | 1 | `response.output_item.done` | 1006 |
| 正常完成 | 1 | `response.completed` | 成功 |

仅凭无事件或 1006 无法区分“上游未收到”和“已收到但响应丢失”。工具条目已到达也不能证明整次模型响应已完成或工具已经执行。模拟服务只记录接收事实，不执行工具，不验证真实模型是否计费。

在 AF 基线 `c0a86909` 用 Windows 测试入口和 `no_external_http` 运行 [stream_recovery](../../../llm_providers/tests/test_stream_recovery.py)、[conversation_retry_reset](../../../agent/tests/test_conversation_retry_reset.py)、[conversation_request_retries](../../../agent/tests/test_conversation_request_retries.py) 和 [test_desktop_disconnect_retracts_uncommitted_text_and_does_not_repeat_tools](../../../agent/tests/test_tool_calling_integration.py#L1814)，共 39 项通过。对照 [Codex 重试决策](https://github.com/openai/codex/blob/rust-v0.180.0/codex-rs/core/src/responses_retry.rs#L143-L211)与 [OpenCode 对发送结果不明的处理](https://github.com/anomalyco/opencode/blob/v2.6.7/packages/ai/src/route/transport/websocket-pool.ts#L432-L450)，应区分后续传输选择和当前请求的重试许可。

## 未决问题与决策影响

- E-001 至 E-005 支持保留现有图片预算，在受控代理的接收侧验证图片和内容。真实 OAuth 上游能否稳定续接、实际流量和延迟改善幅度仍待小规模验证。不能凭 AF 出站或缓存命中直接推断上游行为。
- E-006、E-007 和 12 月 23 日的用户确认将范围从原先建议的同次执行扩展至同一会话。连接仍存活时也可能需要全量重建。验收要覆盖不同账号、改写历史与普通文字追问。
- 12 月 23 日用户确认默认自动尝试并提供“仅 HTTP”，取代首次确认的显式启用方案。结合 E-008，从未成功且 HTTP 可用时长期记住回退，直至用户重新检测或目标配置改变。曾成功的连接临时失败后按 5 分钟、30 分钟、6 小时、24 小时递增冷却，后续以 24 小时为上限，尊重更晚的服务端期限。该间隔来自产品讨论，未对实际故障分布调优。
- E-009 补充 E-003 的清理样本。旧图未在单个清理样本中回流，不能外推到任意历史重写。E-010、E-011 要求后续验证分别记录请求是否送达、输出是否提交与本地工具实际调用次数。
- 12 月 23 日基于 E-010、E-011 确认普通生成允许在送达不明时回退重试，接受可能的重复推理费用。重试沿用 AF 原有预算，传输层不独立补发。输出部分可撤回时按原入口处理，已执行的工具复用结果，外部操作结果不明时禁止自动重放。此决定不保证上游只计费一次。
- E-002、E-012 限定了客户端测试的结论。现有工具标记包含在最后一次请求的新增结果中，模型复述它只能证明消费了该结果。确认 AF 发出增量要看实际发送内容，确认代理向上游也只发增量还需在上游侧观测。
- 12 月 23 日确认在[现有模型测试](design.md#测试模型交互)中区分功能和传输方式。保持三次生成上限，允许用户主动绕过旧回退记录重新尝试。修改过目标的草稿不得改变正式连接状态。对应 AC-8。

## 归档与完整性

实验脚本和逐帧记录原存于本机临时区，不要求长期存在。保留匿名数值及汇总，不提交真实图片、账号、私有会话、端口、进程号或临时程序。以下为原文件 SHA-256，CSV 按 UTF-8、LF、一个末尾换行计。

| 证据 | 文件 | SHA-256 |
| --- | --- | --- |
| E-002 至 E-005 | trial.py | `c2a5f0fd1e87278ee19a80100762e59e0e42d6a32703fa6433b925a18a99340d` |
| E-002 | results.ndjson | `2de45ad12b0a28290c7b40b8d9200efa878b0c7257f73fd154eeb8a4d3655f01` |
| E-003 | afexp.py | `078d577180c3c7ee5339c5529ce5ba6e545aa014a9d7b99c79e887735fefa4bc` |
| E-003 | afresults.json | `d296adacfeb8ca6834ef59ceb61ad872a43c58907ab7c800bf36c0f0a12768c0` |
| E-004 | idle.json | `74791ae202b8d068ac142657355a3fc5207abc105d96cad4560f8fdb5bc7b522` |
| E-005 | timing.json | `763303acf85bf98a3b9b689145d3c3a9f016291d4915a724ca6c5e9ca0bc21de` |
| E-005 | shapes.py | `8d31739bce1dc2e060b533564ef400df246d3f2ee53be7dd561fbff15ccb5f8d` |
| E-005 | shapes.json | `4bb6921a396d1085ce273f0a6b9998001a4d4c0c57933cd0745314c2a2ead343` |
| E-005 | [media-replay.csv](artifacts/media-replay.csv) | `83e10bf22da175dda9f9c671cdc8bb81ba385557f055b068f5cdc63c90f9593e` |
| E-009 | edit.py | `68b601e78a8596490c4e3b74d0a928b90d99fb5f7bdcb62cc98437723db39f89` |
| E-009 | edit.ndjson | `bbd57e05ac60b4b27fd1cd18fff8c5fdeaf85d3d025214d298b1b31d9bda46a8` |
| E-010 | delivery.py | `0b7dc52f6e3fce9d243717a23a2ee4e65af7085c9b3929c6ef3c6a5eb259abfc` |
| E-010 | delivery.ndjson | `d1c040b31ac6d8b3e9f066699d9aeb18612c4a953dc491d35be9c7dca821a143` |
| E-013 | [replay-observed.csv](artifacts/replay-observed.csv) | `d832aea9bb31f28fc02ec808a753cf30406065de239593321e3746d4fb75bf00` |
| E-013 | confirm/replay.py | `bdaaf8e8c487c16ffb791955c2a4030529467d2d36e1bc163e658287fe3e0a32` |
| E-013 | auto-results.json | `7df89ee1f41744d77f81741d9e468c6dadfbbd4b998113dd1275eb93033f72d5` |
| E-013 | http-results.json | `4325ee134dc090eed343121343437fa70aa4f3a1449a4613988a29eaa07be2bb` |
| E-014 | confirm/proxy.py | `852455f10705ed967dca20c52224ebd9d492d1bd90efeacdb3a4b48947d4b260` |
| E-014 | confirm/proxy-results.json | `afa7896d80140dea8da3d1698a9a381f23a2ea3106bf6d7b53c661d5e5428ce1` |
| E-015 | desktop-probe.jsonl | `b5f5d677d4588190f521ee349c297ee2ff6f8d33a4c3905b0141bbc777df3a54` |
| E-015 | onboarding-incremental.png | `2a32253e2a629029ac9095a59f546447ccbd1c41fcfe958431f7e0a8ad640b37` |
| E-015 | settings-fallback.png | `e9a1cae06b08e4602962939a5c5c1fb3b7a5b6dc4702b4cfc86fddcef5912d25` |
| E-015 | settings-unverified.png | `b50b720575b017229b6940d854f3cf28fdd221a10edc2a809fea881d4ded7ed5` |
| E-016 | live-01.json | `bb295da1e9b29b28c39052a5f25eb83f03052881fc5a43c86e4a247942aaedee` |
| E-016 | observe.py | `70fa0e58bcce0bb20f252195cd1dbcf757fafb4e5e4aa3115d64890f48f758e5` |
| E-017 | metadata-replay.json | `fdae65ed0b00935d8f100740f5f78bf7ef48c53d6f4f753ef2ced444275c67ab` |
| E-017 | metadata.py | `b2fd592aa10dccc10786d4ec9f232b1764103a49b917e72e627ae5e1c620710a` |
| E-018 | live-02.json | `d65ce5aab9cf473b1a01c4bcac0d49ddce8255cf5c148186be080b44790f5809` |
| E-018 | retest/observe.py | `b9169ea199a33254afd52c10b4c33a65876f48119b9db11df918f90e9031a613` |
| E-019 | windows-runtime-verification.json | `e09a6c3099c2d0b59d6a71a110ce283c0fad5a631dd6b38339f2f638a89f757d` |

## 对账记录

2026-12-23 在 208 基线 `c0a86909` 复核 11 组传输及异常记录、4 组多图实验、空闲实测与 100 条数值，校正首次有图的分类。原实验早于 207，不将结果计为 208 产品验收。

2026-12-23 补充 4 组历史替换、5 组断流及正常对照和现有回归，核对 AC-1、AC-4、AC-7 调整。模拟实例均已关闭，未修改日用代理。

2026-12-23 核对 AC-5 重试边界。另在同一 Windows 基线以 `no_external_http` 运行 `test_draft_probe_without_context_runs_bounded_generation_and_tool_roundtrip` 和 `test_probe_auth_failure_is_redacted_and_skips_tools`，两项通过。使用假模型，未测试实际连接或消耗模型额度。

2026-12-23 核对首版技术方案。E-001 至 E-012 均为立项依据或原有行为基线。待在正式入口验证有效历史还原、两段传输、跨重启回退、草稿隔离和实际界面。模拟回放不足以判断真实上游的延迟改善。
