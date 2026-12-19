# 助手回复、执行过程与链接

一轮成功结束，只留下两条过程说明。桌面收起第一条，保留第二条供阅读。为什么完成通知取不到这段文字？**桌面决定哪些内容留在眼前，通知另查这次执行有没有可用的答复。** 最后可见的一条仍可能标着 `commentary`。

## 同一段里，哪些字属于同一条消息？

[对话循环][conversation]中的一个[回复段][meaning]可以包含多个文本项、图片和工具活动。要追踪一句话，从该文本项的 ID 入手。

1. [流式处理][py:AssistantOutput.track_assistant_stream]用提供方的输出项 ID 归集片段，为每项分配应用内的 `message_id`。不同项可交错到达，按输出序号排列。进入下一次模型响应时，[阶段状态][py:PhaseRun.begin_response]为新项留出顺序，已用过的序号和图片预留位计入偏移。
2. [AG-UI 编码][py:encode_stream]用标准文本事件传正文，用自定义事件传序号、阶段、内容标注和撤回清单。桌面推送和运行日志直接带对话事件。[前端归并][reducer]按 `mid` 追加同一项的文字。旧推送缺少消息 ID 时只续接末尾文本块，否则按运行和文本序号新建一块。
3. [逐项写入][py:AssistantOutput.append_assistant_event]沿用流中的消息 ID 作为 `assistant_message.uuid`。带输出身份的项保存 `item_index`。[消息列表][list]对流式文字节流渲染，结束后用同一个 `mid` 定位搜索锚点和[文字引用][attachments]。重开时由[历史投影][projection]还原正文、阶段、残段标记和内容标注。

### 为什么正文结束后还会更新阶段或出现来源？

[Responses 适配器][py:ResponsesState._finish]检查完成内容与已发增量是否相容，补发缺少的后缀。输出项结束时可以修正阶段，完整响应还可再次修正。[最终核对][py:PhaseRun.reconcile_phases]要求项身份、序号和正文一致。阶段修正只更新原项，遇到正文矛盾会报错。[阶段修正回归][py:test_lifecycle_updates_do_not_repeat_text_or_memory]检查同一句正文只发一次。

同一文本项内的 `content_parts` 记录片段序号、起止位置、普通文本或拒绝类型及[筛选后的来源标注][py:normalize_annotations]。完成时的 `assistant_message_metadata` 按消息 ID 补上这些字段。[前端解析][parts]丢弃格式错误的片段，[来源区][sources]把拒绝提示和来源列表放在正文下方。只有文件名和提供方文件 ID 时，显示名称与不可打开的提示。原文仍可进入后续模型历史，见[拒绝内容与历史回放][py:test_refusal_metadata_survives_stream_durable_messages_and_rollout]。

## 什么时候会自动收起执行过程？

先分开核对三项事实。

| 要查什么 | 判断依据 |
| --- | --- |
| 一条文字是什么阶段 | `assistant_message.phase` 可为过程说明 `commentary`、最终答复 `final_answer` 或 `unknown`。[归一化][py:normalize_phase]后仍为未知的新正文用 `phase_origin` 区分从未提供、陌生值与撤回。旧记录缺少依据时保留未知。 |
| 这段回复的阶段信息是否自洽 | [运行快照][py:RunScope.capture_run_model_snapshot]固定 `native` 或 `legacy`。[阶段事件][py:AssistantOutput.publish_assistant_phase]记录模式和校验结果。初始为 `pending`，[响应完成校验][py:PhaseRun.finish]按源顺序判断。有明确最终答复或仅交付图片可为 `valid`，缺少最终答复通常为 `missing_final`。同一响应里工具调用和最终答复并存，即使工具排在前面，仍算 `conflict`。 |
| 执行是否成功结束 | [前端归并][reducer]收到推送 `done` 时可以结束流式显示，单靠它还不能确认成功。成功的 AG-UI `RUN_FINISHED`、运行终态快照或历史 `run_terminal` 可提供完成依据。旧消息默认的 `complete` 状态不足以确认成功。 |

同一回复段内，最终答复后继续发进展或调用工具会产生冲突。实际采纳用户补充后，[新段独立校验][py:PhaseRun.select_segment]，旧段的判断保留。收件、重试、工具续接不会单独开启新段。实时和重开按执行与段身份应用校验，旧的无段事件沿用运行级解释。

[折叠策略][policy]按非空文本项首次出现的次序判断，迟到的增量不改变哪一项排在末尾。[整轮展示][turn]先看最后可见的回复段能否收起过程，再决定前段哪些文字仍留在原处。

- 成功且有收尾正文时，明确的最终答复全部保留。阶段混杂时，未知文字也保留。没有明确最终答复时，末段保留最后一个非空文本项，即使它是过程说明。前段仅剩过程说明时，后段已有收尾正文才允许一起收起。
- 整段都没有明确阶段时，可在确认成功后把较早的文字归入过程。展示推断不回写阶段。仅有直接答复时没有过程开关。仍需用户操作的社交登录卡保持可见。
- 仍在生成、阶段待定或冲突、成功记录中仍有运行中的工具时，相关内容保持展开。失败或中断时默认展开，手动收起过程仍保留最后一项文字。[搜索或引用定位][history]可临时展开命中处。

### 复制、通知与定时投递各取哪些文字？

- [复制消息][list]按该展示行的内容块取文，包含过程文字。
- [普通完成通知][py:completed_reply]与[定时任务 IM 结果][py:final_run_text]共用[结果正文判断][py:select_result_text]。在本次执行最近采纳的输入和最后一次工具请求或结果之后，明确的最终答复只在[同段、同一回复对象内拼接][py:test_one_notice_uses_the_applied_inputs_in_order_even_after_another_run]。冲突、过程说明、残段和图片内部保存说明不能充当结果。
- 正常结束且没有明确最终答复时，新记录只接受唯一一条完整、非空、从未提供阶段的正文。陌生值和撤回不满足条件。旧记录缺少来源时，[普通通知][notifications]保留末条未知正文的兼容，定时 IM 只在兼容模式接受[单条未知正文][py:test_final_phase_and_tool_boundaries_exclude_private_and_partial_text]。普通完成通知无正文时不生成，定时任务按[投递规则][schedule]提示。

## 重试、继续和重开，哪些文字会消失？

| 现象 | 对照依据 |
| --- | --- |
| 网络重试后刚显示的字消失 | [流式处理][py:AssistantOutput.track_assistant_stream]发出 `assistant_message_reset`，列出该次尝试尚未持久化的文本项。前端只移除清单命中的文本块，重复撤回无额外影响。参见[断线后保留已完成工具操作][py:test_desktop_disconnect_retracts_uncommitted_text_and_does_not_repeat_tools]。 |
| 失败后重开仍有半句话，点继续后看不到了 | 异常中断时，[尚未提交的可见文字][py:test_partial_items_are_visible_and_do_not_become_final]可带 `partial` 落盘，即使已收到最终答复标签。[继续任务分组][recovery]仅在相邻助手行有直接来源关系时合并，去掉前一行的残缺文字，保留完整块，采用新执行的状态。原记录仍在，夹有新用户消息时分开显示。 |
| 补查历史后，刚生成的文字还在 | [时间线][timeline]按回复段与块身份合并。已有持久版本的文字用历史内容，保留尚未落盘的块和已结束的实时工具结果。带段身份的历史文本标作 `durable`，同一 ID 的迟到推送增量会跳过。运行日志去重见[前端同步][frontend]。 |
| 重开时有来源，重复请求回放只看到正文 | [历史投影][projection]读取持久记录的 `content_parts`。[已完成请求的幂等回放][py:Execution._execute]复用[原文本项 ID 和运行模式][py:test_idempotent_replay_retains_item_ids_and_original_run_mode]，逐项重发正文及原阶段。这条路径没有重发内容标注事件。 |

[时间线行替换][changes]只记录同序替换和追加，供[布局][layout]识别可复用的行。即使首尾相同，中间行也可能换了归属。无法追溯变化时重新计算，继续任务的前一行迟到更新时也要重新合并。见[替换、定位与读取增长回归][growth-tests]。

## 点消息里的链接会去哪里？

[聊天 Markdown][markdown]关闭裸地址自动链接和流式自动补全，未写完的目标不会被补成可点击路径。[交互入口][interaction]从实际链接或附件卡取得目标，保留来源会话。切换会话、节点消失或目标改变时，尚未完成的解析结果失效。图片预览和移除仍由原组件处理。

| 点击的目标 | 谁来处理 |
| --- | --- |
| 页面内锚点 | [前端动作][actions]在当前内容范围查找匹配 ID，包含嵌套的开放 Shadow DOM，找到后滚动到目标。 |
| 外部链接 | [目标分类][targets]识别 HTTP、HTTPS、邮件和电话链接，由 `openUrl` 请求系统打开。未知协议、含控制字符的地址及有歧义的双斜线开头路径会显示不可用。 |
| 普通文件或目录 | 桌面向 `POST /v1/link-targets/resolve` 提交目标和上下文。[Bridge 解析][py:resolve_target]以会话工作目录或人格文件所在目录为相对路径基准。缺基准时拒绝相对路径。绝对路径无需读取会话历史。[路径检查][py:inspect_path]先试原名，再考虑行列后缀和编码。文件 URI 只解码一次。 |
| 附件或生成图片 | [附件地址识别][actions]要求与 Bridge 同源、路径精确匹配资产或草稿内容路由，且没有查询参数和片段。资产要用 [SessionRead.has_attachment][py:SessionRead.has_attachment]核对本会话活动引用，草稿按草稿 ID 查找，两者都校验[附件原件][attachments]。同一路径换了端口就不再匹配附件身份。 |

本地解析只返回文件、目录或不可用原因。用户执行菜单动作时重新解析，[原生定位命令][native]再次核对绝对路径和目标类型。文件在文件管理器中定位，目录直接打开。菜单出现后文件已删除或变成目录时，定位会失败。

## 从哪些反例复核？

- [消息交错与模型切换][phase-tests]、[内容标注与历史一致性][part-tests]和[拒绝与不可用来源][source-tests]覆盖同一项在不同入口的呈现。
- [缺失阶段和冲突][policy-tests]、[撤回和显式继续][recovery-tests]、[重开后复制与定位][list-tests]分别核对保留哪些字、隐藏哪些块、能否再次找到原文。
- [未写完的链接][markdown-tests]、[切换会话时取消解析][interaction-tests]、[附件地址与原生调用][action-tests]和[跨会话引用与原件缺失][link-tests]覆盖从渲染到定位的各个交接点。

[conversation]: conversation.md
[meaning]: session-semantics.md
[attachments]: attachments.md
[history]: history-access.md
[frontend]: frontend-state.md
[py:AssistantOutput.track_assistant_stream]: ../../../agent/src/agent/conversation_engine/output.py
[py:PhaseRun.begin_response]: ../../../agent/src/agent/assistant_phase/state.py
[py:PhaseRun.select_segment]: ../../../agent/src/agent/assistant_phase/state.py
[py:select_result_text]: ../../../agent/src/agent/sessions/reading/result_text.py
[py:encode_stream]: ../../../agent_bridge/src/agent_bridge/protocols/ag_ui/encoders.py
[py:AssistantOutput.append_assistant_event]: ../../../agent/src/agent/conversation_engine/output.py
[py:ResponsesState._finish]: ../../../llm_providers/src/llm_providers/responses/stream.py
[py:PhaseRun.reconcile_phases]: ../../../agent/src/agent/assistant_phase/state.py
[py:test_lifecycle_updates_do_not_repeat_text_or_memory]: ../../../agent/tests/test_assistant_phase.py
[py:normalize_annotations]: ../../../llm_providers/src/llm_providers/assistant_content.py
[py:test_refusal_metadata_survives_stream_durable_messages_and_rollout]: ../../../agent/tests/test_assistant_phase.py
[py:normalize_phase]: ../../../agent/src/agent/assistant_phase/state.py
[py:RunScope.capture_run_model_snapshot]: ../../../agent/src/agent/conversation_engine/run.py
[py:AssistantOutput.publish_assistant_phase]: ../../../agent/src/agent/conversation_engine/output.py
[py:PhaseRun.finish]: ../../../agent/src/agent/assistant_phase/state.py
[py:completed_reply]: ../../../agent/src/agent/sessions/reading/turns.py
[py:final_run_text]: ../../../agent_bridge/src/agent_bridge/scheduled_tasks/notifications.py
[py:test_one_notice_uses_the_applied_inputs_in_order_even_after_another_run]: ../../../agent_bridge/tests/test_notifications.py
[py:test_final_phase_and_tool_boundaries_exclude_private_and_partial_text]: ../../../agent_bridge/tests/test_scheduled_im_notifications.py
[py:test_desktop_disconnect_retracts_uncommitted_text_and_does_not_repeat_tools]: ../../../agent/tests/test_tool_calling_integration.py
[py:test_partial_items_are_visible_and_do_not_become_final]: ../../../agent/tests/test_assistant_phase.py
[py:Execution._execute]: ../../../agent/src/agent/conversation_engine/execution.py
[py:test_idempotent_replay_retains_item_ids_and_original_run_mode]: ../../../agent/tests/test_assistant_phase.py
[py:resolve_target]: ../../../agent_bridge/src/agent_bridge/routes/link_targets.py
[py:inspect_path]: ../../../agent_bridge/src/agent_bridge/routes/link_targets.py
[py:SessionRead.has_attachment]: ../../../agent/src/agent/sessions/reading/snapshot.py
[reducer]: ../../../frontend/src/stores/conversationReducer.ts
[list]: ../../../frontend/src/pages/chat/components/MessageList.tsx
[projection]: ../../../frontend/src/stores/sessionProjection.ts
[parts]: ../../../frontend/src/stores/assistantContent.ts
[sources]: ../../../frontend/src/pages/chat/components/AssistantContentDetails.tsx
[policy]: ../../../frontend/src/pages/chat/components/executionDisclosurePolicy.ts
[turn]: ../../../frontend/src/pages/chat/components/turnDisclosure.ts
[recovery]: ../../../frontend/src/stores/taskRecovery.ts
[timeline]: ../../../frontend/src/stores/chatTimeline.ts
[changes]: ../../../frontend/src/stores/messageReplacements.ts
[layout]: ../../../frontend/src/pages/chat/components/turnLayout.ts
[markdown]: ../../../frontend/src/pages/chat/components/chatMarkdownConfig.ts
[interaction]: ../../../frontend/src/components/app/link-interactions/LinkInteractionBoundary.tsx
[actions]: ../../../frontend/src/lib/links/actions.ts
[targets]: ../../../frontend/src/lib/links/targets.ts
[native]: ../../../frontend/src-tauri/src/link_navigation/mod.rs
[growth-tests]: ../../../frontend/src/pages/chat/components/turnProjection.cost.test.ts
[phase-tests]: ../../../frontend/src/stores/assistantPhase.test.ts
[part-tests]: ../../../frontend/src/stores/assistantContent.test.ts
[source-tests]: ../../../frontend/src/pages/chat/components/AssistantContentDetails.test.ts
[policy-tests]: ../../../frontend/src/pages/chat/components/executionDisclosurePolicy.test.ts
[recovery-tests]: ../../../frontend/src/stores/taskRecovery.test.ts
[list-tests]: ../../../frontend/src/pages/chat/components/MessageList.scroll.test.ts
[markdown-tests]: ../../../frontend/src/lib/links/markdownRendering.test.ts
[interaction-tests]: ../../../frontend/src/components/app/link-interactions/LinkInteractionBoundary.test.ts
[action-tests]: ../../../frontend/src/lib/links/actions.test.ts
[link-tests]: ../../../agent_bridge/tests/test_link_targets.py
[notifications]: notifications.md
[schedule]: scheduling.md
