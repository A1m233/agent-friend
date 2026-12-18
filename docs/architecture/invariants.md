# 业务不变量

改动跨过模块边界时，先找最接近的用户场景。第三列链接到能区分正确与错误结果的回归用例。若条件或结果改变，同步更新末列专题、对应测试和本行。

## 消息到了哪里，哪次执行负责？

| 发生条件 | 必须守住的结果 | 回归用例能识别的错误 | 对应专题 |
| --- | --- | --- | --- |
| 连发三条，服务端把它们交给同一次执行 | 按消息 ID 逐条显示、确认，再关联实际执行 | [首条回执延迟，后两条气泡被合并][acceptance] | [前台状态][frontend] |
| 桌面发送后结果未知，核对回执得到 404 | 已有会话核实原身份且明确查无收件后可按原策略补交。新建会话保留未知状态 | [用户点重试又创建一次会话][startup] | [启动][startup-flow]、[收件核对][persistence] |
| 指定的原会话在准入后、写入前被同 ID 重建 | 写入时复核创建身份，拒绝过期请求 | [原消息落进新会话][py:test_input_target_is_checked_at_append_after_admission] | [会话写入][persistence] |
| 收件已落盘，绑定执行失败后重试同一请求 | 可找回原回执，失败的执行保持原结果 | [重启后补交同一输入又触发执行][py:test_recover_original_receipt_without_replaying_failed_execution] | [收件与恢复][persistence] |
| 普通真人输入恰好赶上本轮停止接收 | 以服务端接收截止为界，截止后的输入交给后继执行 | [旧执行还没退出就取走后继的消息][py:test_only_steerable_run_accepts_and_sealed_owner_cannot_consume_successor_input] | [执行交接][execution] |
| 旧消息和新收件混排，编辑又使部分事件失效 | 按日志位置选最后一条仍生效的输入作为编辑目标 | [时间戳更晚的旧消息抢走编辑目标][py:test_input_queries_track_edits_and_journal_order] | [输入语义][semantics] |
| 执行准备报完成，写入终态失败 | 向观察者报告失败 | [持久化回调抛错后仍发布成功][py:test_persistence_failure_never_publishes_success] | [执行终态][execution] |

## 模型、工具和记忆可以沿用哪些结果？

| 发生条件 | 必须守住的结果 | 回归用例能识别的错误 | 对应专题 |
| --- | --- | --- | --- |
| 模型服务拒绝超窗请求，缩减上下文后重试成功 | 只提交成功请求对应的压缩记录 | [两次模型请求留下两份压缩记录][py:test_provider_context_rejection_discards_candidate_and_commits_one_retry] | [上下文压缩][context] |
| 重启后继续含已完成工具调用的会话 | 依次恢复调用和结果，沿用已保存的结果 | [为了补全模型历史又执行一次工具][py:test_tool_transaction_restores_in_order_without_reinvoking_tool] | [模型与工具往返][conversation] |
| 桌面和 QQ 同时显示同一项审批 | 只接受仍在等待决定的请求 | [桌面已拒绝，旧 QQ 按钮又放行][py:test_desktop_wins_and_old_qq_decision_cannot_change_result] | [工具审批][approval] |
| 用户更正身份，本次核心记忆核对失败 | 即使旧值仍可读，依赖该身份的动作也要等待确认 | [把旧的哔哩哔哩 UID 视为已确认][py:test_failed_correction_cannot_use_old_identity_or_repeat_same_model_attempt] | [记忆与行动][memory] |
| 记忆抽取尚在进行，另一实例已撤回来源或删除原会话 | 丢弃对应的迟到结果，阻止同一旧材料再次排队 | [抽取返回后又写入已失去来源的经历][py:test_second_instance_prevents_inflight_result_and_stale_reenqueue] | [记忆来源][memory] |
| 自主陪伴把一条分享送入普通会话 | 目标会话记录助手消息，投递本身无需再调用目标会话模型 | [分享被写成用户发言并触发新回复][py:test_real_runtime_reuses_inner_and_delivers_without_target_model] | [主动分享][companionship] |

## 任务、提醒和消息会重复或串到别处吗？

| 发生条件 | 必须守住的结果 | 回归用例能识别的错误 | 对应专题 |
| --- | --- | --- | --- |
| 定时任务已有未结束的一次执行，用户改指令又点立即运行 | 原执行保留原指令，重叠的一次标为跳过 | [新指令改写已生成的执行快照][py:test_occurrence_is_idempotent_non_overlapping_and_freezes_task_snapshot] | [定时任务][scheduling] |
| 重启时发现已认领或已提交的任务 | 只释放尚未提交的认领。已提交的先核对终态，查不到则记中断 | [已提交的任务重新排队][py:test_claim_is_recoverable_before_submit_but_not_after] | [任务恢复][scheduling] |
| 待办提醒首次选择去向，多个有效 QQ 绑定都有真人交互 | 选择最近有真人交互的会话，计入尚未采纳的真人收件 | [只查旧消息，把提醒发回较早的来源会话][py:test_received_input_routes_both_qq_messages_to_recent_human_session] | [提醒去向][scheduling] |
| 提醒已记录目标会话的创建时间，重试前该会话被替换 | 复核原身份，保留新会话原状 | [仅凭同 ID 就对新会话执行日志恢复][py:test_frozen_reminder_rejects_recreated_session_before_persisting] | [提醒重试][scheduling] |
| 同次执行有多条已采纳输入和多段回复，终态又被重放 | 按本次采纳顺序构造任务，符合通知条件时只生成一份结果通知 | [下一轮的“查天气”混进上一轮的“整理照片”][py:test_one_notice_uses_the_applied_inputs_in_order_even_after_another_run] | [结果通知][notifications] |
| 用户补充要求后中断，显式继续才采纳补充 | 中断通知和此前的审批通知只使用当时已采纳的内容 | [“不要动原图”提前出现在原执行的任务里][py:test_approval_recovery_and_resume_keep_pending_input_separate] | [采纳与通知][notifications] |
| IM 投递已选定原绑定，用户切走再切回 | 原绑定已失效，保留已发事实，不继续新发 | [同一会话 ID 重新取得旧通知资格][py:test_persisted_targets_follow_binding_only_until_preparation] | [IM 投递][im] |
| QQ 流式正文已有完整回执，结束信号超时 | 保留正文已送达、结束未确认和重复风险，跳过正文补发 | [为了补结束信号重发整篇回复][py:test_done_failure_after_full_receipt_does_not_duplicate_body] | [IM 投递][im] |
| 更新 QQ 能力缓存时读取已有绑定失败 | 中止本次写入，保留原绑定 | [短暂读失败后用空状态覆盖绑定][py:test_transient_read_error_preserves_all_bindings] | [IM 状态][im] |

## 退出、删除和维护时，哪些数据必须留下？

| 发生条件 | 必须守住的结果 | 回归用例能识别的错误 | 对应专题 |
| --- | --- | --- | --- |
| 语音挂断初查为空，清理前刚收到一条输入 | 在删除保护内复核原始历史，保留已有收件的会话 | [依据挂断时的旧判断删掉新输入][py:test_voice_hangup_checks_saved_dialog] | [语音会话][voice] |
| 批量删除归档会话中途失败，沿用原操作 ID 重试 | 按原批次继续清理 | [第二项删除失败后，重试连带删掉后来归档的会话][py:TestDeleteSessionEndpoint.test_partly_deleted_batch_retries_exact_selection_after_second_unlink_fails] | [删除恢复][persistence] |
| 附件已从当前视图消失，原始记录仍有引用 | 隐藏会话、失效输入和内部记录中的引用仍计入保护范围 | [仅查可见消息，漏掉被编辑替换的附件][py:test_gc_reads_raw_inactive_internal_and_hidden_session_records] | [附件引用][attachments] |
| 附件回收扫描被取消或遇到损坏的会话记录 | 停止本轮清理，保留尚未查清引用的文件 | [拿不完整的引用集合删除附件][py:test_cancelled_or_corrupt_mark_never_enters_sweep] | [附件回收][attachments] |
| 桌面请求受控关闭 Bridge，在途工作未及时结束 | 关闭接口返回冲突，跳过退出回调 | [等待超时仍调用关闭回调][py:test_shutdown_calls_callback_only_after_successful_drain] | [桌面服务][desktop] |
| Windows 迁移后再次启动普通服务 | 未完成或无法读取的事务日志阻止普通启动。已标记完成或回滚的日志只待清理 | [把已标记回滚的事务再次当成待恢复事务][migration-test] | [数据迁移][migration] |

[frontend]: topics/frontend-state.md
[startup-flow]: topics/data-access-performance.md
[persistence]: topics/session-persistence.md
[execution]: topics/execution-lifecycle.md
[semantics]: topics/session-semantics.md
[context]: topics/context.md
[conversation]: topics/conversation.md
[approval]: topics/tools-approvals.md
[memory]: topics/memory.md
[companionship]: topics/companionship.md
[scheduling]: topics/scheduling.md
[notifications]: topics/notifications.md
[im]: topics/im.md
[voice]: topics/voice.md
[attachments]: topics/attachments.md
[desktop]: topics/desktop-runtime.md
[migration]: topics/migration.md

[acceptance]: ../../frontend/src/stores/conversation.acceptance.test.ts
[startup]: ../../frontend/src/stores/startupText.test.ts
[py:test_input_target_is_checked_at_append_after_admission]: ../../agent_bridge/tests/test_startup_input_target.py
[py:test_recover_original_receipt_without_replaying_failed_execution]: ../../agent_bridge/tests/test_human_input.py
[py:test_only_steerable_run_accepts_and_sealed_owner_cannot_consume_successor_input]: ../../agent/tests/test_runtime_steering.py
[py:test_input_queries_track_edits_and_journal_order]: ../../agent/tests/test_session_input_queries.py
[py:test_persistence_failure_never_publishes_success]: ../../agent/tests/test_run_timing.py
[py:test_provider_context_rejection_discards_candidate_and_commits_one_retry]: ../../agent/tests/test_context_summarizing.py
[py:test_tool_transaction_restores_in_order_without_reinvoking_tool]: ../../agent/tests/test_session_rollout.py
[py:test_desktop_wins_and_old_qq_decision_cannot_change_result]: ../../agent_bridge/tests/test_im_approvals.py
[py:test_failed_correction_cannot_use_old_identity_or_repeat_same_model_attempt]: ../../memory/tests/test_commit_contract.py
[py:test_second_instance_prevents_inflight_result_and_stale_reenqueue]: ../../memory/tests/test_commit_contract.py
[py:test_real_runtime_reuses_inner_and_delivers_without_target_model]: ../../agent_bridge/tests/test_companionship_runtime.py
[py:test_occurrence_is_idempotent_non_overlapping_and_freezes_task_snapshot]: ../../agent/tests/test_scheduled_tasks.py
[py:test_claim_is_recoverable_before_submit_but_not_after]: ../../agent/tests/test_scheduled_tasks.py
[py:test_received_input_routes_both_qq_messages_to_recent_human_session]: ../../agent_bridge/tests/test_reminder_delivery.py
[py:test_frozen_reminder_rejects_recreated_session_before_persisting]: ../../agent_bridge/tests/test_reminder_delivery.py
[py:test_one_notice_uses_the_applied_inputs_in_order_even_after_another_run]: ../../agent_bridge/tests/test_notifications.py
[py:test_approval_recovery_and_resume_keep_pending_input_separate]: ../../agent_bridge/tests/test_notifications.py
[py:test_done_failure_after_full_receipt_does_not_duplicate_body]: ../../agent_bridge/tests/test_im_delivery.py
[py:test_persisted_targets_follow_binding_only_until_preparation]: ../../agent_bridge/tests/test_scheduled_im_notifications.py
[py:test_transient_read_error_preserves_all_bindings]: ../../agent_bridge/tests/test_im_state.py
[py:test_voice_hangup_checks_saved_dialog]: ../../agent_bridge/tests/test_meta_channel_routes.py
[py:TestDeleteSessionEndpoint.test_partly_deleted_batch_retries_exact_selection_after_second_unlink_fails]: ../../agent_bridge/tests/test_meta_channel_routes.py
[py:test_gc_reads_raw_inactive_internal_and_hidden_session_records]: ../../agent/tests/test_attachment_reference_indexes.py
[py:test_cancelled_or_corrupt_mark_never_enters_sweep]: ../../agent/tests/test_attachment_reference_indexes.py
[py:test_shutdown_calls_callback_only_after_successful_drain]: ../../agent_bridge/tests/test_lifecycle.py
[migration-test]: ../../frontend/src-tauri/src/data_migration/journal.rs
