# 失败、恢复与兼容

“重试”可能只查一次回执，也可能新建执行、再次调用工具或再次向外发消息。先确定**最后一次有证据的动作**。同一条消息可以已经收件、尚未采纳，也可以已经执行、只差送达。沿下表找到第一个无法确认的环节，只在这一层判断能否继续。

## 消息没回，能再发吗？

| 现场 | 先查什么 | 哪一步可以继续 |
| --- | --- | --- |
| 已有气泡，提交超时或返回 503 | 按[发送路径][persistence]保留原会话、消息 ID 和请求内容。[启动发送][transport]还要核对目标创建身份和请求指纹 | 查到收件就沿 `ownerRunId` 查执行。[找回回执不会重跑失败的执行][py:test_recover_original_receipt_without_replaying_failed_execution]。仍查不清时保留未确认，不能换 ID 重投 |
| 启动发送遇到 404 | 区分[原会话、新建目标、旧 Bridge][startup-tests]。先查是提交接口还是回执接口返回 404 | 核对回执时，已核实原会话且查无收件才补交原请求。新建目标可能已收件后被删，停止补交。旧服务缺少目标校验接口时可恢复草稿，不能降级发送 |
| 带文件的消息没回，草稿又过期了 | 先查[原输入的收件记录][py:test_input_receipts_survive_lost_ack_and_expired_draft]，再按 `asset_id` 核对[附件原件][attachments] | 已确认的请求可从原记录找回附件身份。草稿过期不能证明消息丢失。回收时若[引用核对][py:reconcile_attachments]被取消或历史损坏，放弃本次清扫 |
| 停止后还在等，重连后出现另一条回复 | 对照 [Bridge 实例、执行 ID 和事件序号][bridge]，分开查原执行终态和新消息的[实际归属与采纳][semantics] | 停止受理后仍要等结算。[实例不符][py:test_cancel_rejects_a_different_runtime_instance]时停止控制旧目标。事件有缺口或实例更换时，回到持久历史核对 |
| 重启后原任务没有继续 | 先辨认入口。普通收件查会话日志。登记在[执行请求账本][py:SessionRequestStore.recover]的未结算项按会话和执行查终态，查不到记中断 | 账本恢复不重放排队请求。[显式继续][execution]只接受当前任务最近一次符合条件的中断或可恢复失败。来源已变化、已完成或工具尚未闭合时停止 |

## 回复中断，已经做过的事会再做吗？

| 现场 | 先查什么 | 恢复边界 |
| --- | --- | --- |
| 文字输出一半又从头出现 | 查[模型请求][providers]的尝试次数、错误类别和消费者是否允许重置输出 | [流式重试][py:LLMClient._stream_with_network_retries]只对允许重试的网络或临时服务错误生效。文字已输出还需显式支持重置。图片已开始或模型已发结束事件时停止这类重试 |
| 工具卡停在执行中，命令可能已写文件 | 用会话、执行和工具调用 ID 关联[审批与派发][tools]、检查点和[命令结果][commands] | [工具恢复器][py:ToolTransactionReconciler.reconcile_session]可补写已取得的结果。仍在运行或探测未知时保留未闭合。确认失联后可记录中断，外部效果仍可能未知。见[四种探测结果][py:test_restart_recovery_eligibility_follows_real_transaction_reconciliation] |
| Windows 命令已结束，工作区仍被占用 | 查[工作区][workspace]的目录身份、写入者和资源关闭记录 | [执行退出但资源未核实][py:test_only_proven_resource_release_unlocks_workspace_and_profile]时保留占用。资源结清后解除原占用，维护不重新计量或重跑原命令 |
| 回答已结束，重开后仍没有新记忆 | 按来源事件查[记忆][memory]的待抽取记录、冷却期和来源是否已撤回 | [延迟抽取][py:AsyncExtractionWorker._drain]等冷却结束后由后续活动触发，[每批最多处理两条][py:test_failed_turns_survive_restart_and_resume_at_most_two]。材料与原身份不符时暂停该条抽取 |

## 任务做过了，提醒或消息为什么没到？

| 现场 | 先查什么 | 可以补什么 |
| --- | --- | --- |
| 定时任务重启后没再跑 | 按 `occurrence_id` 查[这一次触发][scheduling]的快照、状态和 `run_id` | [启动恢复][py:ScheduledTaskStore.recover_startup]将 `claimed` 放回待处理队列。`submitted` 和 `running` 按已知终态结算，缺少终态时[记为中断][py:test_claim_is_recoverable_before_submit_but_not_after] |
| 待办已写进会话，QQ 没收到 | 按触发记录查冻结目标、会话创建时间、固定提醒和后续回复各自的投递记录 | [同 ID 会话已重建][py:test_frozen_reminder_rejects_recreated_session_before_persisting]时拒绝沿用原目标。旧记录缺创建时间时只能核对 ID。[固定提醒投递未知][py:test_im_unknown_is_recorded_without_pet_fallback_or_agent_message]时不能据此追加 QQ 回复 |
| QQ 回复只出现前半段 | 核对[平台回执][im]确认的文字前缀、消息 ID 和错误是否可恢复 | 前缀匹配且允许恢复时，[最多静态补一次剩余正文][py:recover_reply]。全文已确认便不重发。原帧结果未知时，即使补发成功也保留重复风险 |
| 主动分享在会话里可见，外发结果不明 | 按 `delivery_id` 分开查[目标会话写入][companionship]和 IM 状态 | 重开投递库时，遗留的 `sending` 转为 `unknown`。[可补来源会话的状态反馈][py:test_uncertain_send_survives_restart_and_reports_once_when_source_idle]，不自动再发给对方 |
| 有结果却没弹窗，重连后也没响 | 先查[通知][notifications]的来源是否仍有效、桌面是否锁定或正查看该会话，再按通知 ID、版本和展示尝试查回执 | 同一次[展示回执可重复确认][py:test_routes_receipt_is_idempotent_and_memory_is_not_generation]。文案生成不能证明已经展示。[重连不补播到达音][py:test_live_sound_crosses_sse_once_and_reconnection_has_no_replay] |

## 重开、更新或导入后，哪些旧记录还能用？

| 现场 | 先查什么 | 能恢复到哪里 |
| --- | --- | --- |
| 会话末尾残缺，或编辑时退出 | 先找[已发布的编辑意图][py:recover_if_needed]，核对原会话、历史前缀和已写入的增量 | 匹配才补齐编辑。[发现其他写入][py:test_conflicting_write_blocks_repair_without_modifying_evidence]时保留现场。普通断尾走[会话恢复][persistence]，不能用末尾损坏掩盖中段缺口 |
| 批量删除中途失败 | 查 `operation_id`、冻结目标和逐项进度 | [自动恢复][py:SessionDeletions.recover]补做已删项的关联清理。未删项按原操作续做。旧客户端缺 ID 且无法唯一识别批次时，不能按当前归档列表重选 |
| 旧会话能看却不能继续对话 | 查[模型历史][context]有无记录、格式版本和最后一份完整提交 | 只有旧业务消息时先建迁移检查点。已有模型历史却无法校验时，[恢复入口][py:restore_rollout]可退到先前已验证的提交。遇到[未知格式且无可用提交][py:test_unknown_rollout_schema_blocks_writable_runtime_without_business_fallback]时阻止可写执行 |
| QQ 绑定像是消失了 | 区分网关重连记录和[绑定文件][im-state]。后者只有文件不存在才按空处理 | [旧版绑定][im-state-tests]可缺能力缓存与上次交互时间。读失败、结构损坏或版本未知时保留原文件，停止依赖此次读取的改写 |
| 第二个桌面实例打不开，或重启服务后仍不可用 | 先查[桌面实例归属][instance]，再查[服务主管][desktop]的操作、错误和实际就绪结果 | 开发版与安装版共享实例域，不能同时运行。端口有响应不能证明进程归属。受控重启被拒后，即使主管显示就绪，仍需核实 Bridge 是否接收新工作 |
| Windows 更新中断 | 按安装根查[安装事务][installer]的提交标记，再核对[活动回执和构建身份][integrity] | 再次安装时，未提交的按快照回滚，已提交的补历史和清理。有多个已建立事务时停止自动恢复。身份不符时不能启动该[安装运行时][packaging] |
| Windows 数据导入中断 | 查[迁移日志][journal]和最近备份。仅一项未完成时走[启动恢复][migration]，已完成或已回滚的只清理残留 | 日志损坏、版本未知或多项未完成时阻止普通服务启动。旧 v1 若漏记回滚，后续写入可能被备份覆盖。恢复后段已启动 Bridge，不能据此假定所有写入都暂停 |

若仍缺少关键记录，按[诊断证据][diagnostics]核对运行版本、采集范围和缺口。报告中分别写明已确认的动作、结果未知的动作和仍需核对的外部状态。

[persistence]: topics/session-persistence.md
[transport]: ../../frontend/src/stores/chatInputTransport.ts
[py:test_recover_original_receipt_without_replaying_failed_execution]: ../../agent_bridge/tests/test_human_input.py
[startup-tests]: ../../frontend/src/stores/startupText.test.ts
[py:test_input_receipts_survive_lost_ack_and_expired_draft]: ../../agent_bridge/tests/test_human_input.py
[attachments]: topics/attachments.md
[py:reconcile_attachments]: ../../agent_bridge/src/agent_bridge/attachment_reconciliation.py
[bridge]: topics/bridge.md
[semantics]: topics/session-semantics.md
[py:test_cancel_rejects_a_different_runtime_instance]: ../../agent_bridge/tests/test_run_routes.py
[py:SessionRequestStore.recover]: ../../agent/src/agent/session_requests/store.py
[execution]: topics/execution-lifecycle.md
[providers]: topics/providers.md
[py:LLMClient._stream_with_network_retries]: ../../llm_providers/src/llm_providers/client.py
[tools]: topics/tools-approvals.md
[commands]: topics/command-runtime.md
[py:ToolTransactionReconciler.reconcile_session]: ../../agent/src/agent/sessions/recovery.py
[py:test_restart_recovery_eligibility_follows_real_transaction_reconciliation]: ../../agent/tests/test_task_continuation.py
[workspace]: topics/session-workspace.md
[py:test_only_proven_resource_release_unlocks_workspace_and_profile]: ../../agent/tests/test_session_workspace_recovery.py
[memory]: topics/memory.md
[py:AsyncExtractionWorker._drain]: ../../memory/src/memory/extraction/worker.py
[py:test_failed_turns_survive_restart_and_resume_at_most_two]: ../../memory/tests/test_deferred_extraction.py
[scheduling]: topics/scheduling.md
[py:ScheduledTaskStore.recover_startup]: ../../agent/src/agent/scheduled_tasks/store.py
[py:test_claim_is_recoverable_before_submit_but_not_after]: ../../agent/tests/test_scheduled_tasks.py
[py:test_frozen_reminder_rejects_recreated_session_before_persisting]: ../../agent_bridge/tests/test_reminder_delivery.py
[py:test_im_unknown_is_recorded_without_pet_fallback_or_agent_message]: ../../agent_bridge/tests/test_reminder_delivery.py
[im]: topics/im.md
[py:recover_reply]: ../../agent_bridge/src/agent_bridge/protocols/im/delivery/recovery.py
[companionship]: topics/companionship.md
[py:test_uncertain_send_survives_restart_and_reports_once_when_source_idle]: ../../agent_bridge/tests/test_session_delivery_service.py
[notifications]: topics/notifications.md
[py:test_routes_receipt_is_idempotent_and_memory_is_not_generation]: ../../agent_bridge/tests/test_notifications.py
[py:test_live_sound_crosses_sse_once_and_reconnection_has_no_replay]: ../../agent_bridge/tests/test_notifications.py
[py:recover_if_needed]: ../../agent/src/agent/sessions/edit_journal.py
[py:test_conflicting_write_blocks_repair_without_modifying_evidence]: ../../agent/tests/test_session_edit_publication.py
[py:SessionDeletions.recover]: ../../agent/src/agent/sessions/deletion.py
[context]: topics/context.md
[py:restore_rollout]: ../../agent/src/agent/sessions/rollout.py
[py:test_unknown_rollout_schema_blocks_writable_runtime_without_business_fallback]: ../../agent/tests/test_session_rollout.py
[im-state]: ../../agent_bridge/src/agent_bridge/protocols/im/state.py
[im-state-tests]: ../../agent_bridge/tests/test_im_state.py
[instance]: ../../frontend/src-tauri/src/desktop_instance.rs
[desktop]: topics/desktop-runtime.md
[installer]: ../../frontend/src-tauri/src/bin/agent-friend-installer-helper.rs
[integrity]: ../../frontend/src-tauri/src/install_contract.rs
[packaging]: topics/packaging.md
[journal]: ../../frontend/src-tauri/src/data_migration/journal.rs
[migration]: topics/migration.md
[diagnostics]: topics/diagnostics.md
