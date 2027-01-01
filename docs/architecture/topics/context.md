# 长会话的上下文预算、压缩与恢复

用户让助手连续处理一批文件。原始工具结果仍在会话里，模型下一次可能只收到部分正文、结果引用和一段摘要。排查时分别看[业务记录与采纳顺序][meaning]、这次请求的模型历史、提供方是否接受了压缩后的请求。**压缩改变模型接着读什么，已经执行的动作和原始记录仍由会话保存。**

## 一次请求要给哪些材料留空间？

[对话执行][conversation]中的首请求、工具续轮和禁用工具的收尾都经过[统一装配][py:ContextBuilder.assemble_stream]。普通新输入先冻结模型历史前缀，业务侧采纳后单独拼入本条，避免把刚写入的内容再发一遍。续轮取已提交的模型历史以及新完成的助手段和工具结果。插话按采纳位置进入，等待工具时先收到的消息可能排在结果后面。

1. [运行时预算][py:ContextBuilder.build_runtime_context]取本次模型的有效窗口。[计算常规阈值][py:make_budget_snapshot]时，先为输出与估算误差分别预留空间。计算输入要包括[系统提示和当前宿主事实][prompts]、历史、引用、附件、会回放的推理状态和本次实际发送的工具定义。
2. [候选估算][py:Usage.estimate_context_input]使用本地预算渲染，避免在搜索裁剪位置时反复上传。一次搜索可复用投影与估算，发送前按最终消息、工具和设置再检查。被裁掉后必须补回的宿主事实也占预算。见[候选复用和刷新][candidate-tests]。
3. [请求完成时][py:Usage.consume_usage]把真实输入用量与这次请求的内容和配置关联。用量缺失、口径不明或缓存分项矛盾时，[本次测量][py:UsageAnchor.from_usage]不能成为下一次的用量锚点。估算偏差另用于校准全量估算。重开时从活动助手或工具请求记录[恢复候选用量][py:Usage.restore_context_usage]，仍须核对适用范围。缓存命中的输入也占窗口，不能再从总输入中扣掉。

[复用用量][py:estimate_input]要求提供方能解释完整请求的输入量。路由、推理回放范围或附件投影等[输入条件][py:input_compatibility_scope]不兼容时回到全量估算。兼容时按组件摘要和出现次数匹配，在已测总量上加新增成本，删掉旧片段也不直接减去猜测值。缩短后的候选可重新全量估算。旧式前缀锚点另需严格匹配请求范围和前缀。

例如一份已计量的原生文档出现两次，原测量只覆盖一次。新文档或不透明推理缺乏可靠用量时保留未知，不能用文件标识或密文长度估算正文。候选能移除这些内容时再算一次。仍未知时可返回 `input_cost_unknown`，不能据此断言实际已超窗。见[重复组件、未知成本和上界][budget-tests]。

## 为什么模型只看到部分工具结果？

[默认摘要策略][py:SummarizingContextManager.stream_build_messages]先折叠已验证的旧摘要，重放已采纳的清理记录，再评估整包预算。正常续轮不会仅因工具结果累计超过 64,000 tokens 就替换旧正文。达到整体压缩条件时直接进入压缩，保留原有摘要来源。

| 现象 | 触发条件和可核对的事实 |
| --- | --- |
| 只见结果首尾或旧图被移除 | [结果投影][py:project_tool_results]对过长的无图结果截去中段。[历史图片预算][py:image_cut]按内联体积和提供方明确的请求上限控制，成组移出旧图，保留最新完整组和旧结果的文字、引用。 |
| 旧正文换成带 `result_ref` 的占位 | 确定摘要范围后，[保留区清理][py:compact_tool_results]只对该区评估高低水位和整批收益。按切分前的完整历史保护当前轮、[最近三个历史批次][py:_recent_historical_tool_indices]、固定保留和不可恢复的结果。只有恢复工具可用且收益足够时才提出新的清理记录。固定保留项仍受单条长度限制。 |
| 成功命令的诊断字段变少 | 恢复工具已注册时，[命令投影][py:project_successful_command]只精简符合条件的缓冲模式成功退出结果，保留输出、状态和恢复引用。执行失败或有丢失字节时跳过这项精简。 |

工具截图按包含 Base64 填充和前缀的体积计量。通常超过 25 MiB 后集中降至 15 MiB 以内，最新完整组可单独超过软目标。提供方明确的请求上限另行生效，用户附件占用容量但不会作为工具图被移出。支持工具图的路由对新增的内联图片做[尺寸估算][py:estimate_inline_image_tokens]，尺寸不可用时保留原估值。完整请求超预算时，先[尝试释放旧图][py:relieve_image_pressure]再进入摘要或整轮裁剪。见[历史图片回归][history-image-tests]。

需要细节时，[恢复工具][py:ToolResultRecoveryTool.invoke]按当前会话的活动结果核对引用，可查询、分页或按图像能力取回图片。目标已失活时返回错误。查证旧结果不触发原工具执行。见[清理保护与占位复用][projection-tests]。

## 一轮任务本身就装不下，如何保留原目标？

常规输入超出阈值、成本仍未知，或用户选择压缩后继续时，[任务压缩][py:compact_task_history]优先在用户输入之间切分。单个长任务需要从内部切开时，要求提供方支持整体替换已完成的响应组。普通续轮还要有已采纳的目标来源，自主内心活动允许没有真人目标。[安全切分][py:safe_compaction_boundaries]保留同一响应的多个助手段和所有并行工具请求与结果，遇到未闭合事务就暂停。

当原目标落在压缩范围内，[任务锚点][py:task_anchor_message]保留来源、原话、引用和附件标识。锚点不产生新收件或新权限。摘要、锚点、最新技能目录、保留的尾部及当前请求要一起通过预算检查。新输入已经单独拼入时避免再造一份目标。

[摘要请求][py:_summarize_prefix]从当前有效窗口一次提交选定前缀的完整转录。保留已有摘要，跳过仅供模型使用的临时项，目标来源单列。摘要要保留多长与生成时能用多少输出额度[分别计算][summary-budget]。只接纳[完整终态正文][py:generate_summary]。短暂网络或服务故障可重试一次，输出耗尽且还有增量空间时可扩大一次输出额度。首次请求和所有重试合计最多四次，主请求收紧预算时继续使用剩余额度。

只有提供方[明确拒绝本次摘要输入][py:summary_input_rejected]时，才尝试在摘要重试中缩减可恢复的工具正文，保留调用与结果引用。这次替换只影响发给摘要模型的转录，不会在主历史里发布清理记录。没有合适结果或重试仍遭拒时，按[最早一轮能否省略][py:oldest_safe_turn]判断，每次最多移除一个有独立完成证据、无关联操作和引用的普通问答。转录必须缩短，所有重试共用原有次数限制。遇到需要保护的轮次就停。主请求超限、估算过大、错误类别未知和[缺少拒绝证据][py:test_capacity_error_stops_after_one_call_without_fallback]都不能触发摘要输入缩减。

普通对话带有任务压缩控制，压缩失败会保留历史并返回原因。[默认工厂][py:default_context_manager]还为其他摘要路径配置先进先出的裁剪策略。[兜底检查][py:SummarizingContextManager._fallback_result]会拒绝丢掉整轮或省略工具结果的候选。

## 看到压缩进度后，怎么判断能否重用？

- **尚未提交。** 进度开始、摘要生成成功和业务输入落盘都不能证明主请求已被接受。[主请求发送][py:ModelStream.stream]在最终预算超限或提供方报超窗时，若尚未接受且重试额度允许，丢弃候选，按更低的阈值最多重建一次。请求被接受后，不再因超窗重建。桌面对话在收到文本增量后断线，仍可能按[传输重试策略][providers]撤回未提交的草稿并重试。见[首个候选被拒后两次请求只提交一次压缩][py:test_provider_context_rejection_discards_candidate_and_commits_one_retry]。
- **提交成功。** 收到文本增量、图片开始或内容、完成事件等接受信号，或流正常结束时，[检查点提交][py:RequestCommit.accept]再次校验历史和配置来源。摘要与工具清理记录随[模型历史、宿主上下文和缓存状态][py:RequestCommit._publish]一起提交，持久化成功后再发布驻留状态与完成进度。[取消或拒绝时的回归][py:test_candidate_checkpoints_follow_provider_acceptance]同时覆盖普通发送和编辑重发。
- **重开或编辑。** 从[已验证的模型历史][py:restore_rollout]核对[最新摘要][py:resolve_prior_summary]。历史已含该摘要时验证身份、内容、保留尾部及适用的任务锚点，避免再折叠一次。尚未折叠时按记录版本核对连续边界和前缀，旧版只按可验证字段恢复。失效时放弃复用。工具清理记录只沿用仍有效的结果标识。
- **记忆召回。** [业务覆盖范围][py:bind_business_boundary]只推进到能证明已覆盖的业务事件。日志里先收件、后写工具结果，模型却先见结果、后采纳插话时，边界可能停在收件前。含省略的 v5 检查点分别保存被替换的前缀、实际归纳来源和省略轮次。后续压缩继承缺口，不能把缺口后的摘要覆盖当成连续业务覆盖。[自然对话召回][memory]与轮后取材共用这个边界。见[两种边界与交错收件][checkpoint-tests]和[保留原文并重开十次][py:test_only_accepted_shortened_summary_survives_restart_with_raw_history]。

恢复时先看 [Bridge 错误映射][py:map_exception]给出的原因和动作。未闭合工具要等待，来源变化要刷新，必留材料过大要调整输入或容量。[继续资格][py:continuation_target]只接受当前任务最近一次已中断或可恢复的失败，仍有未决工具时拒绝。[继续执行][py:Conversation.continue_after_tool_error]复用原始输入、附件、引用和技能选择，显式 `compact_then_resume` 要求产生新压缩。见[单目标八次动作各执行一次、取消与冷恢复][recovery-tests]及[恢复动作映射][failure-tests]。

[meaning]: session-semantics.md
[conversation]: conversation.md
[py:ContextBuilder.assemble_stream]: ../../../agent/src/agent/conversation_engine/context.py
[py:ContextBuilder.build_runtime_context]: ../../../agent/src/agent/conversation_engine/context.py
[py:make_budget_snapshot]: ../../../agent/src/agent/context/budget.py
[prompts]: prompts.md
[py:Usage.estimate_context_input]: ../../../agent/src/agent/conversation_engine/usage.py
[candidate-tests]: ../../../agent/tests/test_context_candidate_budget.py
[py:Usage.consume_usage]: ../../../agent/src/agent/conversation_engine/usage.py
[py:Usage.restore_context_usage]: ../../../agent/src/agent/conversation_engine/usage.py
[py:UsageAnchor.from_usage]: ../../../agent/src/agent/context/usage_anchor.py
[py:estimate_input]: ../../../agent/src/agent/context/usage_anchor.py
[py:input_compatibility_scope]: ../../../agent/src/agent/context/input_identity.py
[budget-tests]: ../../../agent/tests/test_context_budget_evidence.py
[py:SummarizingContextManager.stream_build_messages]: ../../../agent/src/agent/context/summarizing.py
[memory]: memory.md
[py:_recent_historical_tool_indices]: ../../../agent/src/agent/context/tool_projection.py
[py:project_tool_results]: ../../../agent/src/agent/context/tool_projection.py
[py:compact_tool_results]: ../../../agent/src/agent/context/tool_projection.py
[py:project_successful_command]: ../../../agent/src/agent/context/command_projection.py
[py:ToolResultRecoveryTool.invoke]: ../../../agent/src/agent/tools/builtin/tool_result_recovery/tool.py
[projection-tests]: ../../../agent/tests/test_tool_result_context_edit.py
[py:compact_task_history]: ../../../agent/src/agent/context/task_compaction.py
[py:safe_compaction_boundaries]: ../../../agent/src/agent/context/turns.py
[py:task_anchor_message]: ../../../agent/src/agent/context/task_anchor.py
[py:_summarize_prefix]: ../../../agent/src/agent/context/task_compaction.py
[py:summary_input_rejected]: ../../../agent/src/agent/context/summary_retry.py
[py:oldest_safe_turn]: ../../../agent/src/agent/context/summary_retry.py
[py:test_only_accepted_shortened_summary_survives_restart_with_raw_history]: ../../../agent/tests/test_context_summary_retry.py
[summary-budget]: ../../../agent/src/agent/context/summary_budget.py
[py:generate_summary]: ../../../agent/src/agent/context/summary_generation.py
[py:test_capacity_error_stops_after_one_call_without_fallback]: ../../../agent/tests/test_context_summary_budget.py
[py:default_context_manager]: ../../../agent/src/agent/context/__init__.py
[py:SummarizingContextManager._fallback_result]: ../../../agent/src/agent/context/summarizing.py
[py:ModelStream.stream]: ../../../agent/src/agent/conversation_engine/sampling.py
[providers]: providers.md
[py:test_provider_context_rejection_discards_candidate_and_commits_one_retry]: ../../../agent/tests/test_context_summarizing.py
[py:RequestCommit.accept]: ../../../agent/src/agent/conversation_engine/pending.py
[py:RequestCommit._publish]: ../../../agent/src/agent/conversation_engine/pending.py
[py:test_candidate_checkpoints_follow_provider_acceptance]: ../../../agent/tests/test_turn_context_lifecycle.py
[py:restore_rollout]: ../../../agent/src/agent/sessions/rollout.py
[py:resolve_prior_summary]: ../../../agent/src/agent/context/checkpoints.py
[py:bind_business_boundary]: ../../../agent/src/agent/context/checkpoints.py
[checkpoint-tests]: ../../../agent/tests/test_context_checkpoints.py
[py:map_exception]: ../../../agent_bridge/src/agent_bridge/errors.py
[py:continuation_target]: ../../../agent/src/agent/sessions/continuation.py
[py:Conversation.continue_after_tool_error]: ../../../agent/src/agent/conversation.py
[recovery-tests]: ../../../agent/tests/test_context_recovery_entrypoints.py
[failure-tests]: ../../../agent_bridge/tests/test_model_failure_mapping.py
[py:image_cut]: ../../../agent/src/agent/context/image_history.py
[py:estimate_inline_image_tokens]: ../../../agent/src/agent/context/budget.py
[py:relieve_image_pressure]: ../../../agent/src/agent/context/tool_projection.py
[history-image-tests]: ../../../agent/tests/test_tool_image_history.py
