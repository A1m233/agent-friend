# 一次执行如何开始、停止与交接

用户点了停止，又发来一句「改成只列清单」。旧回复可能还在收尾，新消息已经排队。查新消息的收件回执 `ownerRunId` 可以确认它归谁。旧执行有三个需要分别核对的时点。**关闭插话接收**后，新消息归后继。**进入结算**后，停止不能再改结果。**交还会话和工作名额**后，后继才有机会开始。

## 新输入何时归后继执行？

下图展示同一 Bridge 实例内，旧执行即将正常结束时，一条**新消息**可能走的两条路径。相同消息重试先[核对原收件][persistence]。

```mermaid
flowchart TD
    offer[桌面或 QQ 提交新输入] --> race{旧执行还接受插话吗}
    race -->|是| same[原执行写收件]
    same --> apply[在后续模型请求前采纳]
    apply --> loop[继续原执行的模型或工具循环]
    race -->|否| queued[交给已排队的后继或新建后继]
    queued --> ready[等旧执行结算并释放调度位置]
    ready --> run[后继获调度后写收件]
```

[桌面收件路由][ag-ui]和[已核实绑定的 QQ 入站][py:IMRouter.handle_inbound]进入 [SessionRequestService.receive_human][py:SessionRequestService.receive_human]。服务按会话串行核对消息与请求内容。桌面明确新建时跳过插话匹配，按[原创建记录][persistence]核对。向已有会话发送时，[RunScheduler.offer_user_input][py:RunScheduler.offer_user_input] 先试活动执行，再按排队顺序找仍接收输入的执行。若都不接收，服务会先复查原消息。旧执行可能在附件校验期间写完收件并退出，复查可以避免重复执行。客户端建议的 `run_id` 可能被替换。服务离开入场锁才等待写入回执。

带附件的输入同时请求切换模型时，[预查能否插话][py:RunScheduler.can_offer_user_input]用于决定按哪个模型校验附件。插话沿用原执行的模型。若旧执行在准备附件期间关闭接收，交给后继前要[按新模型复核附件能力][py:test_attachment_with_requested_model_is_checked_before_configuration_change]，校验失败时保留原会话配置。

[RunInputBuffer.offer][py:RunInputBuffer.offer] 与 [try_seal][py:RunInputBuffer.try_seal] 用同一把锁判定新消息与关闭接收的先后。缓冲区中已有同一消息 ID 时，先核对指纹，匹配时两次请求等同一份回执，不新增插话。还有输入待写、正在写入或待采纳时，执行不能正常结束。若旧执行先关闭接收，新输入就不能再进入它，即使它的快照仍是 `running`。见[旧执行尚未返回时提交后继输入][py:test_only_steerable_run_accepts_and_sealed_owner_cannot_consume_successor_input]。

执行仍接收插话时，[对话循环][conversation]可中断本次采样，阻止尚未派发的工具。已派发的操作仍按原身份核对结果。等待[审批][approvals]时也能收件，补充一句话不会撤销或批准原提议。[采纳与回复段归属][meaning]按已提交的批次判断。

**停止可能与写入交错。** 停止关闭新接收并唤醒等待回执的请求。原写入者仍负责核实在写的消息，附件保护保留到写入结束。[正在提交的采纳批次][py:RunInputBuffer.applying]保留原顺序，由执行者核对同一批消息 ID。对照[采纳前后各停一次][py:test_stop_at_input_checkpoint_leaves_one_interrupted_owner_and_one_successor]，旧执行都可能没有发起模型请求，只有已提交的批次留下 `input_applied`。已收未采纳的输入仍归原执行，新消息交给后继不会自动带上它。

## 排队、开始和收件各能证明什么？

| 观察到的事实 | 能据此判断的进度 |
| --- | --- |
| [调度器][py:RunScheduler.submit]中的 `queued` | 尚未取得工作名额，计入全局和单会话等待上限，没有开始时间。各会话按优先级、同优先级按入队顺序等待。 |
| [句柄进入 running][py:RunHandle.mark_running] | 空闲工作线程已领取请求、占用会话并记下 `started_at`。排队时间不计入执行用时。此时仍可能在等会话保护或恢复历史，甚至[运行事件列表仍为空][py:test_admitted_run_has_empty_journal_before_conversation_is_ready]。 |
| 普通输入的 `user_input_received` | 该条消息已保存。执行者可以先收件，再[绑定持久会话][py:SessionBridge.bind_persistent]。运行快照的 `input_accepted` 不能逐条证明插话已采纳。启动时更早的本地等待见[启动与数据读取][cost]。 |
| [会话日志中的 run_started][py:Conversation.append_run_started_event] | 执行已经绑定，记录执行 ID、所属 Bridge 实例及调度时的开始时间。它可以晚于首条收件写入。模型是否已收到请求还需单独核对。 |

**换会话仍受同一组上限约束。** 例如[只有一个工作名额和一个等待名额][py:test_single_slot_is_owned_by_actual_worker_and_queue_can_be_reused]，会话甲正在运行、乙在排队，此时丙的交互请求会被拒绝，低优先级请求会被跳过。交互请求可按策略取消同会话可替换的低优先级工作，已排队的定时请求保留。等待中的同键后台工作可合并。[领取时再检查有效期][py:test_cross_session_expiry_at_claim_and_deduplication_at_capacity]，排队中过期的请求不进入执行器。

**入口不同，排队证据也不同。** 启用 AgentRuntime 时，`/ag-ui/run` 和[定时任务][py:ScheduledTaskRunOrchestrator.dispatch_batch]走 [SessionRequestService.submit][py:SessionRequestService.submit]，按执行 ID 先登记请求账本，再交给调度器。它们各自启动执行，没有普通输入缓冲区。[只有已登记请求的状态变化更新请求账本][py:SessionRequestService._observe_request]。普通收件走会话日志，查不到请求账本行不能推断发送失败。[编辑重发][meta]遇同会话交互工作会拒绝，不能当作插话排入。

**谁能执行，谁能写日志？** [AgentRuntime.submit][py:AgentRuntime.submit] 给请求绑定[本次 Bridge 启动身份][py:RuntimeInstanceIdentity]。同一调度器内每个会话最多有一个活动执行。[Bridge 装配][assembly]还用 [SessionTurnCoordinator.hold][py:SessionTurnCoordinator.hold] 协调执行与其他会话操作，已绑定的终态写入会再次取得这份保护。跨进程写入权由[会话写入租约][persistence]约束。[驻留状态][py:SessionManager.start_conversation]可以跨执行持有租约。结束一次执行不会自动让另一进程取得写入权，[旧执行者也不能继续写同名新会话][py:test_stale_conversation_cannot_write_to_new_generation]。

## 停止成功后，为什么还没结束？

[桌面停止接口][runs]按会话 ID、执行 ID 和 `desktop_text` 控制范围核对目标。若传入 `expectedRuntimeInstanceId`，也会核对 Bridge 实例。实例、会话或范围不符返回 409，找不到执行返回 404。核对通过后，[停止][py:RunHandle.begin_cancel]与[进入结算][py:RunHandle.finish_once]由同一把锁判定先后。

| 停止时的进度 | 结果和下一步 |
| --- | --- |
| [仍在排队][py:RunScheduler.cancel_run] | 立即撤下并结算为取消，归还等待名额，没有执行开始时间。 |
| 正在准备或执行 | 首次受理返回 `accepted`，再次请求可返回 `already_requested`。只有首次受理才通知审批和命令服务协作停止。[结束时间要等实际结算][py:test_terminal_clock_shared_with_persistence_and_cancel_does_not_finish]。 |
| 正在保存最终结果 | HTTP 409 的 `run_finalizing` 表示停止已来不及。[桌面只查询原执行][stop-ui]或等待推送，不再重发停止。 |
| 已有终态 | 返回 `already_terminal` 和原快照。[保存期间停止或复用执行 ID][py:test_stop_during_commit_and_reused_id_leave_original_owner_untouched]都不能改写原结果。 |

停止先被受理时，随后正常返回也按中断结算。停止阻止新的模型请求和工具派发，[刚返回的审批][py:test_stop_at_approval_return_blocks_the_action]也不能越过停止。已派发的工作按原身份核实，[命令结果和资源释放][commands]分别确认，回执未知时不能重投。**断开连接也不一定停止执行。** [主消费者退出][py:RunHandle.abandon_consumer]按请求策略处理，具体入口和推送订阅的区别见 [Bridge 连接与协议][bridge]。

用户可见的正常执行需要 `TurnDone`。流自然结束却缺少它时，[运行时判为失败][py:test_user_visible_runner_without_turn_done_fails_with_stable_reason]。只写记忆的系统任务允许静默结束。收到 `TurnDone` 后仍要结算。

每个句柄只结算一次。已绑定时先调用[终态写入][py:Conversation.append_run_terminal_event]，再发布终态快照。写入报错或已有记录时，[按原执行和实例核实][py:persist_run_terminal]，确认后沿用原结果、原因和结束时间。无法确认时[不能发布成功][py:test_persistence_failure_never_publishes_success]。执行本身已失败且写入也失败时，[保留原失败原因][py:test_bound_failure_keeps_original_reason_when_terminal_write_also_fails]。调度器在工作线程退出本次执行时才释放同会话位置，后继无需等旧客户端读完。

绑定前就失败时，只有[核实首条收件属于该执行及实例][py:SessionManager.append_unbound_input_terminal]才能补记终态。同步仍不确定或另一实例先写入时，可能留下[有收件、无采纳、无终态][py:test_recover_original_receipt_without_replaying_failed_execution]的历史。仅凭收件不能自动重跑或认定可继续。

## 显式继续会执行哪次任务？

[继续入口][meta]预留空闲会话，取得会话保护，用 [SessionRead.continuation][py:SessionRead.continuation] 选择当前任务最近一次停止的尝试。绑定后再次按[同一资格判断][py:continuation_target]核对来源。允许中断或有可恢复错误的尝试，已完成、新任务替换、来源过期或仍有未闭合的工具请求均阻止继续。见[并发继续与过期重试][py:TestContinueToolResultEndpoint.test_runtime_continuation_survives_lifecycle_events_and_rejects_stale_requests]。

Bridge 提交新的执行，记录直接来源 `source_run_id` 与根执行 `root_run_id`，并为它单独准备接收插话的缓冲区。[Conversation.continue_after_tool_error][py:Conversation.continue_after_tool_error] 沿用原任务和已提交的结果，从直接来源读取[未采纳输入，不重复写原话][py:test_explicit_resume_applies_interrupted_inputs_without_resending_root]。

## 断线、退出与重启后还能核对什么？

- **断线重连**时先从[运行查询][runs]核对实例、执行和快照版本。[运行事件日志][py:ListenerRegistry.run_event_journal]有容量限制，[近期终态也会过期][py:test_recent_terminal_snapshots_obey_capacity_and_ttl]。如何判断能否补读见 [Bridge 的事件序号与缺口][bridge]。补不齐时须回查持久记录。
- **受控退出**时，`quiesce` 停止接入新工作，保留已接入的请求。[drain][py:RunScheduler.drain] 取消排队工作，先给活动执行留出完成时间，再请求协作取消并限时等待。若仍有活动执行，[Bridge 的 shutdown][py:BridgeLifecycleController.shutdown] 返回 409，[不调用关闭回调][py:test_shutdown_calls_callback_only_after_successful_drain]。这份结果只描述调度器的工作。
- **停机超时**后，只有[配置重启受阻且通过核验][desktop]才可恢复原服务接收。最终停止时，[旧工作线程尚未返回][py:test_stop_removes_waiters_and_never_leaks_capacity]就保留占用，待其返回后重试停止。旧线程退出并清理完成后，才能复用调度器。
- **重启**时，[请求账本恢复][py:SessionRequestStore.recover]对未结算的非定时请求查同会话、同执行的日志终态，确认查无才记为中断，读取失败保留待核对，不重放队列。[定时请求][scheduling]由定时任务服务结合原触发核对。

[会话恢复器][py:ToolTransactionReconciler.reconcile_session]另行核对旧实例的开始记录和工具事务。能取回结果就补写，确认工具事务已丢失时记录中断，无法核实的外部效果仍记为未知。探测结果为运行中或未知时，工具请求保持未闭合，阻止继续。旧实例有开始记录、没有未闭合工具且缺终态时，可补记中断。对照[只有模型执行的旧实例][py:test_model_only_lost_owner_notifies_after_durable_terminal_once]和[四种工具恢复结果][py:test_restart_recovery_eligibility_follows_real_transaction_reconciliation]。

[persistence]: session-persistence.md
[meaning]: session-semantics.md
[cost]: data-access-performance.md
[ag-ui]: ../../../agent_bridge/src/agent_bridge/protocols/ag_ui/routes.py
[py:IMRouter.handle_inbound]: ../../../agent_bridge/src/agent_bridge/protocols/im/router.py
[py:SessionRequestService.receive_human]: ../../../agent_bridge/src/agent_bridge/session_requests/service.py
[py:RunScheduler.offer_user_input]: ../../../agent/src/agent/runtime/scheduler.py
[py:RunScheduler.can_offer_user_input]: ../../../agent/src/agent/runtime/scheduler.py
[py:test_attachment_with_requested_model_is_checked_before_configuration_change]: ../../../agent_bridge/tests/test_ordinary_input_target.py
[py:RunInputBuffer.offer]: ../../../agent/src/agent/runtime/steering.py
[py:RunInputBuffer.try_seal]: ../../../agent/src/agent/runtime/steering.py
[py:test_only_steerable_run_accepts_and_sealed_owner_cannot_consume_successor_input]: ../../../agent/tests/test_runtime_steering.py
[py:RunInputBuffer.applying]: ../../../agent/src/agent/runtime/steering.py
[py:test_stop_at_input_checkpoint_leaves_one_interrupted_owner_and_one_successor]: ../../../agent_bridge/tests/test_input_stop.py
[py:test_single_slot_is_owned_by_actual_worker_and_queue_can_be_reused]: ../../../agent/tests/test_worker_lifecycle.py
[py:test_cross_session_expiry_at_claim_and_deduplication_at_capacity]: ../../../agent/tests/test_worker_lifecycle.py
[py:RunScheduler.submit]: ../../../agent/src/agent/runtime/scheduler.py
[py:RunHandle.mark_running]: ../../../agent/src/agent/runtime/models.py
[py:test_admitted_run_has_empty_journal_before_conversation_is_ready]: ../../../agent_bridge/tests/test_run_routes.py
[py:SessionBridge.bind_persistent]: ../../../agent_bridge/src/agent_bridge/session_bridge.py
[py:Conversation.append_run_started_event]: ../../../agent/src/agent/conversation.py
[py:ScheduledTaskRunOrchestrator.dispatch_batch]: ../../../agent_bridge/src/agent_bridge/scheduled_tasks/runner.py
[py:SessionRequestService.submit]: ../../../agent_bridge/src/agent_bridge/session_requests/service.py
[py:SessionRequestService._observe_request]: ../../../agent_bridge/src/agent_bridge/session_requests/service.py
[meta]: ../../../agent_bridge/src/agent_bridge/routes/meta.py
[py:AgentRuntime.submit]: ../../../agent/src/agent/runtime/__init__.py
[py:RuntimeInstanceIdentity]: ../../../agent/src/agent/runtime/identity.py
[assembly]: ../../../agent_bridge/src/agent_bridge/assembly.py
[py:SessionTurnCoordinator.hold]: ../../../agent_bridge/src/agent_bridge/session_turns.py
[py:SessionManager.start_conversation]: ../../../agent/src/agent/sessions/manager.py
[py:test_stale_conversation_cannot_write_to_new_generation]: ../../../agent/tests/test_session_rollout.py
[runs]: ../../../agent_bridge/src/agent_bridge/routes/runs.py
[py:RunHandle.begin_cancel]: ../../../agent/src/agent/runtime/models.py
[stop-ui]: ../../../frontend/src/stores/runCancellation.ts
[py:test_stop_during_commit_and_reused_id_leave_original_owner_untouched]: ../../../agent/tests/test_worker_lifecycle.py
[py:test_stop_at_approval_return_blocks_the_action]: ../../../agent/tests/test_conversation_steering.py
[commands]: command-runtime.md
[py:persist_run_terminal]: ../../../agent/src/agent/runtime/terminal.py
[py:RunScheduler.cancel_run]: ../../../agent/src/agent/runtime/scheduler.py
[py:test_terminal_clock_shared_with_persistence_and_cancel_does_not_finish]: ../../../agent/tests/test_run_timing.py
[py:RunHandle.abandon_consumer]: ../../../agent/src/agent/runtime/models.py
[py:test_user_visible_runner_without_turn_done_fails_with_stable_reason]: ../../../agent/tests/test_runtime_dispatch.py
[py:RunHandle.finish_once]: ../../../agent/src/agent/runtime/models.py
[py:Conversation.append_run_terminal_event]: ../../../agent/src/agent/conversation.py
[py:test_persistence_failure_never_publishes_success]: ../../../agent/tests/test_run_timing.py
[py:test_bound_failure_keeps_original_reason_when_terminal_write_also_fails]: ../../../agent_bridge/tests/test_human_input.py
[py:SessionManager.append_unbound_input_terminal]: ../../../agent/src/agent/sessions/manager.py
[py:test_recover_original_receipt_without_replaying_failed_execution]: ../../../agent_bridge/tests/test_human_input.py
[py:SessionRead.continuation]: ../../../agent/src/agent/sessions/reading/snapshot.py
[py:continuation_target]: ../../../agent/src/agent/sessions/continuation.py
[py:TestContinueToolResultEndpoint.test_runtime_continuation_survives_lifecycle_events_and_rejects_stale_requests]: ../../../agent_bridge/tests/test_meta_channel_routes.py
[py:Conversation.continue_after_tool_error]: ../../../agent/src/agent/conversation.py
[py:test_explicit_resume_applies_interrupted_inputs_without_resending_root]: ../../../agent/tests/test_conversation_steering.py
[py:ListenerRegistry.run_event_journal]: ../../../agent/src/agent/runtime/listeners.py
[py:test_recent_terminal_snapshots_obey_capacity_and_ttl]: ../../../agent/tests/test_runtime_lifecycle.py
[py:RunScheduler.drain]: ../../../agent/src/agent/runtime/scheduler.py
[py:BridgeLifecycleController.shutdown]: ../../../agent_bridge/src/agent_bridge/lifecycle.py
[py:test_shutdown_calls_callback_only_after_successful_drain]: ../../../agent_bridge/tests/test_lifecycle.py
[py:SessionRequestStore.recover]: ../../../agent/src/agent/session_requests/store.py
[py:ToolTransactionReconciler.reconcile_session]: ../../../agent/src/agent/sessions/recovery.py
[py:test_model_only_lost_owner_notifies_after_durable_terminal_once]: ../../../agent/tests/test_session_recovery.py
[py:test_restart_recovery_eligibility_follows_real_transaction_reconciliation]: ../../../agent/tests/test_task_continuation.py
[conversation]: conversation.md
[approvals]: tools-approvals.md
[bridge]: bridge.md
[desktop]: desktop-runtime.md
[scheduling]: scheduling.md
[py:test_stop_removes_waiters_and_never_leaks_capacity]: ../../../agent/tests/test_worker_lifecycle.py
