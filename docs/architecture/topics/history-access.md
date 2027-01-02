# 会话目录、历史搜索与读取权限

一段回复被打断后，为什么桌面能搜到已保存的半句话，Agent 却找不到？**桌面搜索保留可展示的残段，Agent 直接读取消息和检索原文时都会排除未完成的助手发言。** 排查时先确认查找入口，再核对会话范围、事件身份和版本。

## 新建、改名或归档后，在哪里找会话？

[桌面新建][chat]先切到草稿。普通首发允许按 `thread_id` [创建持久会话][py:SessionBridge.create_persistent]，启动时指定已有目标还要[核对原创建身份][persistence]。[显式创建][routes]走 `POST /v1/sessions`，已有 `creation_id` 命中时读取现有状态。[SessionManager.create][py:SessionManager.create] 把身份、初始标题、人格和模型等写入 `session_meta`。只有草稿时目录里还没有这条记录。其他协议的持久化条件见 [Bridge][bridge]。

| 要找什么 | 入口和范围 |
| --- | --- |
| 侧栏或归档列表 | [会话目录][py:SessionDirectory.page]按普通或归档范围分页，`q` 匹配展示标题。按最近对话时间倒序，同一时刻按会话 ID 升序。没有对话时用创建时间。[旧列表][py:SessionManager.list]仍供兼容读取。 |
| 全局搜索和 Agent 可列出的会话 | [可见会话][py:SessionCatalog]可包含普通与归档会话。它和侧栏都排除来源为 `scheduled_task`、`inner_world` 的会话。普通会话收到一条定时输入仍保留原会话身份。 |
| 已知标题指的是哪个会话 | [SessionCatalog.resolve][py:SessionCatalog.resolve] 依次按规范化的完整标题、括号前别名、前缀、子串匹配。首个有结果的层级如果有多个候选，就返回歧义，不能按最近活跃时间代选。 |

[导航投影][py:DirectoryProjection]从会话日志和[管理元数据][py:SessionMetadataStore]生成列表。[最近对话时间][activity]取最后一条用户收件、用户消息或助手消息。改名只覆盖展示标题，详情里的初始标题可以不同。工具事件和管理操作不会把会话推到最前。导航可先显示上次核实的结果，读正文或选定投递目标时仍要核实原会话。见[可见性、标题和同名替换回归][directory-consumers]。

归档保留历史。[管理路由][routes]在改变归档状态前预留会话，归档时暂停指向它的定时任务。[收件目标校验][py:SessionRequestService.validate_target]拒绝向已归档会话提交新请求。取消归档后任务仍需单独恢复。核对[覆盖标题、歧义和残留元数据][catalog-tests]、[归档后恢复][py:test_target_lifecycle_stops_tasks_without_resuming_on_unarchive]及[永久删除][persistence]。

## 为什么搜索有结果，点开却没定位到原话？

1. [全局搜索][py:SessionSearchService.search]按不区分大小写的连续文本，分别查展示标题和活动历史。消息匹配正文或用户图片、文档的附件显示名。连续助手文本块可合并为一条命中，`anchor_event_uuid` 指向首个匹配块。工具参数、工具结果、已失活分支和隐藏触发的回复不参与正文匹配。参见[含残段与附件的对照][py:test_search_projects_only_user_visible_history_and_attachment_names]。
2. [会话内查找][find]从 [conversation_text][py:SessionSearchService.conversation_text] 取得指定会话的正文块和锚点，在客户端逐处查找。它覆盖尚未翻到的历史，附件名命中只在全局搜索提供。
3. [打开结果][chat]时，标题命中只切会话，归档结果单独打开，不覆盖上次普通会话。消息命中按会话 ID 和事件锚点找用户消息或助手文本块。定位还依赖[前端切换与补页][frontend]，跳转期间用户换了目标，旧定位就失效。
4. [历史窗口][api]按[完整轮次][cost]分页，向前读取带回 `before` 和 `history_epoch`。历史改写可能导致 [409 history_changed][py:read_session]，不能拼接旧页。打开成功仅说明已进入会话，[消息列表][messages]还要确认锚点能定位，失败时提示重新搜索。对照[历史改写][py:test_history_page_route_preserves_full_read_and_rejects_rewritten_cursor]和[跨页、过期与缺失锚点][navigation-tests]。

## Agent 想核对过去的内容，该用哪种读取？

[工具装配][py:make_default_registry]决定有哪些读取能力，宿主在[调用时][py:ToolProposals.tool_args_with_invocation_context]补入当前会话等身份。读取本机其他会话的原话不会授予本轮新的操作权限。判断发言是否已采纳、行动是否有依据，另查[执行归属与采纳][meaning]。

| 已有线索 | 读取范围与下一步 |
| --- | --- |
| 只知道话题、时间或说话人 | [recall_past_chats][py:ConversationHistoryTool.invoke] 显式检索。指定标题且唯一匹配时只查目标会话原文，歧义时只给候选。未限定标题时，按装配可同时命中[记忆][memory]与[会话原文][py:SessionHistorySource]。原文检索排除宿主给出的本轮起点及其后内容。结果可能截短，来源失败又无证据时返回 `source_error`。 |
| 需要普通会话的消息 | [list_conversations][py:ConversationAccessService.list_conversations] 给出会话 ID、预览和可用去向。[read_conversation][py:ConversationAccessService.read_conversation] 每次复核[会话是否仍在可读范围内][py:SessionCatalog.contains]，按消息条数读原话、来源和附件引用。会话标题、通知去向、消息 ID 都不能代替会话 ID。 |
| 命中内心活动 | 将 `inner_activity_ref` 原样交给 [read_inner_activity][py:ReadInnerActivityTool.invoke] 的 `source_ref`，一次回看一轮。普通消息入口用内心会话 ID 会得到 `target_missing`。详见[唤醒与分享][companionship]。 |
| 想知道当时用了哪些工具 | [inspect_tool_calls][py:InspectToolCallsTool.invoke] 只查当前会话的有效调用。搜索可能只检查一部分，按 `next_cursor` 继续，用 `call_ref` 读参数。取结果正文或中断证据用 [recover_tool_result][py:ToolResultRecoveryTool.invoke] 的 `result_ref` 或 `evidence_ref`。历史记录不能恢复[原操作权限][tools]。 |

普通消息页按[消息可见性][visibility]排除失活记录、残段、`request_source.kind` 存在且不为 `null` 的 `user_message` 和被非对话触发标记隐藏的执行。活动 `user_input_received` 可以先于采纳出现。不要从消息数推算执行次数。

例如，[定时任务][py:ScheduledTaskRunOrchestrator.dispatch_batch]仍会[写入带来源的用户消息][py:TurnInputs.user_event]。普通消息页会跳过这条指令，[原文检索][py:conversation_event]却可能命中其正文，且不保留 `request_source`。检索结果标作用户发言时，仍需按[原事件的来源][meaning]核实是否来自真人。

`latest` 读最近消息，`older_cursor` 向前翻。[当前唤醒快照][py:CompanionshipService.current_snapshot]可用时，`changed_since_wake` 列出有变化的会话，`since_wake` 在冻结区间内用 `next_cursor` 向后读。单条长文本另用 `content_cursor` 续读。游标只定位读取范围。目录变化时重新列举，消息游标无效或历史改写时从最新消息重新读。对照[追加、改写与无唤醒快照][access-tests]、[标题歧义与空结果][recall-tests]、[工具关联冲突][call-tests]和[跨会话结果拒绝][recovery-tests]。

## 谁读过或看到过这条消息？

- **Agent 关联分享来源。** [投递服务][py:SessionDeliveryService.submit]按当前调用会话、来源会话、消息 ID 和正文版本核对[直接读取记录][py:ConversationAccessService.has_read_message]，并复查来源仍有效。目录预览、检索片段和[另一会话的读取][py:test_source_reference_requires_actual_read_by_current_caller]都不能替代。记录只在进程内有限保留，丢失时须重读。长消息首段已能登记版本，不能据此推断模型看完全文。
- **桌面提供过展示机会。** [桌面采样][exposure-ui]要求窗口可见且有焦点，采样时助手正文位置稳定，至少部分可见且停留达到 `DISPLAY_DWELL_MS`。[上报入口][presence]复核前台状态和时效，[MessageExposureService.record][py:MessageExposureService.record]核对[仍有效且已完成的助手正文版本][py:JsonlSessionStore.assistant_message_versions]，版本不符就忽略。[展示记录][py:MessageExposureStore.record]单独保存，同版本从部分展示升到完整展示后不降级。
- **用户是否已读。** [通信证据][py:MessageExposureService.evidence]分别给出桌面展示程度和关联投递。即使正文完整展示或 IM 已发送，已读状态仍为 `unknown`。缺少观察也不能推断未读。见[前台采样回归][exposure-ui-tests]和[后台、错版与已读边界][exposure-tests]。

[chat]: ../../../frontend/src/stores/conversation.ts
[py:SessionBridge.create_persistent]: ../../../agent_bridge/src/agent_bridge/session_bridge.py
[persistence]: session-persistence.md
[routes]: ../../../agent_bridge/src/agent_bridge/routes/meta.py
[py:SessionManager.create]: ../../../agent/src/agent/sessions/manager.py
[bridge]: bridge.md
[py:SessionManager.list]: ../../../agent/src/agent/sessions/manager.py
[py:SessionDirectory.page]: ../../../agent/src/agent/sessions/navigation/service.py
[py:DirectoryProjection]: ../../../agent/src/agent/sessions/navigation/projection.py
[activity]: ../../../agent/src/agent/sessions/read_views/activity.py
[directory-consumers]: ../../../agent/tests/test_session_directory_consumers.py
[py:SessionMetadataStore]: ../../../agent/src/agent/sessions/metadata.py
[py:SessionCatalog]: ../../../agent/src/agent/sessions/catalog.py
[py:SessionCatalog.resolve]: ../../../agent/src/agent/sessions/catalog.py
[py:SessionRequestService.validate_target]: ../../../agent_bridge/src/agent_bridge/session_requests/service.py
[catalog-tests]: ../../../agent/tests/test_session_catalog.py
[py:test_target_lifecycle_stops_tasks_without_resuming_on_unarchive]: ../../../agent_bridge/tests/test_meta_channel_routes.py
[py:SessionSearchService.search]: ../../../agent/src/agent/sessions/search.py
[py:test_search_projects_only_user_visible_history_and_attachment_names]: ../../../agent/tests/test_session_search.py
[find]: ../../../frontend/src/pages/chat/components/ConversationFind.tsx
[py:SessionSearchService.conversation_text]: ../../../agent/src/agent/sessions/search.py
[cost]: data-access-performance.md
[api]: ../../../frontend/src/services/api/sessions.ts
[py:read_session]: ../../../agent_bridge/src/agent_bridge/routes/session_reads.py
[messages]: ../../../frontend/src/pages/chat/components/MessageList.tsx
[py:test_history_page_route_preserves_full_read_and_rejects_rewritten_cursor]: ../../../agent_bridge/tests/test_session_history_pages.py
[navigation-tests]: ../../../frontend/src/stores/conversation.test.ts
[py:make_default_registry]: ../../../agent/src/agent/tools/factory.py
[py:ToolProposals.tool_args_with_invocation_context]: ../../../agent/src/agent/conversation_engine/calls.py
[meaning]: session-semantics.md
[py:ConversationHistoryTool.invoke]: ../../../agent/src/agent/tools/builtin/conversation_history/tool.py
[memory]: memory.md
[py:SessionHistorySource]: ../../../agent/src/agent/memory_search/session_history_source.py
[py:ConversationAccessService.list_conversations]: ../../../agent/src/agent/sessions/access/service.py
[py:ConversationAccessService.read_conversation]: ../../../agent/src/agent/sessions/access/service.py
[py:SessionCatalog.contains]: ../../../agent/src/agent/sessions/catalog.py
[py:ReadInnerActivityTool.invoke]: ../../../agent/src/agent/tools/builtin/conversation_access/inner_activity.py
[companionship]: companionship.md
[py:InspectToolCallsTool.invoke]: ../../../agent/src/agent/tools/builtin/tool_call_history/tool.py
[py:ToolResultRecoveryTool.invoke]: ../../../agent/src/agent/tools/builtin/tool_result_recovery/tool.py
[tools]: tools-approvals.md
[visibility]: ../../../agent/src/agent/sessions/business_index/text_views.py
[py:ScheduledTaskRunOrchestrator.dispatch_batch]: ../../../agent_bridge/src/agent_bridge/scheduled_tasks/runner.py
[py:TurnInputs.user_event]: ../../../agent/src/agent/conversation_engine/inputs.py
[py:conversation_event]: ../../../agent/src/agent/sessions/recall/snapshot.py
[py:CompanionshipService.current_snapshot]: ../../../agent_bridge/src/agent_bridge/companionship/service.py
[access-tests]: ../../../agent/tests/test_conversation_access.py
[recall-tests]: ../../../agent/tests/test_conversation_history_tool.py
[call-tests]: ../../../agent/tests/test_tool_call_history.py
[recovery-tests]: ../../../agent/tests/test_tool_result_recovery.py
[py:SessionDeliveryService.submit]: ../../../agent_bridge/src/agent_bridge/session_delivery/service.py
[py:ConversationAccessService.has_read_message]: ../../../agent/src/agent/sessions/access/service.py
[py:test_source_reference_requires_actual_read_by_current_caller]: ../../../agent_bridge/tests/test_session_delivery_service.py
[exposure-ui]: ../../../frontend/src/lib/desktop-presence/messageExposure.ts
[presence]: ../../../agent_bridge/src/agent_bridge/routes/presence.py
[py:MessageExposureService.record]: ../../../agent_bridge/src/agent_bridge/message_exposure.py
[py:JsonlSessionStore.assistant_message_versions]: ../../../agent/src/agent/sessions/store.py
[py:MessageExposureStore.record]: ../../../agent/src/agent/message_exposure/store.py
[py:MessageExposureService.evidence]: ../../../agent_bridge/src/agent_bridge/message_exposure.py
[exposure-ui-tests]: ../../../frontend/src/lib/desktop-presence/messageExposure.test.ts
[exposure-tests]: ../../../agent_bridge/tests/test_message_exposure.py
[frontend]: frontend-state.md
