# 工具调用与审批

用户在 QQ 点了允许，桌面的审批卡也消失了。要判断文件是否已经改好，先找同一项操作的记录。**审批答复只决定能否继续。** 文件访问请求成功只会授予权限，文件改动还要看后续写入调用逐项返回的结果。

## 从一次模型请求追到实际派发

| 核对的问题 | 事实来源与边界 |
| --- | --- |
| 这次能看到哪些工具 | [工厂][py:make_default_registry]按已接入的服务组装工具。[注册表][py:ToolRegistry]拒绝重名，检查参数定义。[对话层][py:ContextBuilder.current_tool_specs]再按入口和模型能力筛选，例如禁用工具的语音请求、缺少图片能力的请求。[能力目录][py:ToolRegistry.render_capability_catalog]按本次公开集合分组，调用仍用扁平工具名。 |
| 新工具怎样接入 | 每个工具用 `tool_access` [声明权限][py:access_policy]。同一策略覆盖整个工具时只声明一次。只有操作之间的权限要求有差异时，才按 `action` 或 `operation` 分组并覆盖全部枚举值。漏声明、未知策略或分组不全时拒绝注册。普通查询无需审批。 |
| 哪项请求能进入审批 | [对话层逐项校验][py:ToolProposals.finalize_tool_calls]身份、参数对象和公开字段。缺少身份或同批重复 ID 的项记为模型输出拒绝。身份齐全但参数非法的项保留请求与拒绝结果，跳过执行和审批。其他合法项可继续。 |
| 谁提供执行身份 | [宿主注入][py:ToolProposals.tool_args_with_invocation_context]会话、运行、入口及工具所需的授权账本等上下文，忽略模型自填的保留字段。[注册表调用][py:ToolRegistry.invoke]再按 Draft 7 校验公开参数，按声明绑定审批类型。路径、归属和权限由对应能力核实。 |
| 是否已派发 | [对话层][py:ToolBatch.execute]先记录可配对的请求，再按预算选出可执行项。[派发前复核][py:ConversationInputs.dispatch]可因新插话撤下尚未派发的调用。已派发的工作可能继续生效。[批执行器][py:ToolBatchExecutor.execute]只合并相邻、明确声明可并行的读取，按请求顺序收集结果。 |

交给工作线程前，宿主按本次运行最新采纳的输入[固定这批调用的来源][py:InvocationOrigin.capture]。产品更新、记忆维护和陪伴控制需要本人请求时，不向前借用更早的真人发言。定时任务能在桌面展示、提醒能发到 QQ，都不能证明由本人发起。后续采纳的插话只影响新调用。见[待采纳与跨端插话回归][origin-tests]。

同一会话内，`tool_call_request` 和 `tool_call_result` 用 `run_id` 与宿主生成的 `event_tool_call_id` 配对。模型协议使用 `tool_call_id`，旧记录可能只有这项，跨运行可重名。命令审批明细里的 `tool_call_id` 接收宿主生成的调用标识。审批的 `request_id` 标识一次决定，[命令进程][commands]另有 `process_id`。同一轮里的多项操作分别核对。

回归覆盖[混合合法与非法调用][py:test_mixed_tool_batch_executes_valid_item_and_closes_rejected_item]、[模型重复使用 ID][py:test_reused_provider_tool_call_id_gets_unique_event_ids]、[插话改变派发][py:test_followup_changes_active_sampling_or_prevents_dispatch]及[并行读取和超时][batch-tests]。

## 谁在等谁批准

文件、命令、桌面应用、电脑操作、社交评论和记忆维护各自准备操作明细，经[公共审批入口][py:request_approval]核对类型与可信途径，交给[审批中心][py:ApprovalBroker.request]。桌面聊天与已绑定本人的 QQ 私聊适用相同策略。执行前[复核原决定][py:ApprovalBroker.decision_current]，动作、策略归属或版本改变，运行结束或原绑定失效，都不能沿用旧批准。见[目标与授权变更回归][approval-tests]。

[有效模式][py:ApprovalBroker.mode_state]在普通会话优先取受信的本次运行设置，再读会话设置。自主陪伴单独读取全局策略。请求默认只批准这一次。只有显示可复用范围的电脑操作请求才提供本次任务选项。

| 模式 | 如何决定 |
| --- | --- |
| 逐项询问 `per_request` | 等待人工决定。拒绝、入口取消和等待过期分别保留原因，均未获得本次授权。 |
| 会话自动批准 `session_auto` | 普通请求按本项全量批准，命中灾难性风险策略时拒绝。切入此模式也会处理同会话已有的普通人工待决项，保留独立运行设置的边界。 |
| 自动审查 `auto_review` | 基于[按实际采纳时点整理的记录][py:visible_review_transcript]审查具体动作。普通会话有人工入口且策略仍有效时，非最高风险的拒绝、审查失败或超时可以[转回同一请求][py:ApprovalBroker._manual_fallback]，保留审查原因。自主陪伴不转人工。 |
| 自主陪伴完全访问 `full_access` | [自动决策][py:AutomaticApprovals.decide]仍核对策略版本并拦截灾难性风险。普通会话的模式设置接口不提供这一档。 |

[桌面审批区][dock]按当前会话、活动运行和待决状态选卡片。`reviewing` 表示正在审查，人工操作针对 `pending`。桌面和 QQ 都按会话、运行、请求、类型及展示时的请求版本提交决定。[QQ 交互][py:IMApprovalService.handle]还核对原绑定并消费一次性操作。审查转人工时仍用原请求的去向，插话不会转移旧卡。两端操作[同一个待决请求][py:ApprovalBroker.decide]，先完成的一方生效。旧卡不能批准新版本。

[同时批准并切换模式][py:ApprovalBroker.decide_and_enable_session_auto]还要核对发起审批时的会话创建身份与模式版本。[写入模式][py:SessionMetadataStore.compare_and_set_approval_mode]时再次校验，防止同 ID 重建后旧卡给新会话开通自动批准。已撤销的授权不能从旧展示快照、目录或管理库切换时保留的 `.v1.bak` 恢复。切换中断时可以补完撤销，不能自动激活尚未完成的授权。对照[跨实例撤销和旧数据迁移][approval-migration]、[旧卡与管理库损坏][approval-routes]。

重连时从[运行快照][runs]核对当前实例的审批和进程。[停止执行][lifecycle]会分别取消待决审批、请求终止受管命令，已经产生的外部变化仍需逐项核实。对符合条件的自动审查结果，[重新审查授权][py:AutomaticApprovals.reauthorize]只允许同一动作再审一次，原操作不会随之执行。电脑操作的观察不能跨运行复用，新运行先观察再申请，不提供按旧动作重新审查的入口。

### 一次电脑操作可以包含多个输入

[电脑工具][computer-tools]用本次运行内的窗口引用找到目标。查看控件或截图后，动作工具可以提交一个或多个已确定的输入。宿主校验整批，再把目标、前后台方式和动作明细交给审批中心。选择本次任务允许时，[授权范围][computer-approval]限于同一会话和运行、同一应用实例及已允许的操作类别和能力。前台占用和截图不能靠后台纯文本授权获得。列出窗口和自动审查转人工不提供任务内复用。

获准后[执行器][computer-runtime]重新定位目标，逐项核对授权和停止状态。后台操作不升级为前台。前台批次至多申请激活一次，失焦后停止。[Windows 适配层][computer-windows]将坐标绑定到本次截图，由 Cua 检查点击和拖拽起点，允许短暂遮挡自行消失。滚轮落点及拖拽终点仍由宿主检查。组合键沿用原动作审批，仅在交给驱动时转换为带修饰键的按键。

派发会消耗旧观察，批次末尾回读。中断时保留已收到回执的前缀。驱动明确拒绝且确认未投递时，当前项计入未执行范围。断联、部分输入或回执矛盾时，当前项标为效果未知，后续输入停止。恢复时先核实界面，不重放整批。可用[批次回归][computer-tests]、[隔离桌面实测][computer-smoke]和[前台接收窗口计数][computer-foreground]核对。

[文件审批][file-route]可以只批准部分权限。[文件访问工具][py:RequestFilesystemAccessTool.invoke]将获准范围写入本次工具上下文，后续写入仍须匹配目标和权限。批量操作要逐项核对[授权动作与文件结果][workspace]，部分文件可能已成功。

回归覆盖[桌面与 QQ 竞争][py:test_desktop_wins_and_old_qq_decision_cannot_change_result]、[审查转人工与终止条件][fallback-tests]、[部分授权和取消][file-tests]。[审批模式查询][mode-route]只核对存在性和元数据，[历史损坏时仍能查询][py:test_corrupt_history_remains_readable_only_as_approval_metadata]，不能据此断定可修改授权设置。

## 中断后还能确认什么

1. **先读正式结果。** [结果写入][py:ToolResults.append_tool_call_result_event]保存正文、错误和工具提供的状态。参数拒绝、预算耗尽、派发前被新输入取代会明确标记未执行。通用写入在工具未声明时把 `executed` 默认为 `true`。判断外部动作还要核对正文、错误码、进程状态和业务回执。超时只说明未及时取得结果，后台动作可能已经发生。
2. **有请求但缺结果时核对执行者。** [执行检查点][py:ToolResults.append_tool_execution_checkpoint_event]记录谁负责操作以及证据引用，可能早于实际启动。[当次中断处理][py:ToolResults.finalize_interrupted_tool_calls]对可能开始的调用保留不确定性。[启动和按需恢复][py:ToolTransactionReconciler.reconcile_session]逐项查缺，同实例归属不明、仍在运行或缺少必要查询能力时保持未决。确认原执行者丢失时可追加中断结果。运行还有未配对调用时，恢复器暂不补运行终态。
3. **分开处理历史展示和重试。** [模型历史修复][py:ToolResults.repair_incomplete_model_tool_transactions]优先复用原结果，必要时补中断记录。[会话投影][py:Session._normalize_tool_transactions]将迟到的结果移到原调用组旁，忽略游离、重复结果及未配对请求，原日志顺序不变。投影里看不到某项，仍须查询[未决事务][py:Session.has_unresolved_tool_transactions]。
4. **只读核对原操作。** [调用查询][py:InspectToolCallsTool.invoke]按 `call_ref` 读原参数，[结果恢复][py:ToolResultRecoveryTool.invoke]按 `result_ref` 或 `evidence_ref` 读当前会话有效历史中的结果或证据。分页未完、匹配有歧义或历史损坏均限制结论。[历史正文被压缩][context]时可按原结果引用查证。历史引用无法恢复旧权限、Skill 激活或进程控制权。

[事务恢复回归][recovery-tests]分别覆盖同实例未决、旧实例丢失、损坏证据和并发补写。[模型投影回归][projection-tests]与[历史查询回归][history-tests]分别检查协议配对与只读查询的歧义处理。

[py:make_default_registry]: ../../../agent/src/agent/tools/factory.py
[py:ToolRegistry]: ../../../agent/src/agent/tools/registry.py
[py:access_policy]: ../../../agent/src/agent/tools/access.py
[py:InvocationOrigin.capture]: ../../../agent/src/agent/approvals/origin.py
[origin-tests]: ../../../agent/tests/test_tool_invocation_origin.py
[py:ContextBuilder.current_tool_specs]: ../../../agent/src/agent/conversation_engine/context.py
[py:ToolRegistry.render_capability_catalog]: ../../../agent/src/agent/tools/registry.py
[py:ToolProposals.finalize_tool_calls]: ../../../agent/src/agent/conversation_engine/calls.py
[py:ToolProposals.tool_args_with_invocation_context]: ../../../agent/src/agent/conversation_engine/calls.py
[py:ToolRegistry.invoke]: ../../../agent/src/agent/tools/registry.py
[py:ToolBatch.execute]: ../../../agent/src/agent/conversation_engine/tools.py
[py:ConversationInputs.dispatch]: ../../../agent/src/agent/steering/conversation.py
[py:ToolBatchExecutor.execute]: ../../../agent/src/agent/tool_runtime/executor.py
[commands]: command-runtime.md
[py:test_mixed_tool_batch_executes_valid_item_and_closes_rejected_item]: ../../../agent/tests/test_tool_calling_integration.py
[py:test_reused_provider_tool_call_id_gets_unique_event_ids]: ../../../agent/tests/test_tool_calling_integration.py
[py:test_followup_changes_active_sampling_or_prevents_dispatch]: ../../../agent/tests/test_conversation_steering.py
[batch-tests]: ../../../agent/tests/test_tool_batch_executor.py
[py:ApprovalBroker.request]: ../../../agent/src/agent/approvals/broker.py
[py:request_approval]: ../../../agent/src/agent/approvals/dispatch.py
[py:ApprovalBroker.decision_current]: ../../../agent/src/agent/approvals/broker.py
[approval-tests]: ../../../agent/tests/test_approval_contract.py
[py:SessionMetadataStore.compare_and_set_approval_mode]: ../../../agent/src/agent/sessions/metadata.py
[approval-migration]: ../../../agent/tests/test_219_approval_migration.py
[approval-routes]: ../../../agent_bridge/tests/test_219_approval_routes.py
[py:ApprovalBroker.mode_state]: ../../../agent/src/agent/approvals/broker.py
[py:visible_review_transcript]: ../../../agent/src/agent/approvals/reviewer.py
[py:ApprovalBroker._manual_fallback]: ../../../agent/src/agent/approvals/broker.py
[py:AutomaticApprovals.decide]: ../../../agent/src/agent/approvals/automatic.py
[dock]: ../../../frontend/src/pages/chat/components/activity/approvalCandidates.ts
[py:IMApprovalService.handle]: ../../../agent_bridge/src/agent_bridge/protocols/im/approvals/service.py
[py:ApprovalBroker.decide]: ../../../agent/src/agent/approvals/broker.py
[py:ApprovalBroker.decide_and_enable_session_auto]: ../../../agent/src/agent/approvals/broker.py
[runs]: ../../../agent_bridge/src/agent_bridge/routes/runs.py
[lifecycle]: execution-lifecycle.md
[computer-tools]: ../../../agent/src/agent/tools/builtin/computer_use/tool.py
[computer-runtime]: ../../../agent/src/agent/computer_use/runtime.py
[computer-approval]: ../../../agent/src/agent/computer_use/approval.py
[computer-tests]: ../../../agent/tests/test_computer_runtime.py
[computer-smoke]: ../../../agent/tests/test_computer_windows_smoke.py
[computer-windows]: ../../../agent/src/agent/computer_use/windows.py
[computer-foreground]: ../../../agent/tests/test_computer_foreground_smoke.py
[py:AutomaticApprovals.reauthorize]: ../../../agent/src/agent/approvals/automatic.py
[file-route]: ../../../agent_bridge/src/agent_bridge/routes/filesystem.py
[py:RequestFilesystemAccessTool.invoke]: ../../../agent/src/agent/filesystem/tools.py
[workspace]: session-workspace.md
[py:test_desktop_wins_and_old_qq_decision_cannot_change_result]: ../../../agent_bridge/tests/test_im_approvals.py
[fallback-tests]: ../../../agent/tests/test_automatic_approval_fallback.py
[file-tests]: ../../../agent/tests/test_filesystem_approvals.py
[mode-route]: ../../../agent_bridge/src/agent_bridge/routes/approvals.py
[py:test_corrupt_history_remains_readable_only_as_approval_metadata]: ../../../agent_bridge/tests/test_command_approval_routes.py
[py:ToolResults.append_tool_call_result_event]: ../../../agent/src/agent/conversation_engine/results.py
[py:ToolResults.append_tool_execution_checkpoint_event]: ../../../agent/src/agent/conversation_engine/results.py
[py:ToolResults.finalize_interrupted_tool_calls]: ../../../agent/src/agent/conversation_engine/results.py
[py:ToolTransactionReconciler.reconcile_session]: ../../../agent/src/agent/sessions/recovery.py
[py:ToolResults.repair_incomplete_model_tool_transactions]: ../../../agent/src/agent/conversation_engine/results.py
[py:Session._normalize_tool_transactions]: ../../../agent/src/agent/sessions/session.py
[py:Session.has_unresolved_tool_transactions]: ../../../agent/src/agent/sessions/session.py
[py:InspectToolCallsTool.invoke]: ../../../agent/src/agent/tools/builtin/tool_call_history/tool.py
[context]: context.md
[py:ToolResultRecoveryTool.invoke]: ../../../agent/src/agent/tools/builtin/tool_result_recovery/tool.py
[recovery-tests]: ../../../agent/tests/test_session_recovery.py
[projection-tests]: ../../../agent/tests/test_session_tool_projection.py
[history-tests]: ../../../agent/tests/test_tool_call_history.py
