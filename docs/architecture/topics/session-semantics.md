# 会话输入、对话轮次与业务查询

用户说「整理照片」，随后补充「只看今年」，再说「先别移动」。若前两条已采纳，第三条刚收件就中断，**编辑和最近真人交互都能看到第三条，原执行的通知任务只含前两条**。显式继续后，哪次执行采纳了第三条，就到哪次执行找对应答复。

## 该查哪条输入？

同一会话的同一次判断使用一个 [SessionReader.snapshot][py:SessionReader.snapshot]。活动历史排除编辑失活的记录。输入兼容 `user_message` 和 `user_input_received`，后者可能早于[会话日志里的 `run_started`][lifecycle]，此时调度器可能已显示 `running`。按日志位置判断先后，按事件 ID 定位原话。

| 业务问题 | 读取入口与判断依据 |
| --- | --- |
| 编辑重发针对哪条？ | [SessionRead.latest_editable_input][py:SessionRead.latest_editable_input] 返回两类活动输入中最后一条原事件，包括插话。此查询不按真人来源过滤。[编辑入口][edit]复核原 ID、原文和引用指纹，目标变化时拒绝覆盖。 |
| 最近一次真人交互在何时？ | [SessionRead.latest_human_input_at][py:SessionRead.latest_human_input_at] 返回最后一条活动真人输入的时间，含待采纳收件。按[来源分类][source]，仅 `payload.request_source.kind` 缺失或为 `null` 时计入。定时任务会被排除。时间可能重复或倒退，不能用它反查消息身份。 |
| 某次执行收到了什么？ | [SessionRead.run_events][py:SessionRead.run_events] 按执行 ID 和事件种类读取活动记录。用收件的 `meta.run_id` 找接收方，用 [starts_execution][py:starts_execution] 区分任务起点和补充。 |
| 哪些新收件已纳入执行？ | 按活动 `input_applied` 检查点的执行身份和批内 `message_ids` 核对原收件。[模型历史恢复][py:iter_application_events] 在采纳处纳入原话。旧消息沿用原有顺序，缺证据时保留未知。采纳本身不能证明提供方已接受请求或工具已完成。 |

[搜索与原文检索][access]和[普通记忆观察][py:project_turn]可保留待采纳的原话。语音挂断判空是例外，[SessionRead.has_dialog_history][py:SessionRead.has_dialog_history] 连失活的输入和助手发言也算。最终清理仍须在[删除保护][persistence]内复核。[诊断导出][diagnostics]另有审计范围，见[跨消费者回归][semantics-tests]。

## 插话和回复段属于哪一轮？

桌面和 QQ 的普通真人输入按[服务端接收截止与后继交接][lifecycle]确定执行归属。界面以回执 `ownerRunId` 校准，即使界面尚未收到旧执行的结束事件，也不能将新消息直接算作该轮插话。若[采纳推送早于收件回执][adoption-tests]，只有同一实例、同一消息且执行 ID 与回执吻合，才能用该推送确认采纳。编辑重发、定时任务和系统触发保留各自的执行边界。

一轮普通对话可有多条输入、多次模型请求、工具调用和多个[助手回复段][conversation]。各条原话、附件、引用、处理状态和回复对象分别保留，工具结果按调用身份关联。[桌面分组][layout]保持各段原位，[轮级展示][disclosure]共用一份状态、计时和至多一个[过程开关][display]。排队不计时，缺可信起止时间时显示未知。重开、分页补齐和搜索定位沿用同一归属。

显式继续另起执行。桌面可合并展示并累计用时，通知仍按各自执行识别。跨执行核对采纳或回复时，逐次检查 [run_started 的 source_run_id][py:continuation_source]。仅凭相同的 `root_run_id`、时间接近或文字相邻都不足以建立关系。

## 待办提醒写到哪个会话？

[提醒投递][py:ReminderDeliveryOrchestrator.deliver_batch]分别决定历史落点与额外通知渠道。桌面在前台可能抑制通知，历史仍可写入 IM 会话。

1. 首次选择时，对仍有会话的 IM 绑定按会话分组。在每个会话的同一快照中取创建身份和最近真人交互时间。跨会话取时间最新者，同值以会话 ID 决定。绑定最近活跃时间只参与选定会话内的目的地选择。
2. 候选均无真人交互时，优先选仍在候选中的提醒来源会话，否则按会话 ID 稳定选取。没有有效绑定时只回退到仍存在的来源会话。两者都没有则投递失败。
3. 按[单次提醒冻结][py:TodoStore.freeze_occurrence_context]会话、创建时间、绑定身份、目的地、通知模式及本次渠道选择。重试复用原选择，遇同 ID 重建或绑定失效不改投。旧冻结记录缺创建时间时，原会话历史落点只能沿用 ID。没有原绑定和会话创建证据时不新发 IM。下次提醒重新选择。见[收件影响去向][py:test_received_input_routes_both_qq_messages_to_recent_human_session]、[无真人交互回退][py:test_origin_bound_session_is_deterministic_fallback_without_user_history]和[重建后拒投][py:test_frozen_reminder_rejects_recreated_session_before_persisting]。

## 通知、QQ 引用和 Core 行动各用什么证据？

- **结果通知**按[通知服务][py:NotificationService.on_terminal]识别的执行，向 [turn_inputs][py:turn_inputs] 查询起始任务和已采纳补充。通知及记忆召回都保留最新修正。成功时按[该执行的回复段与回复对象][display]提取[完整答复][py:completed_reply]，失败和中断不能借用其他执行的结果。[终态去重、恢复与审批提醒][notifications]另按各自事件身份处理。
- **QQ 引用**用 [SessionReader.assistant_turn][py:SessionReader.assistant_turn] 按原消息找回复。新收件核对回复对象和[实际采纳执行][py:reply_run_id]，排除未完成片段。旧消息在下一条输入或系统触发前查找，有执行身份时还须匹配。
- **Core 行动依据**由 [project_core_action_input][py:project_core_action_input] 限定在该动作当时可用的真人原话。等待审批时刚收到的插话不能追认为行动依据。仅当[延迟投递的来源标记和分享消息成对可信][py:has_system_task_trigger]时，独立分享才不妨碍真人任务核对。分享内容不算用户原话。

## 改动后从哪里验证？

从[输入顺序与编辑失活][py:test_input_queries_track_edits_and_journal_order]、[跨消费者混合历史][semantics-tests]开始。按影响补查[普通收件后编辑][py:TestEditResendLatestEndpoint.test_edit_after_ordinary_desktop_receipt]、[执行交接][steering-tests]、[桌面折叠与分页][desktop-tests]和[通知任务、审批与重放][notice-tests]。固定目标后[增加无关历史][py:test_input_queries_skip_same_kind_and_same_run_interference]，区分[常规读取和必要全读][cost]。历史验收与局限见 [194 记录][history]。

[py:SessionReader.snapshot]: ../../../agent/src/agent/sessions/reading/reader.py
[py:SessionRead.latest_editable_input]: ../../../agent/src/agent/sessions/reading/snapshot.py
[edit]: ../../../agent_bridge/src/agent_bridge/routes/meta.py
[py:SessionRead.latest_human_input_at]: ../../../agent/src/agent/sessions/reading/snapshot.py
[source]: ../../../agent/src/agent/sessions/business_index/text_views.py
[py:SessionRead.run_events]: ../../../agent/src/agent/sessions/reading/snapshot.py
[py:starts_execution]: ../../../agent/src/agent/sessions/steering.py
[py:iter_application_events]: ../../../agent/src/agent/sessions/steering.py
[py:project_turn]: ../../../agent/src/agent/memory_feed.py
[py:SessionRead.has_dialog_history]: ../../../agent/src/agent/sessions/reading/snapshot.py
[persistence]: session-persistence.md
[lifecycle]: execution-lifecycle.md
[conversation]: conversation.md
[layout]: ../../../frontend/src/pages/chat/components/turnLayout.ts
[adoption-tests]: ../../../frontend/src/stores/conversation.acceptance.test.ts
[disclosure]: ../../../frontend/src/pages/chat/components/turnDisclosure.ts
[py:continuation_source]: ../../../agent/src/agent/sessions/steering.py
[py:ReminderDeliveryOrchestrator.deliver_batch]: ../../../agent_bridge/src/agent_bridge/reminders.py
[py:TodoStore.freeze_occurrence_context]: ../../../agent/src/agent/todos/store.py
[py:test_received_input_routes_both_qq_messages_to_recent_human_session]: ../../../agent_bridge/tests/test_reminder_delivery.py
[py:test_origin_bound_session_is_deterministic_fallback_without_user_history]: ../../../agent_bridge/tests/test_reminder_delivery.py
[py:test_frozen_reminder_rejects_recreated_session_before_persisting]: ../../../agent_bridge/tests/test_reminder_delivery.py
[py:NotificationService.on_terminal]: ../../../agent_bridge/src/agent_bridge/notifications/service.py
[py:turn_inputs]: ../../../agent/src/agent/sessions/reading/turns.py
[py:completed_reply]: ../../../agent/src/agent/sessions/reading/turns.py
[py:SessionReader.assistant_turn]: ../../../agent/src/agent/sessions/reading/reader.py
[py:reply_run_id]: ../../../agent/src/agent/sessions/reading/turns.py
[py:project_core_action_input]: ../../../agent/src/agent/memory_feed.py
[py:has_system_task_trigger]: ../../../agent/src/agent/sessions/steering.py
[py:test_input_queries_track_edits_and_journal_order]: ../../../agent/tests/test_session_input_queries.py
[py:test_input_queries_skip_same_kind_and_same_run_interference]: ../../../agent/tests/test_session_input_queries.py
[py:TestEditResendLatestEndpoint.test_edit_after_ordinary_desktop_receipt]: ../../../agent_bridge/tests/test_meta_channel_routes.py
[semantics-tests]: ../../../agent/tests/test_session_event_semantics.py
[steering-tests]: ../../../agent/tests/test_runtime_steering.py
[desktop-tests]: ../../../frontend/src/pages/chat/components/MessageList.scroll.test.ts
[notice-tests]: ../../../agent_bridge/tests/test_notifications.py
[cost]: data-access-performance.md
[history]: ../../requirements/194-session-event-semantics-and-projections/progress.md
[access]: history-access.md
[diagnostics]: diagnostics.md
[display]: reply-display.md
[notifications]: notifications.md
