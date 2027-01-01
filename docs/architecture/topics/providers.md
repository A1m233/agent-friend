# 模型连接、切换与请求

## 选了另一个模型，哪次回复会用到它？

假设用户在工具运行期间切换模型，又补充了一句话。只要这句话仍由原执行采纳，工具结果和补充内容就交给原客户端。**核对已生成的回复要看该次执行记录的模型**，输入框显示的选择可能还在草稿中。

| 操作 | 生效条件 |
| --- | --- |
| 修改默认对话模型 | [桌面新对话][desktop-default]从 `chatModel` 取模型和推理档位。已有会话保留自己的配置。直接调用创建接口时省略模型，使用 [Bridge 的默认值][py:test_desktop_chat_model_setting_does_not_change_bridge_fallback]。 |
| 在已有会话切换 | [桌面会话状态][desktop]在空闲且没有待应用配置时提交 `PATCH /v1/sessions/{id}/runtime-config`。执行中选择的模型先通过预检，再存入对应草稿，插话不消耗这份选择。没有活动执行时，发送前先应用草稿配置，失败则不提交该条输入。[启动时发送][startup]可随目标请求指定在原会话应用配置。 |
| 从 IM 菜单切换 | [IM 控制器][im]与[会话接口][meta]共用[模型变更服务][py:SessionModelService.update]。服务端需取得执行与轮次保护，忙时可返回 `409 session_busy`。 |
| 仅为一次执行指定模型 | [请求服务][requests]把执行选项中的模型传给 `model_override`。[执行快照][py:RunScope.capture_run_model_snapshot]固定客户端、配置和阶段能力，覆盖同一次执行内的工具续接。临时指定的模型不会写入会话配置。 |
| 记忆抽取或生成通知 | 分别使用[记忆模型和桌面默认对话模型][config]，不从这次会话的覆盖项推断。[通知生成][py:NotificationGenerator.generate]只在 `chatModel` 缺失或为 `null` 时才查旧设置 `deepseekModel`，再回退到内置值。设置读取失败或选项格式错误时停止。 |

[会话配置写入][py:SessionManager.update_model_config]校验目标，配置相同时直接返回。有变化时先用工厂构造客户端，再追加一条 `model_config_change`，无需恢复整段对话。只给模型时使用目标默认档位，只给档位时保留当前模型。[读取当前配置][py:Session.current_model_config]从初始值和活动变更推导，兼容旧 `model_change`。下架的内置模型和已删除的自定义引用可以保留在历史里，无法执行时需重新选择，不能按同名自动替换。

对照[忙时选择与发送失败][desktop-tests]、[会话配置与旧模型恢复][switch-tests]和[工具循环中切换客户端][py:test_tool_loop_freezes_actual_llm_client_and_model_metadata]，分别检查草稿、落盘配置与实际请求去向。

## 列表里能选，是否就能调用？

[公开目录与预检][model-routes]回答两个问题。`GET /v1/models/catalog` 合并可见的内置选项和当前自定义连接，不含密钥。OpenRouter 仅保留旧配置兼容。`POST /v1/models/validate` 校验选项、构造客户端，估算默认人格与工具定义占用的输入窗口。它不创建会话，也不发生成请求，无法证明远端凭据可用或当前会话历史装得下。见[目录与预检回归][routes-tests]。

- [内置模型装配][py:build_provider_spec]按产品模型 ID 校验所属服务商和推理档位，组装调用名、地址、协议和默认参数。输入窗口优先取显式覆盖或目录值，缺失时[客户端][py:LLMClient.model_limits]只接受可解析的正数输入上限。输出上限需要独立依据。实际请求的[上下文预算][context]还要考虑本次历史和动态材料。
- [自定义目录][py:ModelDirectory.build_spec]按 `custom/<连接 UUID>/<模型 UUID>` 定位。连接给出基础地址、协议和凭据引用，模型给出远端名称与正数输入窗口。两个连接上的同名模型可以走不同协议，不能从名称继承内置模型能力。
- [草稿检查][py:inspect_draft]不写配置。发现模型时读取远端 `/models`，窗口优先看服务返回值，本地目录仅供参考。[测试模型][py:probe]会真实调用上游，关闭自动重试，最多发出三次生成请求。先用 HTTP 验证文本生成，成功后再验证模拟工具调用和结果回传。两项分别报告结果，均不涉及图片。
- 自定义客户端在[绑定执行][py:ConnectionRuntime.bind]时重新读取目录和凭据。修改地址后，已经绑定的执行沿用原地址。应用配置期间阻止新的自定义绑定，删除连接或其中模型前核对该连接是否在用。只有操作身份匹配且提交后的目录可读，才解除待应用状态。见[同名连接与窗口来源][directory-tests]、[执行期间改址、删除与应用失败][binding-tests]。

## 同一份请求如何发往不同协议？

[模型接口][protocol]以 `ModelRequest` 接收消息、工具、单次参数和缓存键。`ModelCallControl` 传递取消、等待策略、重试预算和诊断信息。上层通过 [generate][py:LLMClient.generate] 取 `ModelResponse` 中的文本与可选用量、诊断，通过 [stream][py:LLMClient.stream] 消费增量和工具调用。兼容入口 [complete][py:LLMClient.complete] 复用 `generate` 并返回文本。

**流式与非流式都按绑定规格的 `responses` 选路**，失败不自动切协议或改用另一个模型。按产品模型 ID 查[内置目录][py:build_provider_spec]或[自定义连接][py:ModelDirectory.build_spec]生成的规格。同一提供方的不同模型可以走不同协议。[非流式实现][py:generate_responses]复用传输层，明确设置 `stream_response=False`，见[非流式 Responses 回归][py:test_generate_responses_final_json]。

| 路由 | 请求和历史怎样转换 |
| --- | --- |
| 显式声明 Responses | [原生请求][py:prepare_request]将完整有效历史转为输入项，展开函数定义，拒绝调用方启用服务端存储或指定 `previous_response_id`。历史中工具 ID 在上次结果返回后再次使用时，仅在发出请求时重映射调用和对应结果。上次尚未配对就重用会被拒绝。 |
| 未声明 Responses | [Chat 请求][py:prepare_litellm_request]剥离原生阶段及内部分组字段，只合并显式同组的相邻助手项，保留工具事务。非流式使用 LiteLLM。流式对[匹配的 Kimi 模型][py:uses_kimi_stream_transport]直连，其余走 LiteLLM。 |

单次参数按顶层键覆盖默认值，再按目标协议校验。例如 Responses 将单一输出限额转成 `max_output_tokens`，多种限额并存时拒绝。DeepSeek 关闭思考映射为 `reasoning.effort=none`，Kimi 原生路由只接受 `auto` 工具选择。[自定义档位][py:custom_effort]的 `none` 省略强度参数，`effort:none` 显式传值。转换不会改写原始模型历史。对照[请求、档位与非流式结果][responses-tests]和[历史工具 ID 配对][history-tests]。

## 追问或回传工具结果时，旧图片还会再上传吗？

自定义 Responses 连接的 `responsesTransport` 缺省为“自动”。主对话流可通过 WebSocket 跨轮续接。“仅 HTTP”始终发送完整请求，不尝试升级。内置路由、独立生成、记忆和摘要沿用原路径。

[主对话流][py:LLMClient.stream]为支持缓存键的 OpenAI 兼容 Responses 请求从会话身份派生稳定的非明文 `prompt_cache_key`。显式设置优先。重连、增量帧、仅 HTTP 和回退复用同一键，新会话与分叉分别派生。DeepSeek Responses 不自动带键。键相同仍要核对请求前缀和已提交的连接状态，不能据此恢复旧响应。见[接收端验证][transport-tests]。

**能否续接由会话决定。** [会话传输状态][py:ResponsesSession]在内存中保留连接和上次响应引用。通过终态校验并[成功发布助手输出][py:AssistantOutput.publish_assistant]后，引用才可用。模型、凭据和请求设置仍匹配，且上次完整输入和有序输出逐项构成本次输入前缀时，[组帧逻辑][py:prepare_frame]才附上 `previous_response_id`，只发新增项。新结果即使包含相同的图片也照发。编辑、压缩、裁图或切换模型导致历史失效时，先断开旧连接，按当前有效历史完整发送。重启后也从全量开始。见[会话提交与切换][session-tests]和[跨轮、图片与断线回归][transport-tests]。

**是否再试 WebSocket 由连接决定。** [传输记录][py:TransportHealth]按连接、服务地址、协议和凭据版本跨会话及重启保留，不含对话或响应引用。明确不支持，或从未成功且传输失败后同一目标的 HTTP 请求成功，就记住回退。曾成功的连接遇到临时故障，本次执行余下请求走 HTTP。递增冷却期结束后，下一次业务请求可尝试恢复，并发请求直接走 HTTP。见[首次失败、冷却与并发回归][health-tests]。

设置和首次引导的“测试模型”可用独立临时连接重试。Responses 的“本次传输”根据[工具回传实测结果][probe-tests]展示，只有增量请求成功才显示已发送增量。仅当已保存目标与凭据版本保持一致且 WebSocket 测试成功时，[重测][py:ConnectionRuntime.transport_retest]才能解除原有回退。

## 能上传文件，模型就能看到图片吗？

[会话文件准入][py:AttachmentInputPolicy.validate]看文件服务、工具调用能力和数量、大小限制。公开目录的 `attachmentInputs` 用于判断能否添加文件，原生输入模态单独声明。[工具图片能力][py:supports_tool_images]还要核对绑定客户端、协议及该客户端此前是否收到过明确拒绝。

Responses 可在函数结果内传图。[Chat 转换][py:project_chat_tool_images]保留工具文本，等整批结果配齐再附上标明来源调用 ID 的图片。这里用到的 `user` 角色只存在于请求投影中，不产生真人收件。上游明确拒绝图片时，若还没有接受输出且重试预算足够，对话层可在当前绑定上停用图片传输，重建请求并保留工具来源。见[图片拒绝后的回归][file-tests]。

若上游只明确拒绝整次请求的图片数或图片总体积，当前绑定收紧对应的历史限制，保留看图能力。单图、单消息限制和缺少明确图片范围的 413 不会产生历史上限。重建沿用公共重试额度，无法保留最新完整组或输入未变化时不会重发。见[图片限制与重试回归](../../../agent/tests/test_conversation_request_retries.py)。

[生成图片的保存与投递][media]另查会话和渠道回执。[原生响应中的图片][image-tests]区分预览和最终结果，一旦开始生成图片就禁止自动重发。[独立图片工具][py:ImagegenTool.invoke]使用绑定连接的图片路由，有参考图时调用编辑接口，无参考图时调用生成接口。传输中断可能已有上游结果，不能按普通文本超时自动重试。

## 哪些流事件能当成最终结果？

[流式事件][events]用 `LLMTextDelta` 传递正文增量。`LLMActivity` 只说明上游有活动，不携带推理正文。`LLMToolCallDelta` 按索引累积，参数片段不能触发执行。Chat 在流末汇总可用的用量与停止原因，再发出 `LLMTurnDone`。一次模型响应结束后，[对话层][conversation]仍要校验工具、执行或拒绝调用，可能继续请求模型。

[客户端能力][py:get_model_capabilities]中的 `native` 表示已有原生阶段的正面依据，单条消息仍可能缺少标签。自定义 Responses 等未经确认的路由为 `unverified`。不提供阶段的 Chat 路由使用 `unavailable`。后两者都沿用兼容运行模式，连接测试或上次回复不会自动改变声明。

[Responses 解析][py:stream_responses]按输出项身份与顺序核对增量和完成快照。上游缺少终态、返回未完成、失败或取消时，不发 `LLMTurnDone`。阶段随项更新，最终以完成响应中的 `text_items` 为准。未知阶段的来源只用于产品判断，不能由模型名或文本位置补出原生阶段。[非流式取文][py:final_response_text]要求唯一明确的最终文本，也接受单个无阶段文本项。拒绝内容、意外工具调用和歧义结果不能用于内部文本任务。

[推理续接][py:render_provider_reasoning_state]按模型身份、档位与保存时的作用域处理。`tool_turn` 还要求同一执行，`conversation` 允许跨执行复用。自定义默认档位未指定强度，仍可能需要续接。核对[阶段与协议冲突][protocol-tests]、[推理回放][reasoning-tests]和[历史接口对私有状态的过滤][switch-tests]。

## 请求中断，谁决定重试？怎样核对用量？

[错误归一][py:map_provider_error]区分本地参数校验、协议异常和上游拒绝。[Bridge 错误映射回归][error-tests]核对这些来源，避免把 SDK 本地拒绝计为上游失败。[等待策略][py:resolve_timeout_policy]分开限制连接、写入、等待响应和流中静默。持续有进展的流可以超过静默时限。调用方的业务截止时间与取消在退避期间仍生效。

- 传输层关闭 SDK 自动重试。客户端只对网络错误与明确的暂时性服务故障在同一路由重试。网络错误和引擎过载有各自的[重试上限][py:LLMClient._retry_limit]。服务端要求等待的时间超出上限时停止重试。普通限流、认证失败和额度不足不会触发这类重试。调用方还可收紧或关闭重试，例如通知生成关闭自动重试。
- 只有支持丢弃未提交文本的调用方才能开启输出后重试。桌面对话开启此选项，收到 `LLMRetryScheduled` 时清空当次文本和工具参数，语音等其他调用保留默认限制。已完成的响应不能重发。上下文重建、空响应修复和去图由对话层判断，与主请求的传输重试共用预算。见[退避与取消][retry-tests]、[静默和截止时间][timeout-tests]和[共用预算回归][py:test_transport_and_empty_response_repair_share_one_budget]。
- [Responses 传输][py:ResponsesExchange]在握手不可用且尚未发送业务请求时可直接改走 HTTP。已尝试发送后断流，普通生成按原预算恢复，可能再次计费。上游明确拒绝旧响应引用时，丢弃旧连接并按完整输入恢复。可能已经启动且无法核实的远端操作禁止自动重发。
- 一次执行可能有多次逻辑调用。按[调用日志][observation]的 `call_id` 分开核对 `retry_plans`、`http_attempts`、`websocket_handshakes` 和 `websocket_frames`。握手不计为模型请求，退避期间取消时，已有计划也可能没有下一次发送。
- [完整请求摘要][py:witness_from_body]用于比较前缀，`request_bytes` 记录完整投影大小。[传输诊断][events]另记 `transport_mode`、`transport_reason` 和本次发出的 JSON 字节数 `sent_bytes`。这些值只覆盖 AF 到所配服务，无法证明代理向上游发了多少字节或上游缓存是否命中。
- `cache_key_present` 表示内部请求是否持键。按尝试看 `cache_key_send_state`，区分带键发出、无键发出、确定未发及证据不足。只有准备好的请求体或握手成功时不能认定已发。旧记录缺少字段时按未知处理。诊断不记录缓存键原文，实际读取量另看提供方用量。
- [用量归一][usage]保留来源与推导标记。Responses 的 `input_tokens` 已含缓存部分，不能重复相加。Chat 可从尾块或 Kimi 的 `choice.usage` 读取用量。缓存未报告与明确为零要分开。Chat 诊断只在响应提供时记录 `response_cost` 和来源。单次返回的用量与可选成本无法证明所有尝试的实际扣费。对照[用量与缓存口径][usage-tests]、[缓存观测缺失值][cache-tests]和[重试次数核对][responses-tests]。

[desktop-default]: ../../../frontend/src/lib/model-config/index.ts
[py:test_desktop_chat_model_setting_does_not_change_bridge_fallback]: ../../../agent_bridge/tests/test_assembly.py
[desktop]: ../../../frontend/src/stores/conversation.ts
[startup]: ../../../frontend/src/stores/startupText.ts
[im]: ../../../agent_bridge/src/agent_bridge/protocols/im/control.py
[meta]: ../../../agent_bridge/src/agent_bridge/routes/meta.py
[py:SessionModelService.update]: ../../../agent_bridge/src/agent_bridge/session_models.py
[requests]: ../../../agent_bridge/src/agent_bridge/session_requests/service.py
[py:RunScope.capture_run_model_snapshot]: ../../../agent/src/agent/conversation_engine/run.py
[config]: configuration.md
[py:NotificationGenerator.generate]: ../../../agent_bridge/src/agent_bridge/notifications/generation.py
[py:SessionManager.update_model_config]: ../../../agent/src/agent/sessions/manager.py
[py:Session.current_model_config]: ../../../agent/src/agent/sessions/session.py
[desktop-tests]: ../../../frontend/src/stores/conversation.test.ts
[switch-tests]: ../../../agent_bridge/tests/test_meta_channel_routes.py
[py:test_tool_loop_freezes_actual_llm_client_and_model_metadata]: ../../../agent/tests/test_tool_calling_integration.py
[model-routes]: ../../../agent_bridge/src/agent_bridge/routes/models.py
[routes-tests]: ../../../agent_bridge/tests/test_model_routes.py
[py:build_provider_spec]: ../../../llm_providers/src/llm_providers/catalog.py
[py:LLMClient.model_limits]: ../../../llm_providers/src/llm_providers/client.py
[context]: context.md
[py:ModelDirectory.build_spec]: ../../../llm_providers/src/llm_providers/connections/directory.py
[py:inspect_draft]: ../../../agent_bridge/src/agent_bridge/model_connections/inspection.py
[py:probe]: ../../../agent_bridge/src/agent_bridge/model_connections/inspection.py
[py:ConnectionRuntime.bind]: ../../../agent_bridge/src/agent_bridge/model_connections/runtime.py
[directory-tests]: ../../../llm_providers/tests/test_connections.py
[binding-tests]: ../../../agent_bridge/tests/test_model_connections.py
[protocol]: ../../../llm_providers/src/llm_providers/protocol.py
[py:LLMClient.complete]: ../../../llm_providers/src/llm_providers/client.py
[py:test_generate_responses_final_json]: ../../../llm_providers/tests/test_responses.py
[py:LLMClient.generate]: ../../../llm_providers/src/llm_providers/client.py
[py:LLMClient.stream]: ../../../llm_providers/src/llm_providers/client.py
[py:prepare_request]: ../../../llm_providers/src/llm_providers/responses/request.py
[py:prepare_litellm_request]: ../../../llm_providers/src/llm_providers/chat_request.py
[py:uses_kimi_stream_transport]: ../../../llm_providers/src/llm_providers/kimi_transport.py
[py:custom_effort]: ../../../llm_providers/src/llm_providers/custom_reasoning.py
[responses-tests]: ../../../llm_providers/tests/test_responses.py
[history-tests]: ../../../llm_providers/tests/test_responses_history_ids.py
[py:ResponsesSession]: ../../../llm_providers/src/llm_providers/responses/session.py
[py:AssistantOutput.publish_assistant]: ../../../agent/src/agent/conversation_engine/output.py
[py:prepare_frame]: ../../../llm_providers/src/llm_providers/responses/continuation.py
[py:TransportHealth]: ../../../llm_providers/src/llm_providers/transport_health.py
[py:ResponsesExchange]: ../../../llm_providers/src/llm_providers/responses/exchange.py
[py:ConnectionRuntime.transport_retest]: ../../../agent_bridge/src/agent_bridge/model_connections/runtime.py
[session-tests]: ../../../agent/tests/test_responses_session_lifecycle.py
[transport-tests]: ../../../llm_providers/tests/test_responses_incremental_integration.py
[health-tests]: ../../../llm_providers/tests/test_transport_health.py
[probe-tests]: ../../../agent_bridge/tests/test_model_connection_transport.py
[py:AttachmentInputPolicy.validate]: ../../../agent/src/agent/attachments/input_policy.py
[py:supports_tool_images]: ../../../llm_providers/src/llm_providers/multimodal/tool_images.py
[py:project_chat_tool_images]: ../../../llm_providers/src/llm_providers/multimodal/chat_images.py
[file-tests]: ../../../agent/tests/test_session_file_inputs.py
[media]: attachments.md
[image-tests]: ../../../llm_providers/tests/test_generated_images.py
[py:ImagegenTool.invoke]: ../../../agent/src/agent/tools/builtin/image_gen/tool.py
[events]: ../../../llm_providers/src/llm_providers/stream_events.py
[conversation]: conversation.md
[py:stream_responses]: ../../../llm_providers/src/llm_providers/responses/stream.py
[py:get_model_capabilities]: ../../../llm_providers/src/llm_providers/protocol.py
[py:final_response_text]: ../../../llm_providers/src/llm_providers/final_result.py
[py:render_provider_reasoning_state]: ../../../llm_providers/src/llm_providers/reasoning.py
[protocol-tests]: ../../../llm_providers/tests/test_responses_protocol.py
[reasoning-tests]: ../../../llm_providers/tests/test_reasoning_continuation.py
[py:map_provider_error]: ../../../llm_providers/src/llm_providers/error_normalization.py
[error-tests]: ../../../agent_bridge/tests/test_model_failure_mapping.py
[py:resolve_timeout_policy]: ../../../llm_providers/src/llm_providers/timeouts.py
[py:LLMClient._retry_limit]: ../../../llm_providers/src/llm_providers/client.py
[retry-tests]: ../../../llm_providers/tests/test_stream_recovery.py
[timeout-tests]: ../../../llm_providers/tests/test_timeout_policy.py
[py:test_transport_and_empty_response_repair_share_one_budget]: ../../../agent/tests/test_tool_calling_integration.py
[observation]: ../../../llm_providers/src/llm_providers/call_observation.py
[py:witness_from_body]: ../../../llm_providers/src/llm_providers/request_witness.py
[usage]: ../../../llm_providers/src/llm_providers/usage.py
[usage-tests]: ../../../llm_providers/tests/test_context_window_and_usage.py
[cache-tests]: ../../../llm_providers/tests/test_prompt_cache_observation.py
[py:generate_responses]: ../../../llm_providers/src/llm_providers/responses/generate.py
