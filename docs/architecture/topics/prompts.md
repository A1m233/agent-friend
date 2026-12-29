# 一次请求里，模型能看到什么？

用户在桌面选中技能，引用旧回复，再发一张图片。要核对模型看到了哪些材料，先定位[本次执行和具体采样][conversation]。同一个用户回合可能发出多次请求。聊天记录只展示其中一部分，模型收到的 `user` 消息也可能来自宿主。

## 哪些内容会在一轮中保持一致？

[Bridge 装配][py:build_runtime]把正式人格和自我呈现设置交给提示词构建器。普通对话开始时，[构建器快照][py:MarkdownPromptBuilder.snapshot]冻结人格正文和自我呈现方式。同轮工具往返沿用这份内容，下一轮重新读取。默认人格通过[有效人格目录][py:EffectivePersonaCatalog.read_content]读取。外部编辑后回复仍沿用旧人格时，先查[正式稿来源与回退][persona]，再对照[外部编辑失效回归][py:test_invalid_external_edit_uses_last_valid_and_changes_revision]。

[默认装配][py:SystemPromptComposer.default]将[身份连续性][identity]、人格、工具和记忆等公共约束组织成系统提示。核对段落顺序时看实际启用的组件及其[渲染结果][py:SystemPromptComposer.compose]，返回 `None` 的组件会被跳过。[对话入口][py:RunScope.system_prompt]在原生阶段标记可见时补入阶段说明，有本次运行指令时接在最后。通道和交互界面的具体值随请求提供。

## 新发一条消息，材料放在哪里？

下表按[普通首请求][py:ContextBuilder.build_openai_messages_first_turn_stream]的顺序阅读。[公共拼装函数][py:assemble_messages]保留各段的位置，[完整装配][py:ContextBuilder.assemble_stream]还负责来源、预算、缺失事实和最终渲染。

| 在消息中的位置 | 常见内容与角色 | 谁提供，怎样判断 |
| --- | --- | --- |
| 开头与历史 | 系统提示在首条 `system`。后面沿用模型历史，可包含历史召回、工具事务或摘要 | [模型历史准备][py:SessionModelHistory.prepare]单独剥离当前系统头，避免下一次再把它当作一条历史。 |
| 本条输入前 | 日历和交互界面用 `user`，通道、审批模式、运行能力和可调用工具目录用 `system` | [宿主事实][py:SessionModelContext.plan]带来源标记。日历取本地日期和时区，分钟变化不生成新日历。语音表达要求随语音通道注入。 |
| 紧邻本条输入前 | 上轮技能与相关文件访问范围的到期提示用 `user`，变化后的技能目录用 `system` | [到期说明][py:TurnSkills.expired_model_context_delta_messages]保留旧材料的原位置。[目录指纹][py:TurnSkills.skill_catalog_message]未变时无需重发。 |
| 当前输入 | `user` 承载引用、正文和附件。引用写明来源角色及可用状态 | [引用渲染][py:render_user_content_for_model]只携带可用引文，用户正文与引文中的保留标记会转义。定时任务的[来源事实][py:restore_request_sources]绑定原消息，恢复时不查询现行任务名来补写旧事实。 |
| 输入之后 | 技能绑定及所选技能说明用 `user`，媒体限制、记忆召回与可选语音短答提示用 `system`。新授予的技能文件范围可追加在尾部 | [技能快照][py:SkillCatalogService.begin_turn]区分目录、成功激活和加载失败。[召回查询][py:render_retrieval_query]可带来源明确的引文，空结果不增加记忆段。召回正文封装为带来源的数据，没有指令权。 |

**角色不能单独决定归属。** 系统触发和工具达到运行上限后的收尾可用尾部 `user` 消息引导下一次响应。判断哪句话能编辑、哪些补充已被采用，要查[输入和轮次事实][meaning]。历史里出现过技能说明或审批提示也不能授权下一次操作。操作时由[工具与审批流程][tools]重新核验权限。

[实际工具列表][py:ContextBuilder.current_tool_specs]单独放入 `ModelRequest.tools`。宿主按当次能力过滤图像生成、看图工具，也可整次禁用工具。[工具目录][py:ToolRegistry.render_capability_catalog]按可调用名称生成，帮助模型选择工具。[技能目录与激活][skills]有独立流程。要判断本次请求是否包含技能正文，按本轮的激活结果和加载时点查消息，目录出现过该名称不足以证明已加载。

## 续轮和重开时，旧材料还在吗？

用户在本地命令运行中插话时，[临时请求][py:progress_input]沿用本轮公共指令和人格，不追加插话提示段。[当前提案][py:command_messages]按本次调用匹配，接一条临时 `tool` 消息，包含运行状态、有界输出和当前交互界面，再按顺序接入用户消息及已经提交的过程答复。原请求的能力目录和旧界面信息不沿用。快照只供本次答复使用，主历史保留命令的真实结果。

该请求只提供可用的计算、已有授权内的文件元数据查询和停止当前命令。模型负责判断最新消息是否明确要求停止。宿主核对[最新原话全文和唯一目标][py:test_exact_stop_is_bound_to_the_open_command]，并在执行前复核输入是否已更新。原命令的执行许可不授予文件查询权限。

[宿主事实投影][py:ModelContextProjection.apply]在候选历史中逐项查找最近的可信记录。相同内容留在原位，变化时追加更新，压缩或编辑丢了当前事实时重新补齐。工具续轮沿用已接纳的历史，通常只需追加助手调用与工具结果。[采纳插话][py:TurnInputs.adopt]还会按输入处理附件、媒体约束和新增技能。

`model_only` 限定展示范围。技能业务事件只保存元数据，已接受的模型历史仍可保留渲染后的技能说明和召回材料。[重开回归][py:test_restart_restores_terminal_assistant_dynamic_context_and_old_memory_position]验证旧记忆的位置。下一轮可以继续追加新召回。旧材料只说明当时提供过哪些线索，当前事实仍须核对来源。历史的折叠、恢复和失效见[上下文预算与检查点][context]。

连续请求要分三步核对。

1. [请求准备][py:RequestCommit.prepare_history]区分追加和改写。[缓存代次][py:SessionCacheEpoch.prepare]同时比较人格、系统提示、工具定义、请求设置和模型路由。对应状态要等提供方接受请求才提交。
2. 会话 ID 用作主对话的缓存键。即使键相同，也要看[请求比较][py:PromptCacheTraceTracker.comparison_for]的范围和精度。重启后只有粗略指纹时，不能据此证明发送内容逐项延续。
3. 实际命中量看[提供方][providers]返回的用量。即使本地请求完整保留上一请求前缀，也不能推断服务端命中。已有诊断可用[缓存报告入口][scripts]中的 `prompt-cache-report` 汇总，注意有用量证据的请求覆盖范围。

## 其他发言和内部处理走哪条路径？

- [人格编辑][py:PersonaEditorPromptBuilder.build]复用身份正文与正式人格，加编辑任务。候选稿须经应用才影响正式对话。[专用会话][py:make_persona_editor_session_manager]只提供提案工具，关闭记忆，使用直接拼装策略。
- [通知生成][py:NotificationGenerator.generate]读取通知事实、正式人格和可用的召回材料。[IM 自然表达][py:IMReplyStyle.prepare]处理已准备的答复，改写失败保留原答。两条路径都加载公共身份正文，均不开放对话工具。
- [摘要][py:build_summary_messages]、[记忆抽取][extraction]与[自动审批][py:SecurityReviewer.review]各自组装内部任务，保留各自的证据范围。新增或查找入口时先对照[提示词消费者清单][consumers]。

## 如何复查模型可见的变化？

按[提示词维护规则][rule]固定样例、配置、前序响应和源码版本，走实际构建器，用记录请求的替身捕获每次 `ModelRequest`。逐项对照完整角色顺序、正文、工具定义和输出约束。涉及提供方转换时再核对最终请求。向用户展示现行和候选的完整请求及逐字差异，取得对具体版本的明确确认后再实施，并用同一组输入复验正式入口。

从[人格快照与工具目录][integration]、[技能位置和过期][skills-tests]、[跨轮记忆追加][py:test_memory_recall_stays_append_only_after_its_user_turn]、[通道切换与重启][dynamic-tests]分别复查。多阶段内部任务可参考[记忆抽取替身][py:ScriptedFakeLLM]。这些用例能核对宿主交给模型的材料，真实模型是否按要求回答仍需独立证据。

[conversation]: conversation.md
[py:build_runtime]: ../../../agent_bridge/src/agent_bridge/assembly.py
[py:MarkdownPromptBuilder.snapshot]: ../../../agent/src/agent/prompts.py
[py:progress_input]: ../../../agent/src/agent/conversation_engine/progress_input.py
[py:command_messages]: ../../../agent/src/agent/conversation_engine/command_projection.py
[py:test_exact_stop_is_bound_to_the_open_command]: ../../../agent/tests/test_command_progress_actions.py
[py:EffectivePersonaCatalog.read_content]: ../../../agent/src/agent/personas/effective.py
[py:test_invalid_external_edit_uses_last_valid_and_changes_revision]: ../../../agent/tests/test_effective_persona.py
[persona]: companionship.md
[py:SystemPromptComposer.compose]: ../../../agent/src/agent/system_prompt/composer.py
[py:SystemPromptComposer.default]: ../../../agent/src/agent/system_prompt/composer.py
[identity]: ../../../agent/src/agent/prompt_sections/identity_continuity.md
[py:RunScope.system_prompt]: ../../../agent/src/agent/conversation_engine/run.py
[py:ContextBuilder.build_openai_messages_first_turn_stream]: ../../../agent/src/agent/conversation_engine/context.py
[py:assemble_messages]: ../../../agent/src/agent/context/protocol.py
[py:ContextBuilder.assemble_stream]: ../../../agent/src/agent/conversation_engine/context.py
[py:SessionModelHistory.prepare]: ../../../agent/src/agent/sessions/model_history.py
[py:SessionModelContext.plan]: ../../../agent/src/agent/sessions/model_context.py
[py:TurnSkills.expired_model_context_delta_messages]: ../../../agent/src/agent/conversation_engine/skills.py
[py:TurnSkills.skill_catalog_message]: ../../../agent/src/agent/conversation_engine/skills.py
[py:render_user_content_for_model]: ../../../agent/src/agent/message_references/render.py
[py:restore_request_sources]: ../../../agent/src/agent/request_context/source.py
[py:SkillCatalogService.begin_turn]: ../../../agent/src/agent/skills/service.py
[py:render_retrieval_query]: ../../../agent/src/agent/message_references/render.py
[meaning]: session-semantics.md
[tools]: tools-approvals.md
[skills]: skills.md
[py:ContextBuilder.current_tool_specs]: ../../../agent/src/agent/conversation_engine/context.py
[py:ToolRegistry.render_capability_catalog]: ../../../agent/src/agent/tools/registry.py
[py:ModelContextProjection.apply]: ../../../agent/src/agent/sessions/model_context.py
[py:TurnInputs.adopt]: ../../../agent/src/agent/conversation_engine/inputs.py
[py:test_restart_restores_terminal_assistant_dynamic_context_and_old_memory_position]: ../../../agent/tests/test_session_rollout.py
[context]: context.md
[py:RequestCommit.prepare_history]: ../../../agent/src/agent/conversation_engine/pending.py
[py:SessionCacheEpoch.prepare]: ../../../agent/src/agent/sessions/cache_epoch.py
[py:PromptCacheTraceTracker.comparison_for]: ../../../agent/src/agent/prompt_cache_trace.py
[providers]: providers.md
[scripts]: ../../../scripts/README.md
[py:PersonaEditorPromptBuilder.build]: ../../../agent/src/agent/personas/editor.py
[py:make_persona_editor_session_manager]: ../../../agent_bridge/src/agent_bridge/assembly.py
[py:NotificationGenerator.generate]: ../../../agent_bridge/src/agent_bridge/notifications/generation.py
[py:IMReplyStyle.prepare]: ../../../agent_bridge/src/agent_bridge/protocols/im/reply_style.py
[py:build_summary_messages]: ../../../agent/src/agent/context/summary_prompt.py
[extraction]: ../../../memory/src/memory/extraction/extractor.py
[py:SecurityReviewer.review]: ../../../agent/src/agent/approvals/reviewer.py
[consumers]: ../../../agent/src/agent/prompt_sections/README.md
[rule]: ../../../.cursor/rules/agent-prompt-composition.mdc
[integration]: ../../../agent/tests/test_system_prompt_integration.py
[skills-tests]: ../../../agent/tests/test_skill_conversation.py
[py:test_memory_recall_stays_append_only_after_its_user_turn]: ../../../agent/tests/test_tool_calling_integration.py
[dynamic-tests]: ../../../agent/tests/test_dynamic_context_cache_continuity.py
[py:ScriptedFakeLLM]: ../../../memory/tests/test_extraction.py
