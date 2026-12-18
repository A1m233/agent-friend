# agent · 对话引擎

`agent` 负责会话读写、执行调度和对话编排。桌面或 QQ 发来一句话，先由 [Agent Bridge](../agent_bridge/src/agent_bridge/assembly.py) 组装的服务接收，再交给引擎。要从产品入口追踪一次执行，先看 [Bridge 怎样创建运行时](../agent_bridge/src/agent_bridge/agent_runtime_factory.py)。

## 从哪里开始读

| 要查的问题 | 源码入口 | 行为用例 |
| --- | --- | --- |
| 为什么新消息排队，或被当前执行接收？ | [AgentRuntime](src/agent/runtime/__init__.py) 接收工作，[调度器](src/agent/runtime/scheduler.py) 安排执行，[输入缓冲](src/agent/runtime/steering.py) 处理插话与停止 | [调度与取消](tests/test_runtime_scheduler.py)、[收件与采纳](tests/test_runtime_steering.py) |
| 编辑、提醒要取哪条输入？ | [SessionManager](src/agent/sessions/manager.py) 管理会话。用 [session_reader](src/agent/sessions/reading/reader.py) 取得快照，按问题选择 [SessionRead](src/agent/sessions/reading/snapshot.py) 的查询 | [输入查询与索引](tests/test_session_input_queries.py) |
| 一条输入为什么触发多次模型请求？ | [Conversation](src/agent/conversation.py) 为一次新执行装配[执行对象](src/agent/conversation_engine/execution.py)。[对话循环](src/agent/conversation_engine/loop.py)决定何时采样、使用工具或收尾。重复独立输入先[核对原答复](src/agent/sessions/replay.py) | [执行隔离](tests/test_conversation_execution_contract.py)、[工具循环](tests/test_tool_calling_integration.py)、[回放](tests/test_session_replay.py) |
| 本次请求里有哪些材料？ | [提示片段与消费者](src/agent/prompt_sections/README.md)、[系统提示装配](src/agent/system_prompt/composer.py)、[上下文管理](src/agent/context/) | [请求材料与顺序](tests/test_context_assembly.py) |
| 哪些内容会交给记忆模块？ | [记忆素材投影](src/agent/memory_feed.py) 从事件选取证据，交给 [memory](../memory/README.md) | [素材选择](tests/test_memory_feed.py)、[运行时接管轮后处理](tests/test_runtime_observe_migration.py) |

## 选对调用层次

`Conversation.send()` 消费 `stream()` 并拼接文本增量。要观察每个回复项、工具请求、结果或重置，直接消费 `stream()` 返回的[对话事件](src/agent/conversation_events.py)。排查用户端的收件回执、并发插话或停止时，还要经过运行时和 Bridge，单独调用 Conversation 无法验证整条路径。单次模型请求的协议转换见 [llm_providers](../llm_providers/README.md)。

从仓库根目录运行 `./scripts/test/run.sh agent/tests/test_runtime_steering.py`，Windows 使用 `.\scripts\test\run.ps1 agent/tests/test_runtime_steering.py`。可将参数替换为上表中的测试文件，路径前加 `agent/`。

## 完整仓库中的架构专题

- [会话写入与恢复](../docs/architecture/topics/session-persistence.md)和[轮次与输入归属](../docs/architecture/topics/session-semantics.md)说明什么已经落盘、谁能读取和编辑。
- [执行生命周期](../docs/architecture/topics/execution-lifecycle.md)和[对话循环](../docs/architecture/topics/conversation.md)说明插话、停止、工具续接与结束如何交接。
- [模型可见输入](../docs/architecture/topics/prompts.md)和[上下文预算](../docs/architecture/topics/context.md)说明历史、人格、记忆和工具如何进入本次请求。
