# 定时任务、待办与到期提醒

「每天九点整理日报」会在指定会话发起一次请求。「每天九点提醒我交日报」会为待办生成一条到期记录。后者可以有 Agent 回复，但**回复失败时，已写入的提醒仍然成立**。查漏跑、重复或错投，先分清计划、单次触发、执行和每条渠道回执。

## 到点时谁负责推进？

[Bridge 装配][assembly]把[定时任务驱动][py:ScheduledTaskDriver.run_due]和[提醒驱动][py:ReminderDriver.run_due]交给同一个进程内的[时钟协调器][py:ScheduleCoordinator]。服务修改计划后唤醒协调器。两个驱动可以并行，后台循环不会让同一个驱动重入。每个驱动先在自己的存储里生成到期记录并推进计划，再领取待处理记录。一次扫描、一次领取、一次实际执行的数量可以不同。

| 核对项 | 定时任务 | 待办提醒 |
| --- | --- | --- |
| 规则和身份 | [创建任务][py:ScheduledTaskService.create]得到 `task_id`。任务[按修订号更新][py:ScheduledTaskStore.update_task]，每次触发有独立 `occurrence_id`，冻结当时的任务版本、目标、指令、请求选项和 IM 开关。 | [创建待办][py:TodoService.create]可以同时添加多条提醒。待办、每条提醒各有 ID 和修订号。触发记录保存当时的标题、说明、计划时刻、时区和待办状态。 |
| 离线错过多次 | [任务存储][py:ScheduledTaskStore.create_due_occurrences]按任务与计划时刻去重，只取最近一次，记录合并范围，累计全部到期次数。最近一次也迟到超过默认七天时记为 `expired`。 | [待办存储][py:TodoStore.create_due_occurrences]只为打开的待办与启用的提醒生成记录。按提醒与计划时刻去重，合并到最近一次，成功新增一条只计一次，不套用任务的七天期限。 |
| 没有下一次 | 计划变为 `exhausted`，本次仍可能正在排队。 | 提醒变为 `exhausted`，待办仍保持打开状态，投递还可能等待重试。 |

两类计划都按[日历计算规则][py:next_fire_after]把本地时间换算为 UTC。一次性计划拒绝夏令时跳过的时刻，周期计划跳过不存在的时刻和月份中缺失的日期，重复时刻按 `fold` 区分。定时任务另支持[至少一小时的固定间隔][py:validate_schedule]，按 UTC 锚点推算。[待办入口][reminder-time]仅接受一次性与日历周期。

## 定时任务选哪个会话，何时算已执行？

[桌面表单][task-editor]选已有会话或先创建会话，再把目标 ID 写进任务。[管理工具][task-tool]允许显式指定目标或选择宿主提供的当前会话。`origin_session_id` 记录创建来源，派发使用 `target_session_id`。旧任务缺目标时暂停待确认，缺目标的旧触发记录在领取时拒绝。[目标校验][py:SessionRequestService.validate_target]排除已删除、归档和只读的内心活动会话。归档或删除目标会话，或在派发时发现目标不可用，都会尝试[暂停关联任务][py:ScheduledTaskStore.pause_for_target]。

1. **先查触发记录。** [领取][py:ScheduledTaskStore.claim_pending]绑定快照中的会话并分配或复用 `run_id`。驱动按跟踪器的剩余容量领取，停收时[交还本批尚未提交的部分][py:test_quiesce_during_batch_returns_only_unsubmitted_tail_for_resume]。技能激活或目标检查失败可以在提交前结束。只有仍持有同一次领取，才能记录这次失败。
2. **再查请求回执。** [派发][py:ScheduledTaskRunOrchestrator.dispatch_batch]先记 `submitted`，再以该执行 ID 和消息 ID `scheduled:{occurrence_id}` 调用[会话请求服务][py:SessionRequestService.submit]。因此 `submitted` 不能证明已接收或已开始。只有成功登记原请求的一方可交给运行时。明确拒绝可据实结算，提交结果未知时只核对原请求。不同任务命中同一会话时按[执行队列][execution]串行处理。查可取消的排队请求用[专用查询][py:SessionRequestStore.pending_scheduled]，近期历史页可能漏掉早先排队的请求。
3. **用执行终态核对结果。** [跟踪器][py:ScheduledRunTracker]按句柄版本记录开始与结束，短执行可以从已提交直接到终态。[任务历史][task-routes]单独展示等待审批的状态。`completed / end_turn` 只能证明这轮对话完成，外部操作是否成功、通知是否送达均需另查。

### 上次已经结束，为什么这次还没开始？

到期或[立即运行][py:ScheduledTaskService.run_now]时，先[核对上次已提交或运行中的触发][py:ScheduledRunTracker.reconcile]。跨库查询放在任务库写事务外，写入前再核对任务修订、计划点及原触发与执行身份。

| 查到的事实 | 如何处理下一次 |
| --- | --- |
| 上次已结束，记录还没更新 | 先补记上次的结果，再按计划判断。即使[写锁刚好在下一计划点解除][py:test_two_terminals_survive_sqlite_writer_and_next_plan_point]，也无需重跑上次任务。 |
| 同一任务确有未完成的触发 | 补跑期限内的新触发记为 `skipped`，原因是 `task_run_in_progress`。立即运行也遵守该规则。 |
| 无法读取、身份变化或结果冲突 | [暂缓这一项][py:test_one_unreadable_result_defers_only_that_plan_and_never_queues_manual_retry]并保留原计划点，其他任务仍可推进。手动请求返回错误，不在后台补发。 |

目标有效时，暂停或耗尽的任务也可立即运行，不消耗计划次数。[暂停][py:ScheduledTaskService.pause]和[软删除][py:ScheduledTaskService.delete]停止后续计划，保留已生成的记录。[恢复][py:ScheduledTaskService.resume]时重新校验目标，从未来时刻继续，不补暂停期间的执行。

### 结果保存失败或服务重启，能补到哪一步？

**先核实是否提交。** 提交标记写入未确认时，派发器不继续调用运行时。回读仍为 `claimed` 时按原租约处理。只有[确认在提交前中止且核实请求未登记][py:test_pre_submit_read_lock_only_proves_rejection_after_ledger_reopens]，才能根据缺少回执判定拒绝。提交后失联不能据此判定未执行。

**再核实已有结果。** 执行完成、请求回执落盘和触发记录更新可能发生在不同时间。[核对原执行][py:SessionRequestService.scheduled_terminal]时，按触发、会话和执行身份比对快照、会话终态和请求账本。结果或原因冲突时保留待核对。写后失去确认，先回读同一条记录，只补缺失的结果。[写入成功但回执丢失][py:test_ack_lost_after_commit_is_checked_before_rewrite_and_im_send]不会让原任务或已尝试的投递再执行一次。

跟踪器保留待补记的终态快照和原起止时间，释放执行句柄。单项失败后退避重试，按批轮换处理。[跟踪诊断][py:ScheduledRunTracker.diagnostics]记录待确认数量、最早失败时间、错误和下次重试间隔。关停时限时补记，仍有未确认项则报告未完成。重试关停只核对原记录。

[重启恢复][py:ScheduledTaskStore.recover_startup]仅把未提交的 `claimed` 放回待处理队列，保留原执行身份。跟踪器逐项核对 `submitted` 和 `running`，沿用已确认结果。原执行已失去所有者且可靠查无终态时才记为中断。读取失败或证据冲突留待复核，不重新派发。旧数据中若触发已结束、请求回执却未结算，[请求服务][py:SessionRequestService._recover_scheduled]只补记[身份匹配的回执][py:test_legacy_terminal_occurrence_repairs_only_a_matching_receipt]。

[Bridge][app]要等定时恢复流程完成且允许接收工作才启动调度。停收暂停新的领取，已提交的仍可跟踪。

### 还原旧数据后，今天已执行的任务会重跑吗？

[换机导入或主动恢复旧备份][migration]会替换会话和绑定，本机的定时任务、待办和触发记录独立留存。普通启动的补做规则不能直接用于这次替换。

- **历史触发。** 替换前按原执行核对[请求、触发和会话终态][py:original_results]。提交替换后沿用已确认结果，已提交但无法找回终态的记为中断，未提交的旧触发跳过。旧提醒、待发通知和未选定去向的旧工作不再取用新绑定。
- **后续计划。** [核对目标与绑定][py:LocalWork.retire]时，定时任务要求原会话的创建身份仍有效，开启 IM 通知的任务还需核对该会话的路由。提醒可能在多个会话中选择去向，因此要比较全部有效路由，并核实原始会话或无来源时的可用绑定。无法核实的任务暂停，提醒停用。原已停用的计划不自动开启。
- **下一次时间。** 仍有资格的计划按[同一截止时间][local-ledgers]跳过已过期的计划点，沿用原有次数上限。未来仍有计划点才继续调度。一次提交中断后，重复核对不会让过期的计划点重新生效。

见[有效计划、失效目标和未选定去向的对照][py:test_local_schedule_and_unselected_delivery_cannot_follow_import]。

### 会话里有结果，IM 会收到几条？

启用 `notify_bound_im` 的触发记录同时登记通知计划。[定时任务 IM 投递][py:ScheduledIMNotifications.deliver_pending]等待终态，只处理完成、失败、中断和拒绝。准备时取目标会话当时的全部绑定，按目的地去重并[固定正文和收件人][py:ScheduledNotificationStore.prepare]。没有绑定就跳过。[结果正文][py:final_run_text]按[通知取文规则][reply-display]选取，不能拿桌面当前可见的末条文字代替。只有正常完成才允许无标签正文回退。缺少可靠正文时发送执行状态和查看原会话的提示。读取已完成执行的历史出错时，通知记为失败。

执行时保留原会话创建身份。准备通知时才按目标冻结绑定，随后每个目的地[领取发送资格][py:ScheduledNotificationStore.claim]时先持久化 `unknown`，再[复核原目标并发送][py:IMRuntime.send_proactive]。准备前切回原会话可选中，准备后切走再切回则旧目标失效。永久删除、同 ID 重建或旧记录缺证时禁止新发。按[投递结果][py:ScheduledNotificationStore.settle]逐目标结算，回执保存出错只补记原事实。[IM 资格规则][im]也适用于重启后的待发项。

重启只继续未尝试的目的地，不重发失败或未知项。通知计划 `settled` 只表示没有待发项，具体结果查[逐目的地回执][py:ScheduledNotificationStore.summary]。这些回执和[桌面通知][notifications]都不改变执行结果。

## 待办关闭或提醒失败后，还会再提醒吗？

待办、初始提醒和[变更历史][py:append_change]在同一事务创建。后续[修改记录][py:TodoStore.history]也与相应业务变更共同提交。[聊天窗口][todo-native]经[桌面专用入口][todo-routes]记录用户操作。[待办工具][py:TodoManageTool.invoke]记录助手操作，有当前会话时一并记录会话 ID。普通公开写入保留未知来源，自动耗尽记为系统操作。历史能解释谁改了计划，是否送达要查单次记录及其各渠道回执。

- [完成或取消待办][py:TodoStore.set_todo_status]会停用活跃提醒，使未完成的待发、已领取和失败记录失效。重开待办不会自动恢复旧提醒。[修改提醒计划或启用状态][py:TodoStore.update_reminder]也会使对应的旧待投记录失效。投递前[复核领取与待办状态][py:TodoStore.occurrence_is_deliverable]，已经写入的会话事实或已发外部消息不会撤回。
- [领取提醒][py:TodoStore.claim_pending]时回收过期领取，并选取未失效且已到重试时间的记录。投递准备失败时由[提醒驱动][py:ReminderDriver.run_due]安排下次尝试。[提醒唤醒时间][py:TodoStore.next_wakeup_at]只计计划、待发和失败重试。若只剩已领取记录，租约到期本身不会唤醒提醒驱动。
- [投递编排][py:ReminderDeliveryOrchestrator.deliver_batch]按[最近真人交互、回退与冻结规则][meaning]选定本次历史落点和目的地。[智能模式][py:DestinationPolicy.decide]依据前台桌面和在线 IM 活动决定是否额外提醒。优先桌面时不发额外提示，仍写会话。选择全部渠道时，可同时发往选定的一个 IM 目的地和桌宠。每次新触发重新选择。
- 先用触发 ID 幂等写入 `todo_reminder` 会话事件，再处理固定提醒并记录会话投递 `delivered`。编排器将桌宠提示交给[通知服务][py:NotificationService.on_todo]后，旧渠道记录只留下委托凭据。随后同批同目标的提醒可合并发起一次系统触发。Agent 回复单独记录状态，失败不重跑已投递的提醒。
- [IM 固定提醒和 Agent 回复][py:TodoStore.list_deliveries]各有记录。按冻结的绑定及创建身份[领取发送资格][py:TodoStore.claim_im_delivery]。合并的 Agent 正文只有在每一项固定提醒都确认送达且仍有资格时才发送，不能拆分时整段跳过。[结算原回执][py:TodoStore.settle_im_delivery]失败不改写生成结果。结果未知不自动重发或改投。

## 界面上的重试会重做什么？

[定时任务页][task-page]的“立即运行”会请求一次新的触发，可能再次执行原指令。同一任务尚有未结束的触发时，仍受上面的跳过规则约束。要核实原有结果是否送到 QQ，查原触发对应的[逐目标通知状态][task-im-status]。没有通知数据或状态为 `disabled` 时，页面不显示这一栏。[待办历史][todo-history]加载失败时的“重试”只重新读取历史，不会重新投递。

## 变更后从哪里核对？

- 时钟与计划可对照[驱动并发][coordinator-tests]、[日历时区][time-tests]、[任务漏跑和快照][task-tests]与[提醒漏跑和失效][todo-tests]，尤其比较两类计数。
- 跨重启对照[提交前后][py:test_claim_is_recoverable_before_submit_but_not_after]、[已知终态恢复][py:test_schedule_recovery_preserves_durable_request_outcome]、[技能与执行跟踪][runner-tests]及[每个 IM 目的地的领取和回执][task-im-tests]。
- 待办核对[变更事务和操作人][history-tests]、[失败重试][driver-tests]、[冻结去向、批量回复和各渠道状态][reminder-tests]。单独检查[固定提醒超时但会话投递完成][py:test_im_unknown_is_recorded_without_pet_fallback_or_agent_message]。

[assembly]: ../../../agent_bridge/src/agent_bridge/assembly.py
[task-routes]: ../../../agent_bridge/src/agent_bridge/routes/scheduled_tasks.py
[py:ScheduledTaskService.pause]: ../../../agent/src/agent/scheduled_tasks/service.py
[py:ScheduledTaskService.delete]: ../../../agent/src/agent/scheduled_tasks/service.py
[py:ScheduledTaskStore.update_task]: ../../../agent/src/agent/scheduled_tasks/store.py
[py:append_change]: ../../../agent/src/agent/todos/history.py
[app]: ../../../agent_bridge/src/agent_bridge/app.py
[migration]: migration.md
[py:original_results]: ../../../agent_bridge/src/agent_bridge/migration_local/ledgers.py
[local-ledgers]: ../../../agent_bridge/src/agent_bridge/migration_local/ledgers.py
[py:LocalWork.retire]: ../../../agent_bridge/src/agent_bridge/migration_local/operation.py
[py:test_local_schedule_and_unselected_delivery_cannot_follow_import]: ../../../agent_bridge/tests/test_migration_local_work.py
[py:ScheduledTaskDriver.run_due]: ../../../agent/src/agent/scheduled_tasks/scheduler.py
[py:ReminderDriver.run_due]: ../../../agent/src/agent/todos/scheduler.py
[py:ScheduleCoordinator]: ../../../agent/src/agent/scheduling/coordinator.py
[py:ScheduledTaskService.create]: ../../../agent/src/agent/scheduled_tasks/service.py
[py:TodoService.create]: ../../../agent/src/agent/todos/service.py
[py:ScheduledTaskStore.create_due_occurrences]: ../../../agent/src/agent/scheduled_tasks/store.py
[py:TodoStore.create_due_occurrences]: ../../../agent/src/agent/todos/store.py
[py:next_fire_after]: ../../../agent/src/agent/scheduling/recurrence.py
[py:validate_schedule]: ../../../agent/src/agent/scheduling/recurrence.py
[reminder-time]: ../../../agent/src/agent/todos/recurrence.py
[task-editor]: ../../../frontend/src/pages/scheduled-tasks/TaskEditor.tsx
[task-tool]: ../../../agent/src/agent/tools/builtin/scheduled_task_manage/tool.py
[py:SessionRequestService.validate_target]: ../../../agent_bridge/src/agent_bridge/session_requests/service.py
[py:ScheduledTaskStore.pause_for_target]: ../../../agent/src/agent/scheduled_tasks/store.py
[py:ScheduledTaskService.run_now]: ../../../agent/src/agent/scheduled_tasks/service.py
[py:ScheduledTaskService.resume]: ../../../agent/src/agent/scheduled_tasks/service.py
[py:ScheduledTaskStore.claim_pending]: ../../../agent/src/agent/scheduled_tasks/store.py
[py:ScheduledTaskRunOrchestrator.dispatch_batch]: ../../../agent_bridge/src/agent_bridge/scheduled_tasks/runner.py
[py:SessionRequestService.submit]: ../../../agent_bridge/src/agent_bridge/session_requests/service.py
[execution]: execution-lifecycle.md
[py:SessionRequestStore.pending_scheduled]: ../../../agent/src/agent/session_requests/store.py
[py:ScheduledRunTracker]: ../../../agent_bridge/src/agent_bridge/scheduled_tasks/runner.py
[py:ScheduledTaskStore.recover_startup]: ../../../agent/src/agent/scheduled_tasks/store.py
[py:SessionRequestService.scheduled_terminal]: ../../../agent_bridge/src/agent_bridge/session_requests/service.py
[py:test_pre_submit_read_lock_only_proves_rejection_after_ledger_reopens]: ../../../agent_bridge/tests/test_session_request_observers.py
[py:SessionRequestService._recover_scheduled]: ../../../agent_bridge/src/agent_bridge/session_requests/service.py
[py:test_legacy_terminal_occurrence_repairs_only_a_matching_receipt]: ../../../agent_bridge/tests/test_session_request_observers.py
[py:ScheduledRunTracker.reconcile]: ../../../agent_bridge/src/agent_bridge/scheduled_tasks/runner.py
[py:ScheduledRunTracker.diagnostics]: ../../../agent_bridge/src/agent_bridge/scheduled_tasks/runner.py
[py:test_quiesce_during_batch_returns_only_unsubmitted_tail_for_resume]: ../../../agent_bridge/tests/test_scheduled_tracking.py
[py:test_two_terminals_survive_sqlite_writer_and_next_plan_point]: ../../../agent_bridge/tests/test_scheduled_tracking.py
[py:test_one_unreadable_result_defers_only_that_plan_and_never_queues_manual_retry]: ../../../agent_bridge/tests/test_scheduled_tracking.py
[py:test_ack_lost_after_commit_is_checked_before_rewrite_and_im_send]: ../../../agent_bridge/tests/test_scheduled_tracking.py
[py:ScheduledIMNotifications.deliver_pending]: ../../../agent_bridge/src/agent_bridge/scheduled_tasks/notifications.py
[py:ScheduledNotificationStore.prepare]: ../../../agent/src/agent/scheduled_tasks/delivery.py
[py:final_run_text]: ../../../agent_bridge/src/agent_bridge/scheduled_tasks/notifications.py
[im]: im.md
[py:ScheduledNotificationStore.claim]: ../../../agent/src/agent/scheduled_tasks/delivery.py
[py:IMRuntime.send_proactive]: ../../../agent_bridge/src/agent_bridge/protocols/im/runtime.py
[py:ScheduledNotificationStore.settle]: ../../../agent/src/agent/scheduled_tasks/delivery.py
[py:ScheduledNotificationStore.summary]: ../../../agent/src/agent/scheduled_tasks/delivery.py
[notifications]: notifications.md
[py:TodoStore.history]: ../../../agent/src/agent/todos/store.py
[todo-routes]: ../../../agent_bridge/src/agent_bridge/routes/todos.py
[py:TodoStore.set_todo_status]: ../../../agent/src/agent/todos/store.py
[py:TodoStore.update_reminder]: ../../../agent/src/agent/todos/store.py
[py:TodoStore.occurrence_is_deliverable]: ../../../agent/src/agent/todos/store.py
[py:TodoStore.claim_pending]: ../../../agent/src/agent/todos/store.py
[py:TodoStore.next_wakeup_at]: ../../../agent/src/agent/todos/store.py
[py:ReminderDeliveryOrchestrator.deliver_batch]: ../../../agent_bridge/src/agent_bridge/reminders.py
[meaning]: session-semantics.md
[py:DestinationPolicy.decide]: ../../../agent_bridge/src/agent_bridge/presence.py
[py:NotificationService.on_todo]: ../../../agent_bridge/src/agent_bridge/notifications/service.py
[py:TodoStore.list_deliveries]: ../../../agent/src/agent/todos/store.py
[py:TodoStore.claim_im_delivery]: ../../../agent/src/agent/todos/store.py
[py:TodoStore.settle_im_delivery]: ../../../agent/src/agent/todos/store.py
[coordinator-tests]: ../../../agent/tests/test_scheduling.py
[time-tests]: ../../../agent/tests/test_todo_recurrence.py
[task-tests]: ../../../agent/tests/test_scheduled_tasks.py
[todo-tests]: ../../../agent/tests/test_todo_service.py
[py:test_claim_is_recoverable_before_submit_but_not_after]: ../../../agent/tests/test_scheduled_tasks.py
[py:test_schedule_recovery_preserves_durable_request_outcome]: ../../../agent/tests/test_session_requests.py
[runner-tests]: ../../../agent_bridge/tests/test_scheduled_task_runner.py
[task-im-tests]: ../../../agent_bridge/tests/test_scheduled_im_notifications.py
[history-tests]: ../../../agent/tests/test_todo_history.py
[driver-tests]: ../../../agent/tests/test_reminder_scheduler.py
[reminder-tests]: ../../../agent_bridge/tests/test_reminder_delivery.py
[py:test_im_unknown_is_recorded_without_pet_fallback_or_agent_message]: ../../../agent_bridge/tests/test_reminder_delivery.py
[task-page]: ../../../frontend/src/pages/scheduled-tasks/App.tsx
[task-im-status]: ../../../frontend/src/pages/scheduled-tasks/IMNotificationStatus.tsx
[todo-history]: ../../../frontend/src/pages/todos/History.tsx
[todo-native]: ../../../frontend/src-tauri/src/todos/mod.rs
[py:TodoManageTool.invoke]: ../../../agent/src/agent/tools/builtin/todo_manage/tool.py
[reply-display]: reply-display.md
