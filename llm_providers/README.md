# llm_providers · 模型请求与协议适配

本包把一次模型请求转换为服务商协议，归一化返回的正文、工具调用、用量、诊断和错误。[agent](../agent/README.md) 组织多轮对话和工具执行，[memory](../memory/README.md) 管理记忆抽取与召回。

## 调用与回放

上层面向 [LanguageModel](src/llm_providers/protocol.py) 编程。内置模型可通过 [create_language_model](src/llm_providers/factory.py) 创建，模型和档位由 [catalog](src/llm_providers/catalog.py) 校验。自定义连接从 [connections](src/llm_providers/connections/) 查起。

- `generate(ModelRequest)` 返回 `ModelResponse`，包含文本及可选的用量和诊断。[LLMClient](src/llm_providers/client.py) 的兼容方法 `complete()` 调用 `generate()`，只返回文本。
- `stream(ModelRequest)` 产出[标准事件](src/llm_providers/stream_events.py)。需要回放同一响应的多个输出项时使用 `ProviderAssistantTurn.to_openai_messages()`，单数方法只提供旧式聚合结果。

**流式与非流式调用都可能使用 Responses。** 查实际请求时先看绑定的 `ProviderSpec`，再对照下表。仅凭调用方法、模型名称或某次输出的阶段标签，无法确定协议。

| 要查的问题 | 实现入口 | 行为用例 |
| --- | --- | --- |
| 实际发往哪个接口，历史和单次设置怎样转换？ | [客户端分派](src/llm_providers/client.py)、[非流式 Responses](src/llm_providers/responses/generate.py)、[Responses 请求](src/llm_providers/responses/request.py)、[Chat 请求](src/llm_providers/chat_request.py) | [Responses 请求与结果](tests/test_responses.py)、[Chat 请求](tests/test_chat_request.py) |
| 自定义 Responses 何时只发新增内容，何时回退 HTTP？ | [会话与提交](src/llm_providers/responses/session.py)、[前缀核对与组帧](src/llm_providers/responses/continuation.py)、[传输选择](src/llm_providers/responses/exchange.py)、[连接失败记录](src/llm_providers/transport_health.py) | [跨轮与多图回放](tests/test_responses_incremental_integration.py)、[冷却与重测](tests/test_transport_health.py) |
| 流式输出项交错、阶段修正或末尾缺失时，哪些结果可以交付？ | [Responses 事件处理](src/llm_providers/responses/stream.py)、[标准事件与回放](src/llm_providers/stream_events.py) | [协议一致性](tests/test_responses_protocol.py)、[历史工具 ID](tests/test_responses_history_ids.py) |
| 请求失败后能否重试，如何停止等待？ | [错误归类](src/llm_providers/error_normalization.py)、[超时策略](src/llm_providers/timeouts.py)、[可取消流](src/llm_providers/cancellable_stream.py) | [流式恢复](tests/test_stream_recovery.py)、[非流式取消](tests/test_cancellable_completion.py) |

完整仓库中的[模型连接、切换与请求](../docs/architecture/topics/providers.md)说明模型选择何时生效、协议路由及重试边界。[助手回复与执行过程](../docs/architecture/topics/reply-display.md)解释调用方如何处理阶段标签和最终答复。

## 验证

在仓库根目录用 `./scripts/test/run.sh llm_providers/tests/test_responses.py` 或 Windows 的 `.\scripts\test\run.ps1 llm_providers/tests/test_responses.py` 检查模拟请求。要单独复核非流式分派，选取其中的 `test_generate_responses_final_json`。可使用[测试脚本说明](../scripts/README.md)中的 `-p no_external_http` 护栏，防止 HTTPX 意外访问外网。

需要真实服务验证时，先取得当次授权，再按同一脚本说明选择 `responses-smoke` 场景并传入 `--allow-llm`。模拟用例只覆盖本地协议处理。
