# QQ 私聊、会话绑定与消息投递

用户在桌面开始整理照片，转到 QQ 补充「只看今年」，最后又在桌面要求列出清单。三条输入可以属于同一次执行，QQ 只收到归给那条补充的回复段。另一个会话主动分享整理结果时，QQ 还可能收到一条没有回复对象的消息。**查漏发或重复发送，先分清普通回复和跨会话分享。**

## 扫码成功后，消息进入哪个会话？

[接入 IM 面板][panel]通过 [Bridge 接口][routes]启动并轮询扫码任务。[接入成功][py:IMRuntime.register_after_onboard]时已保存凭据并启动连接流程。面板随后让用户选择最近会话，或先新建会话再[绑定][py:IMRuntime.bind_session]。这几步分别生效，新建成功后仍可能绑定失败。

| 要核对的问题 | 依据与边界 |
| --- | --- |
| 是否需要保持在线？ | [启动时][py:IMRuntime.start]按已加载的凭据登记期望在线的账号。同一数据目录下，平台和绑定账号相同时用文件锁限制跨进程重复连接。新扫码默认替换同账号连接，指定 `reject` 时发现冲突会在改写前拒绝。单个账号启动失败不阻止其他账号启动。 |
| 现在能否通信？ | [QQ 适配器][qq]仅转发可解析的私聊消息。网关启动暂时失败会退避重试，永久错误进入 `error`。连接成功为 `active`，断线为 `degraded`。网关恢复记录只保存连接会话和序号，缺失或读坏时重新连接。 |
| 会话是否选定？ | [绑定状态][py:IMRuntime.list_status]另列 `unbound`、`bound`、`invalid`。[路由表][py:IMStateStore.set_binding]按平台、绑定账号、聊天范围和聊天 ID 保存会话 ID、创建时间和每次实际建立绑定时生成的标识。仅有相同会话 ID 不能证明是原会话。普通启动兼容旧数据时，仅在允许旧版查找、缺少路由且原 `im:qq:<绑定账号>` 会话存在时补回绑定。 |

桌面和 [QQ 菜单][control]通过[绑定协调器][py:IMBindingCoordinator.try_mutation]切换会话。入站处理或合并等待期间有占用时拒绝切换。重复点击同一操作不会重新建立绑定，旧连接的回调不能在解绑后恢复路由。再次浏览菜单可以取得当前绑定下的新选项。

**选择目标和实际发送分开判断。** 普通回复跟随输入，主动分享随提交或首次选定目标，待办随到期触发，定时任务随结果通知准备。选定后，[核对原绑定][py:IMStateStore.binding_guard]及会话创建身份，逐个目标、逐个分项检查。断线重连、服务重启和最近交互更新不会自动改变绑定。切走再切回、解绑重绑、永久删除后同 ID 重建都会使旧投递失效。重连可以接续有充分证据的原投递，旧连接本身不能继续操作。

[解绑][py:IMRuntime.unbind]移除该账号的路由、按钮能力缓存和凭据，取消待合并消息并停止连接，保留会话历史。[凭据、网关恢复记录、绑定和引用索引][settings]分开保存。[绑定文件][state]仅在缺失时按空处理。读取或格式异常会中止解绑，删除凭据遇到 I/O 错误时尝试恢复原路由。文件替换和进程内锁只保护各自操作，凭据、路由、会话日志和 QQ 发送之间没有共同事务。

## 恢复备份后会接着收发旧消息吗？

[主动导入或恢复备份][migration]会替换会话和 IM 状态，目的机的收件与回复账本仍留在本机。[导入路由][py:imported_routes]按本次操作和原绑定标识生成新的绑定身份，清空最近交互，禁止按同名旧会话补绑。缺少会话创建身份的路由不迁入。即使用户看到相同的 QQ 账号和会话名称，也不能让原来的菜单、审批或待发消息继续生效。

进入提交阶段后，[本机旧记录处理][local-work]保留来源去重、已送达和结果未知的证据，结束旧待处理批次及未尝试的回复，取消尚未选定目标的排队分享。正在发送却无法确认的分享记为未知。[收尾][py:LocalWork.retire]还会清理旧网关续连记录和引用别名。普通重连、仅导出和[同次事务完整回滚][py:test_rollback_and_reopen_preserve_existing_delivery_rights]保留已核实的原资格。

## 连发、重连和引用会产生几条输入？

1. **区分网关接收和会话收件。** [QQ 网关][py:QQWebSocket._dispatch_payload]在 SDK 推进重连序号前，先把可解析的私聊消息交给[本机收件记录][py:Inbox.append]，按平台、账号、私聊和平台消息 ID 去重。保存失败时中断本次读取，重连先核对受阻消息。持续写入失败又退出进程时，尚未落盘的消息仍依赖平台重放。[短期缓存][dedupe]不能证明会话已收到。
2. **确定批次。** [当前装配][assembly]按到达间隔保存合并归属。仅附件消息进入三秒静默窗口，连续合格附件延长窗口，重复来源不延长。首条纯文字可在窗口内并入，迟到则单独处理。保留[所有来源键][py:platform_message_keys]，以末条为回复对象。重开沿用原批次及期限。[内存合并器][py:QQAttachmentTextCoalescer.offer]仍供未装配持久入口的调用使用。
3. **核对来源再解析。** [IMRuntime][runtime]先查[原会话收件][py:SessionRequestService.lookup_human_source]，跳过已持久化的来源，包括编辑后失活的输入。新输入必须能归到原绑定，带时区的发送时间不得早于绑定。 [语音处理器][voice]接收[转写结果][asr]。识别失败时保留随附文字，纯语音失败直接提示。[普通附件][py:IMAttachmentResolver.resolve]导入[共享附件库][attachments]，遇到下载或校验错误时直接提示，整批不进入会话。绑定的最近交互时间在解析前就可更新，不能证明会话已经收件。
4. **交给普通收件入口。** [IMRouter][py:IMRouter.handle_inbound]先登记回复对象，再调用 [receive_human][py:SessionRequestService.receive_human]。入口复核附件能力、引用来源和[重复请求的指纹][py:test_platform_source_replay_checks_the_original_input_fingerprint]。回执丢失时保留原回复目标，核对原会话、来源和消息身份。首次到达后十分钟内，[恢复处理][py:IntakeWorker._drain]只在确认未提交且仍有效时继续，未知不重投。原消息完成后清理暂存内容。收件、采纳与回复分别按[会话语义][meaning]核对，插话截止由[执行者][lifecycle]判定。

**引用上一条 QQ 气泡时**，[引用解析][py:QQReferenceResolver.resolve]优先保留平台携带的引用文字。[有容量和时效限制的别名索引][aliases]只提供查找线索。能核实活动来源时可从原事件、成组事件或气泡对应的原文区间恢复缺失正文。缺少可信来源时保留外部引用，作者未知，无正文则标为不可用。解析成会话内引用后还须[在收件会话复核][py:validate_reference_sources]，切换会话后引用旧会话消息可能被拒绝。

## 同一轮中，QQ 会收到哪些回复？

[回复段监听器][py:IMReplySegments.segment_target]用会话和 `reply_to_user_message_id` 找原输入，再核对 `im:qq` 和完整目的地。监听器按段 ID 收集输出，同一执行的各段顺序发送。收到下一条不同的输入时结束前段。连续修正中没有产生回复段的消息无需补发空回复。停止生效后不发送队列里的尾文。在途请求按实际结果记录，结束帧只保留已确认前缀和状态。

[普通回复记录][py:ReplyStore]在派发前登记尝试，按目标、执行、回复段和分项独立保存回执。[重连或重开][py:ReplyRecovery.resume]只按顺序续发准备完成后十分钟内、来源仍有效且从未尝试的独立内容。已发部分保留，前项未知不越过，不重建旧流，不重新调用模型改写。

命令运行期间的追问有一条例外。[回复段消费逻辑][py:_consume_reply_segment]收到已落盘的 `CommandProgressReply` 后，核对目标和停止状态，按正文 ID 单独登记并立即发送原文。自然回复和流式回复均不把这段正文再拼进终答或交给润色模型。最终答复和菜单仍按原流程处理。见[两种模式下命令结束前的投递][py:test_qq_receives_command_replies_before_worker_finishes]。

| 发送方式 | 确认与恢复 |
| --- | --- |
| 自然回复 | [回复风格处理][py:IMReplyStyle.prepare]可将最终答复改写成多个气泡，保留原会话正文和来源区间。校验失败沿用原文。[逐条发送][py:send_bubbles]遇未确认结果就停止，前面已有成功气泡时整体结果为 `unknown`。 |
| 流式文字 | [流式适配器][stream]只用有效且消息 ID 一致的回执推进已确认前缀。[可恢复的失败][py:recover_reply]最多静态补发一次未确认后缀。正文已全确认但结束帧失败时不重发。原帧结果未知时，补发成功仍有重复风险。前缀不吻合或平台明确拒绝且不可恢复时不补正文。 |
| 生成图文 | [图文发送][py:deliver_images]依次处理图片前的文字和后续各项，逐项记录结果。前缀结果未知时不重发前缀。无法确认全部发送时尝试提示用户查看桌面原会话。 |

[QQ 发送回执][py:QQAdapter.send]中，`delivered` 表示取得平台消息 ID，无法证明用户已读。明确拒绝记为 `failed`，发送超时或缺少消息 ID 时记为 `unknown`。按钮被明确拒绝时可去掉按钮再发正文。仅正文成功不能激活[审批按钮][approvals]，审批还需核对本人、原绑定和具体请求。桌面插话不会替代审批，已在桌面处理的请求不能再靠旧按钮[改变结果][tools]。

## 主动分享已在桌面出现，QQ 还会再发吗？

[跨会话发送工具][tool]提交已准备好的正文。普通会话默认只写目标会话，[自主陪伴][companionship]默认从目标会话的本人 QQ 私聊中选一个，优先在线、最近有交互的绑定。显式通知使用已发现的精确目的地。核对[图片交付路径][attachments]时，需区分正文里的 Markdown 图片和旧投递记录携带的附件。

按 `delivery_id` 查[投递详情][receipt]，分开看 `conversation_state`、`im_state` 和 `feedback_state`。例如 `queued` 与 `pending` 可以同时出现，表示已选中 QQ 目的地，仍在等待会话写入。只有会话写入确认后才允许新的外发。

| 当前事实 | [投递服务][py:SessionDeliveryService.submit]如何继续 |
| --- | --- |
| 已排队 `queued` | [SQLite 投递记录][py:SessionDeliveryStore.submit]按操作键和完整请求指纹查重。相同请求复用原记录，同一操作内容冲突会拒绝。目标忙时可以交给当前写入者，未取得写入机会时保留排队状态。 |
| 已写入 `committed` | [目标会话][py:SessionManager.append_delivered_message]按投递 ID 核对成对的来源事件和助手消息。仅来源已写入时补齐正文，不在目标启动新任务。桌面[通知][notifications]按自身规则处理。QQ 未被选中时为 `not_requested`。 |
| 待发 `pending` | 发送前再核对活动历史中的来源和正文，并复查原目的地。目标消息不匹配或绑定失效时停止，不改投其他账号。原目的地离线时可等到该投递记录的 `expires_at`。到期停止新发送，保留已写入的会话消息。 |
| 已取得发送权 `sending` | 同一目的地按会话收件顺序[领取][py:SessionDeliveryStore.claim_im]，再由 [IMRuntime][py:IMRuntime.send_proactive]在发送时复核连接与当前会话映射。首次外发前明确发现连接不可用或运行时已停止且无平台消息 ID，可退回等待。 |
| 已结算或重启 | `delivered`、`failed`、`unknown` 都不自动重发。重启时遗留的 `sending` 转为 `unknown`。旧记录若可能已经外发，即使过期也可补齐会话副本。失败或结果未知时，普通来源会话可在空闲时收到状态反馈，自主陪伴从近期投递记录读取。 |

对外目的地仍由平台、绑定账号、聊天范围、聊天 ID 和会话 ID 组成。内部另存原绑定身份和会话创建时间。历史记录缺少可核实依据时，保留原会话事实，不能按当前映射新发。待办和定时任务也使用[先领取再发送][py:deliver_once]，去向和重试条件见[待办提醒与定时任务][scheduling]。

## 验证入口

- [恢复旧绑定后不重放收件和回复][py:test_replaced_binding_does_not_reactivate_inbox_or_reply]，对照普通重连和原事务回滚。
- [网关重放与收件确认丢失][intake-tests]、[合并恢复和成本][inbox-tests]、[流式停止、气泡续发和回执争用][reply-tests]。
- [扫码、解绑与绑定文件异常][binding-tests]、[合并来源重放先于下载][py:test_persisted_component_receipt_precedes_attachment_resolution]、[重绑后旧消息归属][py:test_unattributed_qq_event_cannot_steer_rebound_session]和[引用来源失活][quote-tests]。
- [桌面与 QQ 交替插话][py:test_switch_reply_surface_on_running_conversation]、[连续修正的回复对象][py:test_shared_inbound_routes_only_segments_owned_by_qq]、[前缀恢复与重复风险][recovery-tests]和[审批竞争][approval-tests]。
- [QQ 立即回复能读到原分享][py:test_immediate_qq_reply_sees_persisted_share]、[跨连接领取与顺序][store-tests]、[离线、改绑、过期和发送中断][delivery-tests]。这些测试用替身控制外部结果，无法验证真实平台是否展示、用户是否阅读或断线期间的消息是否全部重放。

[panel]: ../../../frontend/src/components/im/IMConnectPanel.tsx
[migration]: migration.md
[py:imported_routes]: ../../../agent_bridge/src/agent_bridge/protocols/im/state.py
[local-work]: ../../../agent_bridge/src/agent_bridge/migration_local/ledgers.py
[py:LocalWork.retire]: ../../../agent_bridge/src/agent_bridge/migration_local/operation.py
[py:test_rollback_and_reopen_preserve_existing_delivery_rights]: ../../../agent_bridge/tests/test_migration_local_work.py
[py:test_replaced_binding_does_not_reactivate_inbox_or_reply]: ../../../agent_bridge/tests/test_migration_local_work.py
[routes]: ../../../agent_bridge/src/agent_bridge/protocols/im/routes.py
[py:IMRuntime.register_after_onboard]: ../../../agent_bridge/src/agent_bridge/protocols/im/runtime.py
[py:IMRuntime.bind_session]: ../../../agent_bridge/src/agent_bridge/protocols/im/runtime.py
[py:IMRuntime.start]: ../../../agent_bridge/src/agent_bridge/protocols/im/runtime.py
[qq]: ../../../agent_bridge/src/agent_bridge/protocols/im/adapters/qq.py
[py:IMRuntime.list_status]: ../../../agent_bridge/src/agent_bridge/protocols/im/runtime.py
[py:IMStateStore.set_binding]: ../../../agent_bridge/src/agent_bridge/protocols/im/state.py
[control]: ../../../agent_bridge/src/agent_bridge/protocols/im/control.py
[py:IMBindingCoordinator.try_mutation]: ../../../agent_bridge/src/agent_bridge/protocols/im/coordinator.py
[py:IMRuntime.unbind]: ../../../agent_bridge/src/agent_bridge/protocols/im/runtime.py
[settings]: ../../../agent_bridge/src/agent_bridge/settings.py
[state]: ../../../agent_bridge/src/agent_bridge/protocols/im/state.py
[py:IMStateStore.binding_guard]: ../../../agent_bridge/src/agent_bridge/protocols/im/state.py
[py:QQWebSocket._dispatch_payload]: ../../../agent_bridge/src/agent_bridge/protocols/im/adapters/qq_gateway.py
[py:Inbox.append]: ../../../agent_bridge/src/agent_bridge/protocols/im/inbox.py
[py:IntakeWorker._drain]: ../../../agent_bridge/src/agent_bridge/protocols/im/intake.py
[py:ReplyStore]: ../../../agent_bridge/src/agent_bridge/protocols/im/delivery/reply_store.py
[py:ReplyRecovery.resume]: ../../../agent_bridge/src/agent_bridge/protocols/im/delivery/ordinary.py
[intake-tests]: ../../../agent_bridge/tests/test_qq_reliable_intake.py
[inbox-tests]: ../../../agent_bridge/tests/test_im_inbox.py
[reply-tests]: ../../../agent_bridge/tests/test_im_reply_recovery.py
[dedupe]: ../../../agent_bridge/src/agent_bridge/protocols/im/dedupe.py
[runtime]: ../../../agent_bridge/src/agent_bridge/protocols/im/runtime.py
[py:SessionRequestService.lookup_human_source]: ../../../agent_bridge/src/agent_bridge/session_requests/service.py
[assembly]: ../../../agent_bridge/src/agent_bridge/assembly.py
[py:QQAttachmentTextCoalescer.offer]: ../../../agent_bridge/src/agent_bridge/protocols/im/coalescing.py
[py:platform_message_keys]: ../../../agent_bridge/src/agent_bridge/protocols/im/reply_segments.py
[voice]: ../../../agent_bridge/src/agent_bridge/protocols/im/voice.py
[py:IMAttachmentResolver.resolve]: ../../../agent_bridge/src/agent_bridge/protocols/im/attachments.py
[attachments]: attachments.md
[py:IMRouter.handle_inbound]: ../../../agent_bridge/src/agent_bridge/protocols/im/router.py
[py:SessionRequestService.receive_human]: ../../../agent_bridge/src/agent_bridge/session_requests/service.py
[py:test_platform_source_replay_checks_the_original_input_fingerprint]: ../../../agent_bridge/tests/test_human_input.py
[meaning]: session-semantics.md
[lifecycle]: execution-lifecycle.md
[py:QQReferenceResolver.resolve]: ../../../agent_bridge/src/agent_bridge/protocols/im/qq_references.py
[aliases]: ../../../agent_bridge/src/agent_bridge/protocols/im/reference_aliases.py
[py:validate_reference_sources]: ../../../agent/src/agent/message_references/validation.py
[py:IMReplySegments.segment_target]: ../../../agent_bridge/src/agent_bridge/protocols/im/reply_segments.py
[py:_consume_reply_segment]: ../../../agent_bridge/src/agent_bridge/protocols/im/router.py
[py:test_qq_receives_command_replies_before_worker_finishes]: ../../../agent_bridge/tests/test_im_steering.py
[py:IMReplyStyle.prepare]: ../../../agent_bridge/src/agent_bridge/protocols/im/reply_style.py
[py:send_bubbles]: ../../../agent_bridge/src/agent_bridge/protocols/im/reply_style.py
[stream]: ../../../agent_bridge/src/agent_bridge/protocols/im/adapters/qq_streaming.py
[py:recover_reply]: ../../../agent_bridge/src/agent_bridge/protocols/im/delivery/recovery.py
[py:deliver_images]: ../../../agent_bridge/src/agent_bridge/protocols/im/delivery/images.py
[py:QQAdapter.send]: ../../../agent_bridge/src/agent_bridge/protocols/im/adapters/qq.py
[approvals]: ../../../agent_bridge/src/agent_bridge/protocols/im/approvals/service.py
[tools]: tools-approvals.md
[tool]: ../../../agent/src/agent/tools/builtin/conversation_access/delivery.py
[companionship]: companionship.md
[receipt]: ../../../agent_bridge/src/agent_bridge/companionship/routes.py
[py:SessionDeliveryService.submit]: ../../../agent_bridge/src/agent_bridge/session_delivery/service.py
[py:SessionDeliveryStore.submit]: ../../../agent/src/agent/session_delivery/store.py
[py:SessionManager.append_delivered_message]: ../../../agent/src/agent/sessions/manager.py
[notifications]: notifications.md
[py:SessionDeliveryStore.claim_im]: ../../../agent/src/agent/session_delivery/store.py
[py:IMRuntime.send_proactive]: ../../../agent_bridge/src/agent_bridge/protocols/im/runtime.py
[py:deliver_once]: ../../../agent_bridge/src/agent_bridge/protocols/im/delivery/once.py
[scheduling]: scheduling.md
[binding-tests]: ../../../agent_bridge/tests/test_im_runtime_onboard.py
[py:test_persisted_component_receipt_precedes_attachment_resolution]: ../../../agent_bridge/tests/test_im_runtime_inbound.py
[py:test_unattributed_qq_event_cannot_steer_rebound_session]: ../../../agent_bridge/tests/test_im_runtime_inbound.py
[quote-tests]: ../../../agent_bridge/tests/test_im_qq_references.py
[py:test_switch_reply_surface_on_running_conversation]: ../../../agent_bridge/tests/test_im_steering.py
[py:test_shared_inbound_routes_only_segments_owned_by_qq]: ../../../agent_bridge/tests/test_im_router.py
[recovery-tests]: ../../../agent_bridge/tests/test_im_delivery.py
[approval-tests]: ../../../agent_bridge/tests/test_im_approvals.py
[py:test_immediate_qq_reply_sees_persisted_share]: ../../../agent_bridge/tests/test_human_input.py
[store-tests]: ../../../agent/tests/test_session_delivery.py
[delivery-tests]: ../../../agent_bridge/tests/test_session_delivery_service.py
[asr]: voice.md
