# 一轮对话里的模型请求与工具往返

用户让助手查资料，工具已经返回结果，整理答案时连接断了。**先查工具结果是否已写入会话。** 已保存的结果可以供后续请求使用。判断工作停在哪一步，还要区分三个结束点。模型用 `LLMTurnDone` 结束一次响应，`Conversation` 用 `TurnDone` 给出对话循环的结果，运行时用 `run_terminal` 记录整次执行的终态。

## 哪些状态跨请求保留？

[SessionManager.start_conversation][py:SessionManager.start_conversation] 从同一个会话执行状态取得业务会话、模型历史、动态上下文、缓存代次和写入器。业务会话保留输入、答复和操作事实。模型历史还包含只给模型看的材料。[历史校准][py:SessionModelHistory.reconcile]按采纳顺序核对活动事件，复用未变的前缀，遇到历史改写时重新确定有效内容。恢复依据见[会话写入与恢复][persistence]。

[普通发送入口][py:Conversation.stream]为每次新工作创建独立的[执行对象][py:Execution._execute]。本次绑定的模型、提示构建器、审批、回复去向和命令资源随执行结束而释放。多次模型请求可以共用本次绑定，各自准备候选历史、收集回复项和工具参数。下一次执行只继承会话已经提交的事实与可复用的测量结果。见[连续执行、编辑与收尾插话][execution-tests]。

编辑重发先复核目标，提交替换后的输入，再走同一循环。系统触发写入 `system_trigger`。[系统入口][py:Conversation.dispatch_system_turn]仅对显式启用普通工具、面向用户且展示方式为 `conversation` 或 `none` 的触发复用工具循环。默认禁用工具，静默的 `memory_only` 路径把文本写成 `memory_observation`，对外不发流式事件。

## 重复请求能否返回旧答复？

独立执行入口获得会话使用权后，在普通业务执行开始前[核对原消息][py:replay_if_known]。只有原输入仍有效、内容及来源匹配且答复归属明确时，才按原输出项顺序回放。新式收件可以开始下一次执行，也可以是本轮插话。独立分享、其他执行的答复及其失败不能改变原答复。旧 ID 冲突或完成依据不足时停止，不能把它当新消息执行。

回放保留请求自身的状态和事件，跳过业务执行、工具派发、轮后观察及结果通知。若第一轮已完成，第二轮中断，此时回放第一轮，[第二轮仍可按原执行继续][replay-tests]。普通桌面与 QQ 收件按原请求核对回执，编辑和显式继续另行复核目标。

## 收到插话时，下一次请求从哪里开始？

[普通真人输入][py:SessionRequestService._start_execution]可以在绑定对话前完成收件。进入[主循环][py:TurnLoop.drive]前，执行者单独采纳首条输入。循环在准备采样前按收件顺序采纳待处理输入。下图展示带输入缓冲区的正常执行路径。

```mermaid
flowchart TD
    A["采纳首条输入并保存业务历史"] --> B["接收并采纳待处理插话"]
    B --> C["组装本次请求并读取模型流"]
    C -->|采样被插话打断| B
    C -->|响应完成| D{"有工具调用项吗？"}
    D -->|有| E["逐项校验并派发允许的调用"]
    E --> F["按原顺序记录结果或拒绝原因"]
    F -->|继续| B
    F -->|超出调用或时间预算| G["关闭工具并基于已有结果收尾"]
    B -->|续轮受限| G
    D -->|无| H{"能停止接收输入吗？"}
    H -->|还有输入| B
    H -->|可以| I["返回 TurnDone"]
    G -->|又有插话| G
    G -->|收尾并停止接收| I
```

[采纳检查点][py:ConversationInputs._record_application]把批内每条消息的 ID 写入 `input_applied`。最后一条决定新回复段的回复对象和投递去向。实时事件与持久记录用 `assistant_segment_id`、`reply_to_user_message_id` 关联。一次采纳可以包含多条输入，一个段也可以跨多次模型请求。详见[输入与轮次归属][semantics]。

插话打断采样时，已流出的可见文字留在原段，标为 `partial` 和 `sampling_preempted`。旧请求提出的工具在[交给工作线程前][py:RunInputBuffer.dispatch_if_current]再核对输入版本，过期就记录未执行。已经派发并等待审批的操作仍按原提案处理，收件可以继续，结果先于新采纳的输入进入模型历史。

**本地命令已经启动且仍在等待时**，执行者可以[先采纳插话并答复][py:CommandProgress.on_wait]。没有新输入时，命令输出和时间流逝都不触发模型请求。过程答复在提交后才交给新回复段，桌面可在[命令退出前收到推送并补读][py:test_progress_is_visible_on_push_and_reconnect_before_command_exit]。新的插话或命令先结束时，丢弃过期草稿，保留已采纳的输入。

原工作线程继续等候真实结果。业务事件按发生顺序保存，模型历史把[结果配回原提案][py:test_result_stays_with_original_proposal_after_progress]，再接上插话和已提交的答复。同批尚未派发的操作仍按原输入版本复核。主循环拿到结果后按最新要求继续，过程答复不结束本轮。

## 模型何时看到输入，用户何时看到答复？

普通新输入先提交本地业务历史。[首次组装][py:ContextBuilder.build_openai_messages_first_turn_stream]使用输入前的历史和本次原话、引用、附件，按需加入 Skill 和记忆召回。工具返回或采纳插话后，循环从更新后的模型历史接着构建请求。第一轮采样前已经采纳插话时也走这条路径。具体材料见[提示词装配][prompts]和[上下文管理][context]。

[请求流][py:ModelStream.stream]将消息、工具、设置和调用控制交给[模型适配层][providers]。本地以文本增量、图片开始或结果、模型完成事件作为请求已接受的信号，正常读完流也会检查待提交状态。[提交请求状态][py:RequestCommit._publish]先写入模型历史及相应上下文检查点，再发布进程内状态。请求被拒或取消时，未提交的候选摘要不能覆盖已接受的业务输入。

[响应跟踪][py:AssistantOutput.track_assistant_stream]为文本和图片分配本地消息 ID。正常响应结束时按输出项顺序保存文本，图片结果在生成时单独保存。只有工具调用时，用量可以记在首条工具请求上，无需创建空答复。等待、推理、重试等[实时状态][events]只表示当下进度。交错输出、迟到的阶段修正和重开后的正文见[助手回复与展示][display]。

## 哪些工具已经执行？

[调用处理][py:ToolBatch.execute]在模型流正常结束后才派发工具。能配对的调用先写 `tool_call_request`。参数校验失败的项得到未执行的错误结果。缺少身份或批内重复 ID 的项记录为模型输出拒绝。允许执行的项交给[批量执行器][py:ToolBatchExecutor.execute]，相邻且声明可并行的只读工具可以并发，结果仍按调用顺序写入。

核对请求和结果时优先用 `run_id` 与 `event_tool_call_id`，旧记录缺少后者时才回退到 `tool_call_id`。写入启动检查点只说明操作可能已开始。[结果写入][py:ToolResults.append_tool_call_result_event]先保存 `tool_call_result`，再更新模型历史。检查其中的执行标记、错误及具体结果。业务错误可以随结果返回模型继续判断。审批和实际操作的证据见[工具与审批][tools]。

没有工具调用且输入已全部处理时，循环通常返回 `end_turn`，提供方将内容项标为拒答时返回 `refusal`。重复失败或缺少新证据只产生进展提示。[运行策略][policy]默认不限续轮数、调用总数和总时长。显式限制触发时，循环禁用工具，基于已有结果收尾。收尾被插话打断或仍有输入时，采纳后继续无工具收尾。正常收尾返回 `budget_exhausted`。

## 断线、停止或重开后能继续什么？

| 发生了什么 | 继续时核对什么 |
| --- | --- |
| 同一次模型调用重试 | [传输重试与响应恢复][providers]共用预算。请求被接受之前，上下文超限可收紧预算，空响应可补充指引，各限一次。[重新装配][py:ContextBuilder.render_source]保留原目标、触发说明、引用、技能和召回材料，每次尝试都核对历史来源、模型和权限。支持输出后重试的入口，循环清空当次工具参数，并[撤回尚未提交的文本项][display]。发出撤回事件前即清除对应正文，[此时断开或停止][reset-tests]也不能再把它保存为部分答复。 |
| 图片相关回退 | 提供方[明确拒绝图片输入][py:record_image_rejection]时，可在本次绑定上关闭可选的工具图片传输。用原始来源重新准备候选和核对预算，保留原附件。若整批工具都已产出图片，[紧随其后的普通空响应][py:test_image_only_continuation_and_replay]可直接结束。 |
| 异常或明确停止 | [中断处理][py:Execution.on_interrupt]保留已提交操作，未完成的可见文本按部分答复保存。明确取消时，已接受输入即使没有生成文字也可记录空的停止标记。异常向外传播，由[运行时][py:AgentRuntime._execute_request_guarded]处理失败回调、轮后观察和终态交接，详见[执行生命周期][lifecycle]。 |
| 模型历史缺工具结果 | [执行前校准][py:ToolResults.repair_incomplete_model_tool_transactions]查找对应的业务请求，已有结果就补回原调用之后。缺结果时按启动证据区分未执行和可能已执行，保留未知状态，避免自动重放操作。 |
| 用户显式继续 | 通过[运行时的继续资格检查][lifecycle]后，[继续入口][py:Conversation.continue_after_tool_error]沿用已提交历史，采纳来源执行留下的未采纳收件。按同一份活动历史复核原目标并恢复工具依据，[编辑已移除的输入和结果][continue-tests]不能重新授权。模型仍能提出新操作，已保存的结果只用于恢复上下文。 |

## 如何复查一次执行？

在 [`run_latency` 日志][py:log_run_latency]中按会话和执行 ID 找到[模型调用][py:ModelTrace.observe]，用 `call_index` 区分各次调用，结合 `call_kind`、重试记录和工具批次定位等待。首个模型事件可能是工具参数，首段可见文字另看 `run_first_text_delta`。操作完成情况回查会话记录。

可用[插话打断采样或阻止派发][py:test_followup_changes_active_sampling_or_prevents_dispatch]和[审批等待中的收件][py:test_approval_wait_receives_without_retiring_the_original_proposal]对照派发前后。用[请求接受与候选摘要][py:test_candidate_checkpoints_follow_provider_acceptance]、[断线撤回草稿][py:test_desktop_disconnect_retracts_uncommitted_text_and_does_not_repeat_tools]、[预算收尾][py:test_explicit_continuation_budget_triggers_finalization]和[重开后复用工具结果][py:test_tool_transaction_restores_in_order_without_reinvoking_tool]核对各个提交点。

[py:SessionManager.start_conversation]: ../../../agent/src/agent/sessions/manager.py
[py:SessionModelHistory.reconcile]: ../../../agent/src/agent/sessions/model_history.py
[persistence]: session-persistence.md
[py:Conversation.stream]: ../../../agent/src/agent/conversation.py
[execution-tests]: ../../../agent/tests/test_conversation_execution_contract.py
[reset-tests]: ../../../agent/tests/test_conversation_retry_reset.py
[continue-tests]: ../../../agent/tests/test_continuation_tool_evidence.py
[py:replay_if_known]: ../../../agent/src/agent/sessions/replay.py
[replay-tests]: ../../../agent_bridge/tests/test_conversation_replay.py
[py:Execution._execute]: ../../../agent/src/agent/conversation_engine/execution.py
[py:Conversation.dispatch_system_turn]: ../../../agent/src/agent/conversation.py
[py:SessionRequestService._start_execution]: ../../../agent_bridge/src/agent_bridge/session_requests/service.py
[py:TurnLoop.drive]: ../../../agent/src/agent/conversation_engine/loop.py
[py:CommandProgress.on_wait]: ../../../agent/src/agent/conversation_engine/command_progress.py
[py:test_progress_is_visible_on_push_and_reconnect_before_command_exit]: ../../../agent_bridge/tests/test_desktop_command_progress.py
[py:test_result_stays_with_original_proposal_after_progress]: ../../../agent/tests/test_command_wait_history.py
[py:ConversationInputs._record_application]: ../../../agent/src/agent/steering/conversation.py
[semantics]: session-semantics.md
[py:RunInputBuffer.dispatch_if_current]: ../../../agent/src/agent/runtime/steering.py
[py:ContextBuilder.build_openai_messages_first_turn_stream]: ../../../agent/src/agent/conversation_engine/context.py
[prompts]: prompts.md
[context]: context.md
[py:ModelStream.stream]: ../../../agent/src/agent/conversation_engine/sampling.py
[providers]: providers.md
[py:RequestCommit._publish]: ../../../agent/src/agent/conversation_engine/pending.py
[py:AssistantOutput.track_assistant_stream]: ../../../agent/src/agent/conversation_engine/output.py
[events]: ../../../agent/src/agent/conversation_events.py
[py:ToolBatch.execute]: ../../../agent/src/agent/conversation_engine/tools.py
[py:ToolBatchExecutor.execute]: ../../../agent/src/agent/tool_runtime/executor.py
[py:ToolResults.append_tool_call_result_event]: ../../../agent/src/agent/conversation_engine/results.py
[tools]: tools-approvals.md
[policy]: ../../../agent/src/agent/tool_runtime/policy.py
[py:record_image_rejection]: ../../../llm_providers/src/llm_providers/multimodal/tool_images.py
[py:test_image_only_continuation_and_replay]: ../../../agent/tests/test_imagegen_tool.py
[py:Execution.on_interrupt]: ../../../agent/src/agent/conversation_engine/execution.py
[py:AgentRuntime._execute_request_guarded]: ../../../agent/src/agent/runtime/__init__.py
[lifecycle]: execution-lifecycle.md
[py:ToolResults.repair_incomplete_model_tool_transactions]: ../../../agent/src/agent/conversation_engine/results.py
[display]: reply-display.md
[py:Conversation.continue_after_tool_error]: ../../../agent/src/agent/conversation.py
[py:log_run_latency]: ../../../agent/src/agent/latency.py
[py:ModelTrace.observe]: ../../../agent/src/agent/conversation_engine/trace.py
[py:test_followup_changes_active_sampling_or_prevents_dispatch]: ../../../agent/tests/test_conversation_steering.py
[py:test_approval_wait_receives_without_retiring_the_original_proposal]: ../../../agent/tests/test_conversation_steering.py
[py:test_candidate_checkpoints_follow_provider_acceptance]: ../../../agent/tests/test_turn_context_lifecycle.py
[py:test_desktop_disconnect_retracts_uncommitted_text_and_does_not_repeat_tools]: ../../../agent/tests/test_tool_calling_integration.py
[py:test_explicit_continuation_budget_triggers_finalization]: ../../../agent/tests/test_tool_calling_integration.py
[py:test_tool_transaction_restores_in_order_without_reinvoking_tool]: ../../../agent/tests/test_session_rollout.py
[py:ContextBuilder.render_source]: ../../../agent/src/agent/conversation_engine/context.py
