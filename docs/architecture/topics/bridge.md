# Bridge 如何收件、传递进度和补回断线期间的消息

桌面发送后断线，先分清失去的是哪一次响应。**收件响应丢失**，用原消息查回执。**回复增量中断**，按回执中的 `ownerRunId` 查执行快照和事件。**Bridge 已重启**，从会话历史核对保存了哪些输入、回复和终态。三条路径需要的身份和能恢复的内容各不相同。

## 一条普通桌面消息经过哪些连接？

下图以新执行正常回复为例。[调度器][py:RunScheduler.submit]在入队、开始执行时就会[发布运行快照][py:ListenerRegistry.publish_run_change]。这些 `run_changed` 可以早于收件，不计入 `run_event` 的补读序号。收件 HTTP 请求和订阅连接独立，客户端收到回执和增量的先后顺序没有保证。

```mermaid
sequenceDiagram
    participant UI as 聊天窗口
    participant Native as Tauri 订阅者
    participant Bridge as Bridge 路由
    participant Runtime as 请求服务与执行者
    participant Store as 会话存储
    participant Push as 运行事件与订阅分发
    Native->>Bridge: GET /push/subscribe 并指定 kinds
    Bridge-->>Native: 心跳
    UI->>Bridge: POST /ag-ui/input
    Bridge->>Runtime: 按会话和消息核对请求
    Runtime->>Push: 依次发布 queued 和 running 快照
    Push-->>Bridge: run_changed
    Bridge-->>Native: SSE push
    Native-->>UI: 更新运行状态
    Runtime->>Store: 保存 user_input_received
    Store-->>Runtime: 确认原消息与所属执行
    par 回应提交者
        Runtime-->>Bridge: 返回收件凭据
        Bridge-->>UI: messageId 和 ownerRunId
    and 传递对话增量
        Runtime->>Push: 记录运行事件并向订阅者分发
        Push-->>Bridge: run_event
        Bridge-->>Native: SSE push
        Native-->>UI: 对应窗口事件
    end
    opt 发现运行事件缺口
        UI->>Bridge: 查 runtime-snapshot 和该执行的 events
        Bridge-->>UI: 实例、快照和仍保留的事件
        UI->>Bridge: 如缺口仍在，重读 history
    end
```

[桌面请求][chat-inputs]把 `threadId` 映射到持久会话 ID，末条用户消息的 ID 标识这条输入。客户端提交的 `runId` 是建议值。[请求服务][py:SessionRequestService.receive_human]可将插话交给已有执行，也可另选执行 ID。回执的 `accepted` 只确认收件。[执行交接][execution]和[模型实际采纳][meaning]分别有自己的证据。

## 哪些服务已经可以接单？

[进程入口][py:main]按[监听设置][py:BridgeSettings]默认绑定本机回环地址，把受控关闭回调接到服务器退出信号。[应用工厂][py:create_app]解析运行配置，并行预载模型客户端模块。[运行时装配][py:build_runtime]为本次启动生成 Bridge 实例身份，组装持久会话管理器、临时会话存储、模型与工具工厂、审批和记忆等依赖。[执行运行时][py:build_agent_runtime]与会话管理操作共用同一套会话互斥保护。普通桌面、[IM 入站][im]和[定时任务][scheduling]复用同一个请求服务，各自保留输入与投递语义。

[路由注册][py:create_app_with_runtime]把两套聊天协议、会话管理、运行控制、推送和各业务路由接到同一应用。IM 需要已装配的接入注册表，记忆检查和开发触发器各有启用条件。生命周期、迁移、运行凭据等内部路由仅在提供管理令牌时注册。服务由谁启动、如何核验构建身份，见[桌面实例与本机服务][desktop]。

| 观察点 | 可以据此判断的状态 |
| --- | --- |
| [应用启动与关闭][py:_make_lifespan] | 开放服务前先恢复未完成的删除，再启动执行运行时等服务。工具事务核对、附件整理、驻留维护可在后台继续。通知和定时任务恢复失败时分别退避重试，定时分派要等自身恢复完成且运行时仍接单。 |
| `GET /healthz` | HTTP 路由能回应。即使[缺少模型凭据][py:test_runtime_starts_without_llm_credentials_for_local_control_plane]，本地管理功能也能启动。 |
| [受控就绪查询][py:BridgeLifecycleController.readiness] | `/internal/lifecycle/readiness` 校验管理令牌，返回服务构建身份、运行实例和 `accepting`。已停止接单时可返回 `not_ready`。后台恢复进度与模型连通性另查。 |
| [受控退出][py:BridgeLifecycleController.shutdown] | 等[调度器排空工作][execution]，超时返回 409，只有成功排空并且回调可用时才触发退出。应用退出时等待后台恢复与维护收尾，停止分派、投递、IM 和执行等服务，再[关闭共享资源][py:BridgeRuntime.close]。 |

## 同一句话从不同入口进来，历史和回包有什么区别？

| 入口 | 历史和输入来源 | 调用方收到什么 |
| --- | --- | --- |
| [普通收件][ag-ui] `POST /ag-ui/input` | [AG-UI 解码][py:decode_run_agent_input]只取末条用户消息，历史由服务端提供。允许只有附件或引用。图片和文档使用本机托管草稿，引用和技能另行校验。 | JSON 收件凭据。按会话和消息查 `GET /v1/sessions/{id}/inputs/{messageId}` 可以找回已确认收件。 |
| 启动收件 `POST /ag-ui/input/targeted` | 仅普通文字，明确新建或指定旧会话创建时间。 | 收件凭据还带会话创建时间。携原请求调用 `POST /ag-ui/input/targeted/receipt` 时，服务限时等待同消息的提交结束，再[核对创建身份和请求指纹][py:SessionRequestService.lookup_target_input]。此查询只读。 |
| 独立执行 `POST /ag-ui/run` | [按执行提交][py:SessionRequestService.submit]，保留服务器历史，拒绝启动目标约束。重复提交已登记的执行 ID 会收到 409。 | 默认以 SSE 传递本次执行。指定 `enqueue=true` 后，执行可独立于连接继续，返回 202 和当时的执行快照。 |
| [OpenAI 兼容请求][openai] `POST /v1/chat/completions` | 未指定会话时，[过滤后的客户端历史][py:decode_chat_completion_request]写入[临时会话][py:SessionBridge.start_transient]，会话日志不落盘。携带 `X-Agent-Friend-Session-Id` 时先查[可用会话][py:SessionBridge.session_exists]，缺失或内部会话返回 404。通过后[绑定持久历史][py:SessionBridge.bind_persistent]，只采用请求中的最新用户输入。 | 按 `stream` 返回文本增量 SSE 或汇总 JSON。响应的 `chatcmpl-` ID 只标识本次回包。 |

OpenAI 解码保留用户和助手消息，要求最后一条保留消息是非空用户输入。多段内容只拼接文本。服务端负责系统指令和工具执行，忽略客户端的系统、工具消息。[语音通话][voice]的追踪 ID、通话 ID 和可解析的轮次头共同选择通话入口，单传会话 ID 仍走文本。

**收件未确认时如何重试？** 业务解码错误通常返回 400，目标或请求冲突返回 409，`503 input_unconfirmed` 表示写入结果待核实。[客户端回查][transport]优先采用已确认凭据。同样查到 404，普通收件和[启动首发][performance]的新建请求处理不同。补交条件见[会话写入与恢复][persistence]。

**怎样把 HTTP 错误与存储耗时对上？** [请求观测中间件][py:RequestObservationMiddleware]给每次 HTTP 请求分配独立 ID，写入响应头 `x-agent-friend-request-id`，用它关联路由模板、响应开始与结束时间、字节数和会话存储观测。重查回执会获得另一个请求 ID，输入仍沿用原消息 ID。

### 流开了以后怎样判断结果？

- [AG-UI 编码][py:encode_stream]先发 `RUN_STARTED`，再按消息身份传递文本、工具调用与结果、图片和阶段等事件。开始帧可早于实际执行。带句柄时还返回实例身份和输入接受状态。终态失败走 `RUN_ERROR`，取消走带 `outcome=cancelled` 的 `RUN_FINISHED`。仅凭 HTTP 200 或流关闭无法判定成功。
- [OpenAI 流式编码][py:encode_streaming]只输出助手文本及协议控制信息。工具过程留在服务端。普通流中途失败发送错误对象再发 `[DONE]`，通话流则发送可朗读的兜底文本并正常封帧。两者都可能已有部分文本。[非流式响应][py:encode_nonstreaming]在返回前汇总文本，解码、装配和非流式编码的已处理错误走 HTTP 错误响应。[异常映射][py:map_exception]提供错误码、文案和适用的恢复信息。
- **断开哪个连接很重要。** 推送订阅断开只注销订阅者。[主消费者退出][py:RunHandle.abandon_consumer]按请求策略处理。普通收件由服务端消费，运行时承接的 AG-UI 执行、编辑和继续可脱离消费者，OpenAI 使用默认取消策略。停止指定桌面执行走[独立取消接口][runs]，受理之后还要等[执行结算][execution]。
- [人格编辑][persona]使用固定的 `threadId` 和独立会话管理器，直接编码对话流。它不经过普通聊天的运行句柄和增量补读路径。

## 打开会话时，该查哪组 REST 数据？

[会话路由][meta]按读者拆分信息。以下路径相对 `/v1/sessions/{id}`，列表和运行查询另列。

| 想确认的事实 | 读取入口及边界 |
| --- | --- |
| 导航和输入条件 | `/v1/sessions?navigation=true` 省略执行配置。`/composer` 读取创建时间、模型、审批模式、导航可见性与只读标记。内部会话可供查看，拒绝普通执行预热。 |
| 对话内容 | `/history` 返回活动历史窗口、修订号、历史游标与世代。[向前翻页][history]时带回 `before` 和 `history_epoch`。命中[历史已变化][py:read_session]的 409 时重开窗口。详情的 `view=active` 也支持分页，默认 `full` 同时返回历史事件和活动事件。 |
| 哪些内容能显示 | [聊天展示投影][py:display_event]把收件转换为用户消息，去除上下文计量信息。即使读取完整详情，[供应商推理续接数据][py:public_reasoning_payload]也只保留允许公开的元信息与计数。诊断导出另走 `/diagnostics` 或有界的 [NDJSON 流][py:stream_session_records]。 |
| 预热和驻留 | `/prepare` 管理执行准备。`/usage` 的 SSE 连接各持一个使用凭据，断开只释放本连接的凭据。 |
| 仍在执行或等审批吗 | [运行路由][runs]的 `/runtime-snapshot` 汇集当前实例、会话驻留状态、执行、待审批与命令进程，正文另查历史。`/requests` 查请求账本，普通输入的逐条收件查上面的消息接口。审批、通知各有[审批查询][approvals]和[通知快照][notifications]。 |

编辑重发与显式继续由会话路由校验原目标，随后返回 AG-UI 流。改名、归档、删除和配置变更各自交给会话管理器等对应服务，变更通过[会话修订通知][py:SessionChangeBroker.record_change]使[已有视图][frontend]失效。修订分配或发布失败会记录日志，漏收通知时仍须核对持久记录。

## 推送经过哪些窗口？断线后能补到哪里？

[订阅端点][push]按 `kinds` 注册独立订阅者。默认只收 `agent_turn,user_turn`。连接建立和空闲时发送心跳。[事件分发][py:ListenerRegistry.fan_out_event]先把带执行 ID 的事件记入进程内的运行事件日志（run journal），再按订阅类别分发。用户执行和以 `conversation` 呈现的系统执行可逐条推送 `run_event`。整轮事件按订阅者、会话和执行累积，在[执行结束][py:ListenerRegistry.finish_run]时发送。中途加入的订阅者只能积累加入后的事件。正式装配下 `ambient` 展示交给通知服务，避免同一内容再次按整轮弹出。

- [Tauri 订阅者][native]显式订阅增量和状态变化。聊天窗口接收 `run_event`、`run_changed`、`session_changed`、审批、进程和定时任务等事件。通知变更交给原生提示音处理和气泡窗口，整轮 `agent_turn` 送到气泡与桌宠窗口。心跳留在原生层。慢订阅者超出队列、待投递回调或整轮缓存上限会被断开。原生订阅者退避重连，成功后分别通知聊天和气泡窗口校准。
- [Web 普通聊天][transport]收到收件凭据后按所属执行轮询，先取快照再取事件，处理最后一批事件后再应用终态。观察只在原会话和原实例有效，失去确认时见[窗口校准][frontend]。[编辑与继续][conversation]在 Web 直接应用响应流，在 Tauri 读取响应状态并以原生推送更新正文，避免重复追加。

| 序号 | 有效范围与用法 |
| --- | --- |
| `seq` | 单次订阅内各类推送共用，重连后重新计数。一个窗口只收到其中一部分，跳号不足以证明该执行丢了文本。 |
| `run_event_seq` | 同实例、同会话、同执行内的事件顺序。对应[运行日志][py:ListenerRegistry.run_event_journal]记录的 `event_seq`。 |
| `version` | 单次执行快照的版本，防止过期状态覆盖新状态。 |
| `revision` | 会话的持久修订号，提示列表或详情重读。历史分页另用 `history_epoch`，执行补读另用 `afterSeq`。 |

例如已应用第 12 条运行事件，下一条收到第 15 条。[桌面同步][sync]暂存重连期间的运行推送，查询会话运行快照并核对 Bridge 实例。对同实例的活动执行请求 `GET /v1/runs/{runId}/events?afterSeq=12`。核对实例、会话和执行后，按事件序号补读，再合入暂存推送，已经应用的第 15 条只展示一次。

**日志有容量上限。** 即使 `truncated=true`，只要首条仍是第 13 条，就能补齐。首条已是第 14 条时，`gap_before_requested_seq=true`，同步层转而刷新当前会话历史。尚无视图的非当前会话不会提前消耗增量游标。终态快照过期或超出保留数量时，[执行运行时][py:AgentRuntime]同时淘汰对应日志。日志缺失可能返回 404，快照与日志的实例不一致返回 409。跨实例无法沿用旧游标，重读持久历史只能恢复已保存的内容。

## 可复查的边界

- [恢复中退出][py:test_shutdown_during_recovery_never_starts_the_dispatcher]与[受控关闭][py:test_shutdown_calls_callback_only_after_successful_drain]覆盖定时分派和退出时机。
- [启动目标校验与重复提交][startup-tests]、[普通收件丢失响应][py:test_input_receipts_survive_lost_ack_and_expired_draft]和[两种 OpenAI 会话模式及流内错误][openai-tests]区分请求入口。
- [AG-UI 接受状态和原始身份][py:test_run_error_serializes_input_acceptance_and_exact_identity]、[完整详情中的推理数据过滤][py:TestGetSessionEndpoint.test_provider_reasoning_state_is_redacted_from_rest]和[历史页失效][history-tests]覆盖各自出口。
- [无订阅者仍可补读与截断判断][journal-tests]、[慢订阅者上限][memory-tests]、[运行路由与取消范围][run-tests]、[桌面重连去重][sync-tests]及[Web 轮询与桌面推送][conversation-tests]覆盖传输和恢复。

[py:RunScheduler.submit]: ../../../agent/src/agent/runtime/scheduler.py
[py:ListenerRegistry.publish_run_change]: ../../../agent/src/agent/runtime/listeners.py
[chat-inputs]: ../../../frontend/src/services/api/chatInputs.ts
[py:SessionRequestService.receive_human]: ../../../agent_bridge/src/agent_bridge/session_requests/service.py
[execution]: execution-lifecycle.md
[meaning]: session-semantics.md
[py:main]: ../../../agent_bridge/src/agent_bridge/__main__.py
[py:BridgeSettings]: ../../../agent_bridge/src/agent_bridge/settings.py
[im]: im.md
[scheduling]: scheduling.md
[desktop]: desktop-runtime.md
[voice]: voice.md
[frontend]: frontend-state.md
[py:create_app]: ../../../agent_bridge/src/agent_bridge/app.py
[py:build_runtime]: ../../../agent_bridge/src/agent_bridge/assembly.py
[py:build_agent_runtime]: ../../../agent_bridge/src/agent_bridge/agent_runtime_factory.py
[py:create_app_with_runtime]: ../../../agent_bridge/src/agent_bridge/app.py
[py:_make_lifespan]: ../../../agent_bridge/src/agent_bridge/app.py
[py:test_runtime_starts_without_llm_credentials_for_local_control_plane]: ../../../agent_bridge/tests/test_assembly.py
[py:BridgeLifecycleController.readiness]: ../../../agent_bridge/src/agent_bridge/lifecycle.py
[py:BridgeLifecycleController.shutdown]: ../../../agent_bridge/src/agent_bridge/lifecycle.py
[py:BridgeRuntime.close]: ../../../agent_bridge/src/agent_bridge/assembly.py
[ag-ui]: ../../../agent_bridge/src/agent_bridge/protocols/ag_ui/routes.py
[py:decode_run_agent_input]: ../../../agent_bridge/src/agent_bridge/protocols/ag_ui/decoders.py
[py:SessionRequestService.lookup_target_input]: ../../../agent_bridge/src/agent_bridge/session_requests/service.py
[py:SessionRequestService.submit]: ../../../agent_bridge/src/agent_bridge/session_requests/service.py
[openai]: ../../../agent_bridge/src/agent_bridge/protocols/openai/routes.py
[py:decode_chat_completion_request]: ../../../agent_bridge/src/agent_bridge/protocols/openai/decoders.py
[py:SessionBridge.start_transient]: ../../../agent_bridge/src/agent_bridge/session_bridge.py
[py:SessionBridge.session_exists]: ../../../agent_bridge/src/agent_bridge/session_bridge.py
[py:SessionBridge.bind_persistent]: ../../../agent_bridge/src/agent_bridge/session_bridge.py
[transport]: ../../../frontend/src/stores/chatInputTransport.ts
[py:RequestObservationMiddleware]: ../../../agent_bridge/src/agent_bridge/request_observation.py
[persistence]: session-persistence.md
[performance]: data-access-performance.md
[py:encode_stream]: ../../../agent_bridge/src/agent_bridge/protocols/ag_ui/encoders.py
[py:encode_streaming]: ../../../agent_bridge/src/agent_bridge/protocols/openai/encoders.py
[py:encode_nonstreaming]: ../../../agent_bridge/src/agent_bridge/protocols/openai/encoders.py
[py:map_exception]: ../../../agent_bridge/src/agent_bridge/errors.py
[py:RunHandle.abandon_consumer]: ../../../agent/src/agent/runtime/models.py
[runs]: ../../../agent_bridge/src/agent_bridge/routes/runs.py
[persona]: ../../../agent_bridge/src/agent_bridge/routes/persona.py
[meta]: ../../../agent_bridge/src/agent_bridge/routes/meta.py
[py:read_session]: ../../../agent_bridge/src/agent_bridge/routes/session_reads.py
[py:display_event]: ../../../agent/src/agent/sessions/read_views/display.py
[py:public_reasoning_payload]: ../../../agent/src/agent/sessions/read_views/display.py
[py:stream_session_records]: ../../../agent_bridge/src/agent_bridge/routes/session_reads.py
[approvals]: ../../../agent_bridge/src/agent_bridge/routes/approvals.py
[notifications]: ../../../agent_bridge/src/agent_bridge/routes/notifications.py
[py:SessionChangeBroker.record_change]: ../../../agent/src/agent/sessions/changes.py
[push]: ../../../agent_bridge/src/agent_bridge/push/__init__.py
[py:ListenerRegistry.fan_out_event]: ../../../agent/src/agent/runtime/listeners.py
[py:ListenerRegistry.finish_run]: ../../../agent/src/agent/runtime/listeners.py
[native]: ../../../frontend/src-tauri/src/push_subscriber.rs
[conversation]: ../../../frontend/src/stores/conversation.ts
[py:ListenerRegistry.run_event_journal]: ../../../agent/src/agent/runtime/listeners.py
[sync]: ../../../frontend/src/stores/sessionSync.ts
[py:AgentRuntime]: ../../../agent/src/agent/runtime/__init__.py
[py:test_shutdown_during_recovery_never_starts_the_dispatcher]: ../../../agent_bridge/tests/test_lifecycle.py
[py:test_shutdown_calls_callback_only_after_successful_drain]: ../../../agent_bridge/tests/test_lifecycle.py
[startup-tests]: ../../../agent_bridge/tests/test_startup_input_target.py
[py:test_input_receipts_survive_lost_ack_and_expired_draft]: ../../../agent_bridge/tests/test_human_input.py
[openai-tests]: ../../../agent_bridge/tests/test_openai_routes.py
[py:test_run_error_serializes_input_acceptance_and_exact_identity]: ../../../agent_bridge/tests/test_ag_ui_encoders.py
[py:TestGetSessionEndpoint.test_provider_reasoning_state_is_redacted_from_rest]: ../../../agent_bridge/tests/test_meta_channel_routes.py
[history-tests]: ../../../agent_bridge/tests/test_session_history_pages.py
[journal-tests]: ../../../agent/tests/test_run_event_journal.py
[memory-tests]: ../../../agent/tests/test_listener_memory.py
[run-tests]: ../../../agent_bridge/tests/test_run_routes.py
[sync-tests]: ../../../frontend/src/stores/sessionSync.test.ts
[conversation-tests]: ../../../frontend/src/stores/conversation.test.ts
[history]: history-access.md
