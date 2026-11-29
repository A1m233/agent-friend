# 186 · 对话中随时插话 · 证据索引

## 用途与范围

本索引服务于 [需求 186](requirement.md)，记录基线调查、公开参考、实现和实测。最近对账日期为 2026-11-29。基线调查只读代码和官方资料。实现阶段的实测证据从 E-017 开始，最终验收状态由 [progress.md](progress.md) 维护。

- AF 核查基线：`ea6f362c0898279df2e7b2b3e195f1d024fe09ad`，Windows 工作树；核查时产品代码无 overlay。
- Codex 源码锚点：`openai/codex@8b2a4a40a9fd10b7371ceaaf4d9b3d2cdcdef4df`，2026-11-29 读取官方仓库。
- 实施与专项验证环境为 Windows，基于上述 HEAD 和未提交的需求改动。五种模型输入场景使用固定时间、合成对话和脚本化提供方。实际载入的关键文件摘要见 [正式入口验证清单](artifacts/prompt-production-v1/verification.json)。

## 当前综合判断

基线中，桌面发送与 QQ 收件均需要等待原运行结束。E-001 至 E-007 描述的是当时的限制和可复用的设施。当前工作树已将真人消息交给共同收件入口，同一运行可以按序纳入多条新输入。接收、纳入和回复段各有稳定身份，可在日志回读时核对。

Codex 公开资料与源码区分输入接纳、当次模型生成、整轮停止及具体工具调用；工具事实与用户输入可在同一轮继续。其接纳回执早于持久化，不能直接拿来证明 AF 所要求的重启恢复保证。闭源 Desktop 的内部实现未被源码核查覆盖。

审批专项补查确认：普通主会话前台命令已经进入待审批阶段时，普通插话保留原提案；用户仍可批准原命令，或拒绝后让该调用收尾。前台工具收尾后模型再结合结果与新输入继续。旧响应中尚未派发的调用与已经待审批的调用不能合并判定。先前讨论中的“每次插话撤销全部旧审批”仅是候选，用户已要求调整，本方案不采用。此结论由生产源码和分项测试共同支持；未找到覆盖全部组合动作的单一官方测试，也未实跑 Codex。

## 证据账本

以下条目采集于 2026-11-29。E-001 至 E-007、E-011 至 E-013、E-016 保留为基线证据（`retained`），行号绑定前述 AF 基线。E-008 至 E-010、E-014 至 E-015 为公开参考（`active`），置信范围限于所列源码和文档。E-017 起记录实施阶段的证据。

| ID | 主张与类型 | 关键锚点 | 直接事实与局限 |
| --- | --- | --- | --- |
| E-001 | 手动发送限制；code-supported | AF `frontend/src/stores/conversation.ts:1652`；`frontend/src/pages/chat/components/Composer.tsx:656`；需求 154 R-3 | 忙时拒绝发送，输入框动作转为停止；旧需求明确保留草稿、结束后再发。本需求已确认替代这项限制。未做桌面观察。 |
| E-002 | 接收与运行绑定；code-supported | AF `agent_bridge/src/agent_bridge/session_requests/service.py:115`、`:217`；`agent/src/agent/session_requests/store.py:24` | 回执按 run_id 管理，普通提交新建运行，正式用户消息执行时才写；不能直接代表同 run 的多个已收输入。 |
| E-003 | 当前会话单执行者；code-supported | AF `agent/src/agent/runtime/scheduler.py:423`；`agent/src/agent/conversation.py:1144` | 调度器跳过已有活动 run 的会话，Conversation 执行者写 user_message。公共接收与执行所有权是设计需核对的边界。 |
| E-004 | 实时与历史分段假设；code-supported | AF `frontend/src/stores/conversation.ts:1203`；`frontend/src/stores/sessionProjection.ts:236`；`agent/src/agent/sessions/reading/reader.py:74`；`agent/src/agent/sessions/continuation.py:26` | 实时按 run 更新助手气泡，历史与若干业务查询以用户消息划分范围。插话后需同时验证时间线、回复来源、分页和未完成工具，不能仅改输入框。 |
| E-005 | 停止与抢占不可混用；code-supported | AF `agent_bridge/src/agent_bridge/routes/runs.py:175`；`agent_bridge/src/agent_bridge/session_requests/service.py` 的 `cancel` | 现有停止取消运行审批并终止命令；普通插话不能直接调用该停止入口。具体模型和工具分层仍待方案确认。 |
| E-006 | QQ 收件与执行耦合；code-supported | AF `agent_bridge/src/agent_bridge/protocols/im/runtime.py:668`、`:856`；`protocols/im/coordinator.py:43`；`protocols/im/router.py:928` | 绑定锁覆盖整轮处理，IM 直接 runtime.submit，桌面走 SessionRequestService；两入口的普通插话需要公共接收语义。 |
| E-007 | 消费者及投递约束；code-supported | AF `agent/src/agent/runtime/models.py:357`；`agent_bridge/src/agent_bridge/protocols/im/router.py:962`；`protocols/im/state.py:66` | RunHandle.events 消费单队列；不能为每条插话增加争抢同一流的投递消费者。已有绑定版本校验可防止发送到已更换的目标。 |
| E-008 | 官方用户体验；official-documentation | [Steering and queuing](https://learn.chatgpt.com/docs/prompting#steering-and-queuing) | 官方区分当前执行补充与下一轮队列。AF 已确认普通发送采用插话体验；文档不是闭源客户端实现证据。 |
| E-009 | 接收、生成与工具边界；code-supported | 下列固定 Codex 源码链接 | 接收顺序先于持久化；模型生成可被新输入抢占，整轮继续；已启动工具保留结果，旧响应尚未派发的动作有独立取消边界。未在本机运行该测试。 |
| E-010 | 结束竞争处理；code-supported | 下列固定 Codex TUI 提交链接 | 本地路径在原 turn 已结束时沿用客户端消息 ID 改走新 turn；这是 TUI 公开代码，不推断闭源 Desktop 内部路径。 |
| E-011 | 可唤醒执行者与持久化边界；code-supported | AF `llm_providers/src/llm_providers/cancellable_stream.py:150`；`agent/src/agent/tool_runtime/executor.py:205`；`agent/src/agent/sessions/store.py:469` | provider 等待和工具等待均已有轮询检查点；会话多行 append 最后 flush/fsync，并非跨库事务。可研究由现有执行者及时记录输入，但所有准备、压缩及非协作等待路径仍需验证。 |
| E-012 | 上下文与权限按输入细化；code-supported | AF `agent/src/agent/tool_runtime/context.py:137`、`:228`；`agent/src/agent/conversation.py:3973`、`:5473` | 初始正文用于登记工具证据，已有 provider 接受边界。新输入需核对证据、附件、引用和来源；不能通过整轮重新初始化丢失现存命令和 Skill，也不能扩张旧操作的授权。 |
| E-013 | QQ 审批注销作用域；code-supported | AF `agent/src/agent/approvals/broker.py:90`；`agent_bridge/src/agent_bridge/protocols/im/approvals/service.py:220` | 当前路由注销可取消整轮审批，不能直接作为按回复段换端的操作。须将具体提案的来源与执行停止权限分别核对。 |
| E-014 | 普通插话保留既有审批；code-supported | 固定 Codex `session/mod.rs:3571`、`pending_input.rs:2019`、`turn_start.rs:3147`，见下列链接 | pending approval 等待具体回执；已派发工具在 steer 后继续收尾；原命令获批后按原 item 执行。三项与控制流程共同支持保留审批结论，没有找到三动作合一的测试。AF 将补该组合回归。 |
| E-015 | 显式停止关闭待审批；code-supported | 固定 Codex `turn_interrupt.rs:320`，见下列链接 | 官方端到端测试覆盖审批 resolved、turn interrupted、trace aborted，以及重启历史中命令 declined；本次只阅读测试，没有执行。 |
| E-016 | AF 可保留审批并接收输入；code-supported | AF `agent/src/agent/approvals/broker.py:325`、`:363`、`:485`；`agent/src/agent/tool_runtime/executor.py:205` | 审批等待位于工具线程，owner 轮询等待结果可承担收件检查点；已有按提案决定和按条件取消基础。输入修订不应作为既有提案失效版本。 |

### 实现和验证记录

| ID | 证据与状态 | 观察范围及复查入口 |
| --- | --- | --- |
| E-017 | 模型输入候选与正式复核，`controlled-comparison / confirmed` | 基线和独立候选五个场景各捕获两次请求，两版共 20 个。正式实现对同样的五个场景重新捕获十个完整请求，实际和候选的 SHA-256 同为 `1a07e8f25bbe51ae28ca0014cf53267b71761d3d23599da2c4e2f3dd29d98a8c`。比较位置为提供方序列化前的 ModelRequest。见[夹具说明](artifacts/prompt-v1/README.md)及[正式入口结果](artifacts/prompt-production-v1/verification.json)。 |
| E-018 | 收件和持久恢复，`runtime-observed / confirmed` | 临时 JSONL 与 SQLite 场景覆盖稳定 ID 回执、确认丢失、重启后的已收未处理输入、旧运行显式继续、原附件草稿过期后重试及恢复时的工具顺序。复查测试为 [test_human_input.py](../../../agent_bridge/tests/test_human_input.py)、[test_runtime_steering.py](../../../agent/tests/test_runtime_steering.py)、[test_steering_history.py](../../../agent/tests/test_steering_history.py)。 |
| E-019 | 模型抢占、工具及审批，`runtime-observed / confirmed` | 正式 Conversation 结合可控的本地模型和工具。生成被抢占后保留可见前缀。工具等待时三条补充先获接收确认，结果先于新输入进入模型。原提案在插话后保持待审批，正式批准后计算器执行一次。派发前中止场景执行零次，模型得到已确认文案。见[执行回归](../../../agent/tests/test_conversation_steering.py)、[提供方取消回归](../../../llm_providers/tests/test_sampling_interruption.py)及 E-017 的分场景计数。 |
| E-020 | 桌面发送与时间线，`controlled-comparison / confirmed` | 两个会话 store 专项文件共 123 项通过。Composer、分段投影和恢复检查覆盖独立发送及停止、三条连发、旧工具结果归属、重复确认和按消息找回失败草稿。最终 frontend 阶段 203 个测试文件共 1674 项通过，含 lint、设计规则、类型检查、构建。复查[输入框](../../../frontend/src/pages/chat/components/Composer.interjection.test.ts)及[时间线](../../../frontend/src/stores/chatTimeline.test.ts)测试。真实桌面观察独立记录。 |
| E-021 | QQ 换端、绑定和原审批，`runtime-observed / confirmed` | 用正式服务、Runtime 和 QQ 替身记录同一运行的三次模型决策，桌面→QQ→桌面时 QQ 仅接收属于自己的那段回复。另有改绑后拒绝旧消息及保留原 QQ 提案的回归。见[换端](../../../agent_bridge/tests/test_im_steering.py)、[入站](../../../agent_bridge/tests/test_im_runtime_inbound.py)、[审批](../../../agent_bridge/tests/test_im_approvals.py)。真实 QQ 网络投递未执行。 |
| E-022 | 记忆与压缩的来源边界，`runtime-observed / confirmed` | 五组专项 71 项通过。按 UUID 可读真人原话和引用，工具行动证据按已采纳检查点筛选。模型压缩的业务边界不会越过尚未纳入的新输入，折叠与再次恢复保留已验证的来源。见[记忆投影](../../../agent/tests/test_memory_feed.py)、[来源读取](../../../agent/tests/test_memory_maintenance.py)、[压缩检查点](../../../agent/tests/test_context_checkpoints.py)。 |
| E-023 | 原生检查与打包影响，`confirmed` | Windows 本地 Rust 阶段 375 项通过、2 项忽略，release 配置检查通过。冻结 runtime 依据实际 diff 分类为 standard，静态导入模块由原收集规则覆盖，未增加依赖、资源类型、动态导入或原生加载路径。未执行安装矩阵。 |
| E-024 | Tauri 发送、停止和恢复，`product-e2e / confirmed` | Windows x64 真实桌面窗口、正式 Bridge、隔离存储与本地固定模型。回车和点击发送均可用，原消息及连续三条补充归属同一运行，各纳入一次，最后一次模型请求包含四条输入。生成被抢占和显式停止后保留可见前缀。刷新前后 12 行时间线一致。Bridge 重启后重载 UI 并分页读取，16 行持久记录一致，含一条已收未纳入的消息，未自动重放模型。观测范围、运行身份和源码摘要见[桌面报告](artifacts/desktop-verification.json)。 |

### 完整检查

最终刷新 `origin/main` 后，`git rev-list --left-right --count HEAD...origin/main` 输出 `0 0`。三阶段在同一 Windows 工作树的本地改动上执行。

| 命令与配置 | 实跑结果 |
| --- | --- |
| `.\scripts\check\run.ps1 --stage backend -p no_external_http`，`PYTHONPATH` 指向仓库的 `scripts/test` | 退出码 0。5154 项通过、6 项跳过，pytest 记录 23 条警告。mypy 检查 1013 个源文件，格式检查覆盖 1242 个文件，lint 通过。httpx、LiteLLM 和 bilibili 库产生了警告或退出清理消息，未导致阶段失败。桌面夹具格式整理后另行复跑 lint，通过。 |
| `.\scripts\check\run.ps1 --stage frontend` | 退出码 0。203 个测试文件共 1674 项通过，lint、设计规则、TypeScript 检查和生产构建通过。 |
| `.\scripts\check\run.ps1 --stage rust` | 退出码 0。375 项通过，2 项忽略，release 配置检查通过。 |

前端和 Rust 门禁通过后，后续调整仅涉及桌面验证夹具的格式和注释，未改变这两个阶段的产品代码和构建输入，沿用已实跑结果。桌面首次探针使用了旧夹具，已从流式等待证据中排除。夹具改为在识别真人输入时跳过宿主提供的环境说明，通过离线自检后重新执行 E-024。停止竞争中有一条输入两次收到 HTTP 503，未收到接收确认，未计入持久收件保证。报告同时保留实际执行版和格式整理后夹具的摘要，以便复查。

## Codex 固定来源

- E-009 接收契约与次序：[turn_input.rs](https://github.com/openai/codex/blob/8b2a4a40a9fd10b7371ceaaf4d9b3d2cdcdef4df/codex-rs/core/src/session/turn_input.rs#L1-L15)、[入队](https://github.com/openai/codex/blob/8b2a4a40a9fd10b7371ceaaf4d9b3d2cdcdef4df/codex-rs/core/src/session/turn_input.rs#L1142-L1173)。
- E-009 生成与工具派发：[采样循环](https://github.com/openai/codex/blob/8b2a4a40a9fd10b7371ceaaf4d9b3d2cdcdef4df/codex-rs/core/src/session/turn.rs#L3307-L3358)、[旧调用边界](https://github.com/openai/codex/blob/8b2a4a40a9fd10b7371ceaaf4d9b3d2cdcdef4df/codex-rs/core/src/session/turn.rs#L3504-L3515)、[在途结果](https://github.com/openai/codex/blob/8b2a4a40a9fd10b7371ceaaf4d9b3d2cdcdef4df/codex-rs/core/src/session/turn.rs#L3078-L3099)。
- E-009 测试事实：[生成抢占](https://github.com/openai/codex/blob/8b2a4a40a9fd10b7371ceaaf4d9b3d2cdcdef4df/codex-rs/core/tests/suite/pending_input.rs#L1753-L1785)、[工具运行时连续输入](https://github.com/openai/codex/blob/8b2a4a40a9fd10b7371ceaaf4d9b3d2cdcdef4df/codex-rs/core/tests/suite/pending_input.rs#L1983-L2087)。
- E-009 具体审批提案：[command_approval.rs](https://github.com/openai/codex/blob/8b2a4a40a9fd10b7371ceaaf4d9b3d2cdcdef4df/codex-rs/core/src/session/command_approval.rs#L129-L179)。插话不自动构成审批，提案随其具体调用生命周期收尾；E-014、E-015 补齐普通插话与停止的区别。
- E-010 [TUI 提交衔接](https://github.com/openai/codex/blob/8b2a4a40a9fd10b7371ceaaf4d9b3d2cdcdef4df/codex-rs/tui/src/app_server_session/user_message_submission.rs#L224-L339)。
- E-014 [等待原审批回执](https://github.com/openai/codex/blob/8b2a4a40a9fd10b7371ceaaf4d9b3d2cdcdef4df/codex-rs/core/src/session/mod.rs#L3571-L3611)、[原命令获批后执行](https://github.com/openai/codex/blob/8b2a4a40a9fd10b7371ceaaf4d9b3d2cdcdef4df/codex-rs/app-server/tests/suite/v2/turn_start.rs#L3147-L3246)、[工具期间的插话](https://github.com/openai/codex/blob/8b2a4a40a9fd10b7371ceaaf4d9b3d2cdcdef4df/codex-rs/core/tests/suite/pending_input.rs#L2019-L2077)。
- E-015 [停止关闭待审批的端到端测试](https://github.com/openai/codex/blob/8b2a4a40a9fd10b7371ceaaf4d9b3d2cdcdef4df/codex-rs/app-server/tests/suite/v2/turn_interrupt.rs#L320-L401)、[原审批 ID 的决定匹配](https://github.com/openai/codex/blob/8b2a4a40a9fd10b7371ceaaf4d9b3d2cdcdef4df/codex-rs/core/src/session/mod.rs#L4115-L4136)。

后台 cell 的晚到审批与 V2 子 Agent 的 SamplingInterrupt 有独立条件，不用于定义 AF 普通前台审批。相关边界分别见 [后台 cell 测试](https://github.com/openai/codex/blob/8b2a4a40a9fd10b7371ceaaf4d9b3d2cdcdef4df/codex-rs/app-server/tests/suite/v2/turn_interrupt.rs#L425-L495) 与 [子 Agent 启用条件](https://github.com/openai/codex/blob/8b2a4a40a9fd10b7371ceaaf4d9b3d2cdcdef4df/codex-rs/core/src/session/sampling_interrupt.rs#L26-L31)。

## 未决问题与下一项证据

| 问题 | 下一项有区分力的核对 | 当前状态 |
| --- | --- | --- |
| 已收未处理的恢复和原审批是否有机制证据 | 已比较临时会话存储、真实审批机制、执行计数和假模型请求 | E-018、E-019 已覆盖上述固定场景。 |
| 跨端的回复与审批分别属于哪条消息 | 观测替身的实际外发和原提案身份 | E-021 固定场景已验证。真实 QQ 未实测。 |
| 具体输入装配是否与样例相符 | 比较正式入口十个完整请求与候选 | E-017 已逐项复核。正确理解自然语言纠正与进度追问仍有真实模型验证缺口。 |
| 是否满足整体交付条件 | Windows 受影响阶段和真实桌面检查均已完成，用户验收待确认 | 见 [progress.md](progress.md)及[桌面报告](artifacts/desktop-verification.json)。 |

## 决策影响

E-001 至 E-007 支持共用设施和兼容范围；E-008 至 E-012 支持收件、采样与持久事实的边界；E-013 至 E-016 支持保留原审批并分离回复路由的修订。具体实施约定由 design.md 承载，本索引只维护来源和证据局限。

## Artifact 与对账

基线核查按固定 commit 和公开链接复查。E-017 的完整本地请求通过夹具重建，仓库保留 [差异和摘要](artifacts/prompt-v1/checksums.json)、[正式复现说明](artifacts/prompt-production-v1/README.md)和分场景计数。E-018 至 E-022 使用隔离数据和脚本化响应。E-024 记录同一套产品服务在 Tauri 中的观测结果。真实 LLM 和 QQ 网络未调用，用户验收由交付进度记录。

| 日期 | 对账结果 |
| --- | --- |
| 2026-11-29 | 需求已获确认，工作分支已占号；证据均为只读核查。产品代码未修改，方案与实现验证均未完成。 |
| 2026-11-29 | 审批专项补查完成；用户认可其余方案并要求该处对齐参考实现，需求与方案已同步修订。代码、真实模型和运行态验证尚未开始；原有“统一撤销审批”候选不采用。 |
| 2026-11-29 | 汇总实施阶段 E-017 至 E-023。用户明确采用新增的工具中止结果原文，合成测试样例由开发侧核对。 |
| 2026-11-29 | 核对 Windows backend、frontend 和 Rust 三阶段结果，增加 E-024 真实桌面报告。最终验收待用户确认。 |
