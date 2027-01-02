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
    Bridge-->>Native: 响应头标明实例，随后发送心跳
    UI->>Bridge: POST /ag-ui/input/targeted
    Bridge->>Runtime: 按会话和消息核对请求
    Runtime->>Push: 依次发布 queued 和 running 快照
    Push-->>Bridge: run_changed
    Bridge-->>Native: SSE push
    Native-->>UI: 更新运行状态
    Runtime->>Store: 保存 user_input_received
    Store-->>Runtime: 确认原消息与所属执行
    par 回应提交者
        Runtime-->>Bridge: 返回收件凭据
        Bridge-->>UI: messageId、ownerRunId 和 sessionCreatedAt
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
| [受控就绪查询][py:BridgeLifecycleController.readiness] | `/internal/lifecycle/readiness` 校验管理令牌，返回服务构建身份、运行实例和 `accepting`。已停止接单时可返回 `not_ready`。[迁移管理实例][migration]返回 `maintenance` 和 `accepting=false`，只注册生命周期与迁移路由，不提供 `/healthz`。 |
| [受控退出][py:BridgeLifecycleController.shutdown] | 等[调度器排空工作][execution]，超时返回 409，只有成功排空并且回调可用时才触发退出。配置重启超时后能否恢复接收由[桌面主管与原实例][desktop]共同核实。应用退出时撤销恢复资格，等待后台恢复与维护收尾，停止分派、投递、IM 和执行等服务，核对工作线程退出后[关闭共享资源][py:BridgeRuntime.close]。 |

## 对话里要求更新，什么时候能重启？

桌面聊天和本人 QQ 共用[本机更新工具][py:AppUpdateRelay.invoke]。Bridge [核对请求来源][py:UpdateOrigin.capture]，将会话、执行和工具调用关联到本轮已采纳的真人输入。QQ 还要核对原绑定。安装请求锁定目标版本。内心活动、定时任务和历史引用都不能代替用户授权。

`app_update_requested` 只提醒[原生订阅者][native]来取请求。首次连接和重连时，[宿主][update-host]也会同步更新快照并补查待办。[内部接口][py:register_routes]核对管理令牌和 Bridge 实例，每个请求只领取一次。完成回执丢失时可重送回执，执行结果不明时先查状态。宿主快照按更新服务自己的 `revision` 取新值，供[内心活动][companion]读取有效事件。

工具返回 `accepted` 只表示宿主已受理。[交接前复核][py:AppUpdateRelay.install_status]要求原输入仍有效、本轮正常结束且工具执行后的最终回复已落盘。QQ 还要确认原绑定的这段回复已发出。实例替换、目标变化、取消或超时都会使原请求失效。

应用运行期间，手动安装和锁屏自动安装都要通过[服务检查][py:BridgeUpdateGuard.check]。检查绑定本次安装尝试、服务实例和启动代次。准备阶段暂停接收新工作，交接前再次核对执行、审批、命令、收件、投递和调度。遇到阻塞或状态未知时推迟，撤销或超时释放本次占用。锁屏自动安装另查近期交互和即将到期的工作。启动时安装、服务退出与升级结果见[构建、安装与更新][packaging]。

## 同一句话从不同入口进来，历史和回包有什么区别？

| 入口 | 历史和输入来源 | 调用方收到什么 |
| --- | --- | --- |
| [桌面收件][ag-ui] `POST /ag-ui/input/targeted` | 明确新建或指定原会话创建时间。[AG-UI 解码][py:decode_run_agent_input]只取末条用户消息，历史由服务端提供。`inputTarget.purpose=ordinary` 允许附件、引用与技能，图片和文档使用本机托管草稿。[启动首发][performance]沿用不带用途的纯文字格式。 | JSON 回执包含原会话创建时间。携原请求调用 `POST /ag-ui/input/targeted/receipt` 只[核对创建身份和请求指纹][py:SessionRequestService.lookup_target_input]，不提交。 |
| 兼容入口 `POST /ag-ui/input` | 仍接受不带目标的请求。 | `GET /v1/sessions/{id}/inputs/{messageId}` 仅按 ID 查收件，无法证明同名会话仍为原目标。 |
| 独立执行 `POST /ag-ui/run` | [按执行提交][py:SessionRequestService.submit]，保留服务器历史，拒绝 `inputTarget`。重复提交已登记的执行 ID 会收到 409。新执行 ID 引用已有消息时，按[原消息回放规则][replay]复核。 | 默认以 SSE 传递结果。指定 `enqueue=true` 后返回 202 和当时的快照。已知回放只按其请求 ID 查询、取消和读取事件。排队后才识别的回放会结束原等待状态，不向其他窗口广播一次新对话。 |
| [OpenAI 兼容请求][openai] `POST /v1/chat/completions` | 未指定会话时，[过滤后的客户端历史][py:decode_chat_completion_request]写入[临时会话][py:SessionBridge.start_transient]，会话日志不落盘。携带 `X-Agent-Friend-Session-Id` 时先查[可用会话][py:SessionBridge.session_exists]，缺失或内部会话返回 404。通过后[绑定持久历史][py:SessionBridge.bind_persistent]，只采用请求中的最新用户输入。 | 按 `stream` 返回文本增量 SSE 或汇总 JSON。响应的 `chatcmpl-` ID 只标识本次回包。 |

OpenAI 解码保留用户和助手消息，要求最后一条保留消息是非空用户输入。多段内容只拼接文本。服务端负责系统指令和工具执行，忽略客户端的系统、工具消息。[语音通话][voice]的追踪 ID、通话 ID 和可解析的轮次头共同选择通话入口，单传会话 ID 仍走文本。

**收件未确认时如何重试？** 业务解码错误通常返回 400，目标或请求冲突返回 409，`503 input_unconfirmed` 表示写入结果待核实。即使[停止已让提交请求返回][py:test_lookup_waits_for_writer_after_stop_has_released_the_http_caller]，原写入仍可能完成。回查按会话、消息[限时等原写入结束][py:HumanInputAdmissions.wait_for_write]。只有已核实身份和写入资格的已有会话返回的 `404 input_not_found` 才可作为[原样补交的依据][persistence]。新建目标不能凭 404 再创建。

**怎样把 HTTP 错误与存储耗时对上？** [请求观测中间件][py:RequestObservationMiddleware]给每次 HTTP 请求分配独立 ID，写入响应头 `x-agent-friend-request-id`，用它关联路由模板、响应开始与结束时间、字节数和会话存储观测。重查回执会获得另一个请求 ID，输入仍沿用原消息 ID。

### 流开了以后怎样判断结果？

- [AG-UI 编码][py:encode_stream]先发 `RUN_STARTED`，再按消息身份传递文本、工具调用与结果、图片和阶段等事件。开始帧可早于实际执行。带句柄时还返回实例身份和输入接受状态。终态失败走 `RUN_ERROR`，取消走带 `outcome=cancelled` 的 `RUN_FINISHED`。仅凭 HTTP 200 或流关闭无法判定成功。
- [OpenAI 流式编码][py:encode_streaming]只输出助手文本及协议控制信息。工具过程留在服务端。普通流中途失败发送错误对象再发 `[DONE]`，通话流则发送可朗读的兜底文本并正常封帧。两者都可能已有部分文本。[非流式响应][py:encode_nonstreaming]在返回前汇总文本，解码、装配和非流式编码的已处理错误走 HTTP 错误响应。[异常映射][py:map_exception]提供错误码、文案和适用的恢复信息。
- [人格编辑][persona]使用固定的 `threadId` 和独立会话管理器，直接编码对话流。它不经过普通聊天的运行句柄和增量补读路径。

### 首帧没收到或客户端读得慢，会挡住下一轮吗？

有运行句柄时，[响应层][py:BridgeStream]在发送响应头前就负责连接清理。首帧发送失败、等待正文时断开、HTTP 任务被取消都会[解绑主消费者][py:RunHandle.abandon_consumer]，唤醒阻塞的读写双方。后续处理取决于连接的用途。

| 断开的连接 | 对原执行的影响 |
| --- | --- |
| 普通收件的短回执、`enqueue=true` 的排队响应 | 执行不挂接主输出流，回执请求结束不取消执行。普通收件回执丢失按上文核对。 |
| 桌面 AG-UI、编辑重发、显式继续 | 后台继续执行。主动停止走[独立取消接口][runs]，受理之后仍要等[执行结算][execution]。 |
| OpenAI 兼容流、[通话代理][proxy] | 通话代理[关闭上游连接][py:TestAC4LLMProxySessionInject.test_downstream_disconnect_closes_open_upstream_response]。兼容流按原句柄请求取消，仍在排队时可撤下，不影响同会话的其他执行。 |
| 推送订阅 | 只注销当前订阅，重连后按下文核对缺口。 |

[主输出缓冲区][py:RunOutput]满时，生产者等待读取、停止或解绑。最后一条数据恰好填满缓冲区时，关闭无需再占一个位置。旧回复可以[等后继完成后再按序读完][py:test_terminal_publication_with_full_stream_does_not_block_successor]。

[连接超时][py:send_stream]只针对一次发送持续阻塞，或有积压却持续没有消费进展。模型思考、工具执行和等待审批期间没有待发数据时不计时。[持续慢读][py:test_idle_then_slow_but_progressing_delivers_every_delta_in_order]保留完整顺序。[超过停滞时限][py:test_no_progress_times_out_only_the_blocked_stream]会记录 `reason=no_progress` 及阻塞阶段，中断该连接并按上表处理，不补发成功结束帧。

## 打开会话时，该查哪组 REST 数据？

[会话路由][meta]按读者拆分信息。以下路径相对 `/v1/sessions/{id}`，列表和运行查询另列。

| 想确认的事实 | 读取入口及边界 |
| --- | --- |
| 浏览和定位会话 | [目录路由][py:register_session_directory_routes]的 `POST /v1/session-directory/page` 支持普通、归档和全部可见会话。可按游标翻页、围绕 `around_id` 定位或按 `ids` 批量查找。只有显式请求 `include_config` 才核对当前身份并补模型配置。目录不返回审批模式。 |
| 当前输入条件 | `/composer` 读取创建时间、模型、审批模式、导航可见性与只读标记。内部会话可供查看，拒绝普通执行预热。 |
| 对话内容 | `/history` 返回活动历史窗口、修订号、历史游标与世代。[向前翻页][history]时带回 `before` 和 `history_epoch`。命中[历史已变化][py:read_session]的 409 时重开窗口。详情的 `view=active` 也支持分页，默认 `full` 同时返回历史事件和活动事件。 |
| 哪些内容能显示 | [聊天展示投影][py:display_event]把收件转换为用户消息，去除上下文计量信息。即使读取完整详情，[供应商推理续接数据][py:public_reasoning_payload]也只保留允许公开的元信息与计数。诊断导出另走 `/diagnostics` 或有界的 [NDJSON 流][py:stream_session_records]。 |
| 预热和驻留 | `/prepare` 用可选的 `owner_id` 区分各窗口的申请和撤销。查询准备状态不续期。`/usage` 的 SSE 连接各持一个使用凭据，断开只释放本连接的凭据。`draft=true` 表示草稿活动，单次最多保护 90 秒，心跳不续期。 |
| 仍在执行或等审批吗 | [运行路由][runs]的 `/v1/runs` 即使列表为空也返回当前实例。`/runtime-snapshot` 汇集当前实例、会话驻留状态、执行、待审批与命令进程，正文另查历史。`/requests` 查请求账本，普通输入的逐条收件查上面的消息接口。审批、通知各有[审批查询][approvals]和[通知快照][notifications]。 |

目录页同时返回本次读取的 `watermark`。用 `GET /v1/session-directory/changes?after=…` 补读普通和归档范围内的变化，按会话 ID 合并 `items` 和 `removed`。进度断档、代次更换或变化过多时 `reset=true`，重新取当前窗口。翻页遇到代次或目标变化返回 409。目录暂不可用时返回 503，不能按空列表处理。旧服务缺少分页能力时可走 `/v1/sessions?navigation=true`。见[分页、配置与补读回归][directory-tests]。

编辑重发与显式继续由会话路由校验原目标，随后返回 AG-UI 流。改名、归档、删除和配置变更各自交给会话管理器等对应服务，变更通过[会话修订通知][py:SessionChangeBroker.record_change]使[已有视图][frontend]失效。只有导航可见字段或成员变化才推进目录进度。修订分配或发布失败会记录日志，漏收通知时仍须核对持久记录。

## 推送经过哪些窗口？断线后能补到哪里？

仅停收或排空时，原实例仍有机会恢复，推送和会话使用凭据继续有效。确认停机后，[生命周期控制器][py:BridgeLifecycleController.track_subscription]拒绝新订阅，唤醒 `/push/subscribe` 和各窗口的 `/usage` 长连接。每条连接只释放自己的凭据。客户端即使不主动断开，[本机服务也能结束空闲订阅][py:test_uvicorn_exits_with_a_push_client_that_never_disconnects]。不能等到服务所有 HTTP 请求退出后才发出这个信号。

[订阅端点][push]按 `kinds` 注册独立订阅者。默认只收 `agent_turn,user_turn`。连接建立和空闲时发送心跳。[事件分发][py:ListenerRegistry.fan_out_event]先把带执行 ID 的事件记入进程内的运行事件日志（run journal），再按订阅类别分发。用户执行和以 `conversation` 呈现的系统执行可逐条推送 `run_event`。整轮事件按订阅者、会话和执行累积，在[执行结束][py:ListenerRegistry.finish_run]时发送。中途加入的订阅者只能积累加入后的事件。正式装配下 `ambient` 展示交给通知服务，避免同一内容再次按整轮弹出。

- [Tauri 订阅者][native]只连接主管确认就绪的 Bridge，先核对响应头 `X-Bridge-Instance-Id`。分发前排除来自旧实例的事件与运行快照，缺少实例标记的事件沿用已核实的连接身份。聊天窗口接收 `run_event`、`run_changed`、`session_changed`、审批、进程和定时任务等事件。`session_directory_changed` 只向聊天工作区转发实例和目录进度提示。通知变更交给原生提示音处理和气泡窗口，整轮 `agent_turn` 送到气泡与桌宠窗口。心跳留在原生层。慢订阅者超出队列、待投递回调或整轮缓存上限会被断开。连接失败时退避重连，实例撤换时放弃旧订阅。连接成功后通知聊天和气泡窗口校准。
- [Web 普通聊天][transport]收到收件凭据后按所属执行轮询，先取快照再取事件，处理最后一批事件后再应用终态。观察只在原会话和原实例有效，失去确认时见[窗口校准][frontend]。[编辑与继续][conversation]在 Web 直接应用响应流，在 Tauri 读取响应状态并以原生推送更新正文，避免重复追加。

| 序号 | 有效范围与用法 |
| --- | --- |
| `seq` | 单次订阅内各类推送共用，重连后重新计数。一个窗口只收到其中一部分，跳号不足以证明该执行丢了文本。 |
| `run_event_seq` | 同实例、同会话、同执行内的事件顺序。对应[运行日志][py:ListenerRegistry.run_event_journal]记录的 `event_seq`。 |
| `version` | 单次执行快照的版本，防止过期状态覆盖新状态。 |
| `revision` | 单个会话的持久修订号，提示详情重读。历史分页另用 `history_epoch`，执行补读另用 `afterSeq`。 |
| `watermark` | 整个导航目录的代次和变化位置。收到推送后从本地已应用的位置补读，不能直接跳到推送提示的位置。翻页使用独立的 `prev_cursor` 和 `next_cursor`。 |

例如第 12 条运行事件已写入视图，第 13 条仍在批次里等待应用，此时连接中断。[桌面同步][sync]暂存补读期间的运行推送，查询会话运行快照并核对 Bridge 实例。若补读时仍只应用了前 12 条，就对同实例的活动执行请求 `GET /v1/runs/{runId}/events?afterSeq=12`。[增量队列][queue]用已入队位置去重、用已应用位置续读。第 13 条即使同时来自原批次和补读响应，也只展示一次。

**日志有容量上限。** 即使 `truncated=true`，只要首条仍是第 13 条，就能补齐。首条已是第 14 条时，`gap_before_requested_seq=true`，同步层转而刷新当前会话历史。尚无视图的非当前会话不会提前消耗增量游标。终态快照过期或超出保留数量时，[执行运行时][py:AgentRuntime]同时淘汰对应日志。日志缺失可能返回 404，快照与日志的实例不一致返回 409。跨实例无法沿用旧游标，重读持久历史只能恢复已保存的内容。

## 可复查的边界

- 更新交接看[实例、来源、领取与回复确认][update-relay-tests]和[新工作到达、延迟响应与超时释放][update-guard-tests]。
- [恢复中退出][py:test_shutdown_during_recovery_never_starts_the_dispatcher]与[受控关闭][py:test_shutdown_calls_callback_only_after_successful_drain]覆盖定时分派和退出时机。
- [响应头、首帧、正文和满队列断流][py:test_stream_loss_releases_session_without_another_read]核对断开后同会话的下一项工作能否实际开始并完成。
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
[packaging]: packaging.md
[companion]: companionship.md
[py:AppUpdateRelay.invoke]: ../../../agent_bridge/src/agent_bridge/app_updates/relay.py
[py:UpdateOrigin.capture]: ../../../agent_bridge/src/agent_bridge/app_updates/origin.py
[py:register_routes]: ../../../agent_bridge/src/agent_bridge/app_updates/routes.py
[py:AppUpdateRelay.install_status]: ../../../agent_bridge/src/agent_bridge/app_updates/relay.py
[py:BridgeUpdateGuard.check]: ../../../agent_bridge/src/agent_bridge/app_updates/guard.py
[update-host]: ../../../frontend/src-tauri/src/app_updates/services.rs
[update-relay-tests]: ../../../agent_bridge/tests/test_app_update_relay.py
[update-guard-tests]: ../../../agent_bridge/tests/test_app_update_guard.py
[migration]: migration.md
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
[py:HumanInputAdmissions.wait_for_write]: ../../../agent_bridge/src/agent_bridge/session_requests/human.py
[py:test_lookup_waits_for_writer_after_stop_has_released_the_http_caller]: ../../../agent_bridge/tests/test_input_stop.py
[py:SessionRequestService.submit]: ../../../agent_bridge/src/agent_bridge/session_requests/service.py
[replay]: conversation.md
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
[py:BridgeStream]: ../../../agent_bridge/src/agent_bridge/protocols/streaming.py
[proxy]: ../../../voice_bridge/src/voice_bridge/routes/llm_proxy.py
[py:TestAC4LLMProxySessionInject.test_downstream_disconnect_closes_open_upstream_response]: ../../../voice_bridge/tests/integration/test_acceptance_criteria.py
[py:RunOutput]: ../../../agent/src/agent/runtime/output.py
[py:send_stream]: ../../../runtime_config/src/runtime_config/streaming.py
[py:test_terminal_publication_with_full_stream_does_not_block_successor]: ../../../agent/tests/test_worker_lifecycle.py
[py:test_idle_then_slow_but_progressing_delivers_every_delta_in_order]: ../../../agent_bridge/tests/test_streaming_lifecycle.py
[py:test_no_progress_times_out_only_the_blocked_stream]: ../../../agent_bridge/tests/test_streaming_lifecycle.py
[py:test_stream_loss_releases_session_without_another_read]: ../../../agent_bridge/tests/test_streaming_lifecycle.py
[runs]: ../../../agent_bridge/src/agent_bridge/routes/runs.py
[persona]: ../../../agent_bridge/src/agent_bridge/routes/persona.py
[meta]: ../../../agent_bridge/src/agent_bridge/routes/meta.py
[py:register_session_directory_routes]: ../../../agent_bridge/src/agent_bridge/routes/session_directory.py
[directory-tests]: ../../../agent_bridge/tests/test_219_session_directory.py
[py:read_session]: ../../../agent_bridge/src/agent_bridge/routes/session_reads.py
[py:display_event]: ../../../agent/src/agent/sessions/read_views/display.py
[py:public_reasoning_payload]: ../../../agent/src/agent/sessions/read_views/display.py
[py:stream_session_records]: ../../../agent_bridge/src/agent_bridge/routes/session_reads.py
[approvals]: ../../../agent_bridge/src/agent_bridge/routes/approvals.py
[notifications]: ../../../agent_bridge/src/agent_bridge/routes/notifications.py
[py:SessionChangeBroker.record_change]: ../../../agent/src/agent/sessions/changes.py
[push]: ../../../agent_bridge/src/agent_bridge/push/__init__.py
[py:BridgeLifecycleController.track_subscription]: ../../../agent_bridge/src/agent_bridge/lifecycle.py
[py:test_uvicorn_exits_with_a_push_client_that_never_disconnects]: ../../../agent_bridge/tests/test_push_channel.py
[py:ListenerRegistry.fan_out_event]: ../../../agent/src/agent/runtime/listeners.py
[py:ListenerRegistry.finish_run]: ../../../agent/src/agent/runtime/listeners.py
[native]: ../../../frontend/src-tauri/src/push_subscriber.rs
[conversation]: ../../../frontend/src/stores/conversation.ts
[py:ListenerRegistry.run_event_journal]: ../../../agent/src/agent/runtime/listeners.py
[sync]: ../../../frontend/src/stores/sessionSync.ts
[queue]: ../../../frontend/src/stores/sessionSync/runEventQueue.ts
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
