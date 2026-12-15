# 系统全景与模块依赖

从桌面发送一条消息，会跨过窗口、桌面宿主与本地服务三个边界。模型、记忆和工具编排都在 Agent Bridge 装配的运行环境里。排查问题时先分辨进程，再找进程里的责任模块。

## 运行时谁和谁通信

下图只画主要通信方向。虚线表示按平台、配置或使用场景才出现的连接。开发时另有直接启动各服务和浏览器调试的路径。

```mermaid
flowchart TD
    UI["React 窗口 · 对话 / 设置 / 桌宠"] <-->|"命令、事件"| Host["Tauri 宿主"]
    Host -->|"管理本地服务"| Bridge["Agent Bridge"]
    UI -->|"HTTP 请求与读取"| Bridge
    Bridge -->|"推送订阅"| Host
    Host -.-> Voice["Voice Bridge"]
    UI -.-> Voice
    Voice -->|"会话与对话协议"| Bridge
    IM["QQ 私聊"] <-.-> Bridge
    Bridge -.->|"QQ 单次语音转写"| Voice
    subgraph proc["Agent Bridge 进程内"]
      Bridge -->|"装配与调度"| Engine["AgentRuntime / Conversation"]
      Engine --> Sessions["会话管理与日志"]
      Engine --> Tools["工具注册、审批与执行"]
      Engine --> Memory["记忆"]
      Engine --> Models["模型适配"]
      Memory --> Models
    end
    Tools -.-> Commands["命令运行环境与子进程"]
    Tools -.-> External["在线工具服务"]
    Models -.-> ModelAPI["配置的模型服务"]
```

- [聊天入口][chat]和其他窗口各自持有界面状态。窗口通过[本地 HTTP 客户端][http]访问服务，也通过 Tauri 命令使用宿主能力。[前端状态][frontend]说明用户切换会话后，迟到的响应如何处理。
- [桌面宿主][host]管理窗口、实例、系统集成和运行服务。[原生订阅][subscriber]将 Bridge 事件传回窗口。网页调试没有相同的原生订阅，见[协议与推送][protocol]。
- [Agent Bridge 入口][py:create_app]装配进程内共享对象。[Voice Bridge][voice-app]独立启动，通过 [AgentBridgeClient][py:AgentBridgeClient]操作会话。QQ 接入由 Agent Bridge 内的[通道运行时][im]承接。[QQ 语音解析][py:QQVoiceMessageResolver._transcribe_attachment]优先采用平台已有转写，缺失时才请求语音服务识别。
- 模型调用与可选工具服务有各自的可用条件。没有可用的模型凭据时，[本地控制接口仍可启动][py:test_runtime_starts_without_llm_credentials_for_local_control_plane]。排查“窗口已开却无法聊天”要分开查[宿主与服务][desktop]、[模型连接][providers]和[首条输入][startup]。

## 从启动到退出，哪个对象在起作用

| 时点 | 谁持有状态 | 跨模块交接 |
| --- | --- | --- |
| 宿主选择运行实例 | [服务管理器][supervisor] | 分清当前连接、进程归属与安装来源。不能仅凭端口有响应就推定代码版本 |
| 装配本地能力 | [build_runtime][py:build_runtime]、[BridgeRuntime][py:BridgeRuntime] | 会话、工具、模型、可选记忆、审批、任务与通知在此连接。模型客户端预热和部分本地准备可并发 |
| 服务开始接收工作 | [应用生命周期][py:_make_lifespan] | 先恢复已删除项的清理，再启动执行与相关服务。工具事务、通知与任务恢复有各自进度。调度派发受任务恢复和当前是否接收工作的约束，见[恢复期间停止接收][py:test_quiesce_during_scheduled_recovery_keeps_due_work_for_next_start] |
| 每次执行 | [运行时工厂][py:build_agent_runtime]、[会话管理器][py:SessionManager.open_for_execution] | 工厂按会话取执行对象，注入工具钩子与执行后处理。进程启动、会话驻留、一次执行和一次模型请求的寿命不同 |
| 退出与重开 | [生命周期清理][py:_make_lifespan]、[资源关闭][py:BridgeRuntime.close] | Bridge 正常停机时先等待恢复工作停止，再收束调度、投递与执行服务。托盘退出可由宿主直接终止受管进程树，不能保证 Python 清理完成。重启后按[恢复索引][recovery]核对持久化记录 |

## 模块之间有哪些直接依赖

节点使用[工作区成员][workspace]的 `project.name`，箭头从使用方指向其 `project.dependencies` 直接声明的另一成员。带条件的依赖也按声明展示。图中省略第三方库、可选依赖组、测试依赖和根项目统一安装的依赖。

[依赖图生成器][py:workspace_diagram]只负责下面这张图。检查发现清单和图不一致时，先核对依赖变更，再用检查输出的完整图块替换原块。

<!-- workspace-dependencies -->
```mermaid
flowchart LR
    pkg_agent["agent"]
    pkg_agent_bridge["agent-bridge"]
    pkg_agent_eval["agent-eval"]
    pkg_llm_providers["llm-providers"]
    pkg_memory["memory"]
    pkg_memory_eval["memory-eval"]
    pkg_runtime_config["runtime-config"]
    pkg_tools["tools"]
    pkg_voice_bridge["voice-bridge"]
    pkg_agent --> pkg_llm_providers
    pkg_agent --> pkg_memory
    pkg_agent_bridge --> pkg_agent
    pkg_agent_bridge --> pkg_llm_providers
    pkg_agent_bridge --> pkg_memory
    pkg_agent_bridge --> pkg_runtime_config
    pkg_agent_eval --> pkg_agent
    pkg_agent_eval --> pkg_llm_providers
    pkg_agent_eval --> pkg_runtime_config
    pkg_memory --> pkg_llm_providers
    pkg_memory_eval --> pkg_agent
    pkg_memory_eval --> pkg_llm_providers
    pkg_memory_eval --> pkg_memory
    pkg_memory_eval --> pkg_runtime_config
    pkg_tools --> pkg_agent
    pkg_tools --> pkg_llm_providers
    pkg_tools --> pkg_memory
    pkg_tools --> pkg_runtime_config
    pkg_voice_bridge --> pkg_runtime_config
```

核对清单可从 [agent][a]、[agent_bridge][b]、[voice_bridge][v]、[memory][m]、[llm_providers][p]、[runtime_config][c]、[tools][t]、[agent_eval][e] 和 [memory_eval][r] 进入。

**只看清单会漏掉几条实际引用。** [产品版本读取][info]和[社交连接][social]在 `agent` 内直接引用 `runtime_config`。[行为评测][eval]直接引用 `memory`。[开发工具的一条按需路径][aux]会导入 `agent_bridge.runtime_config`。这些引用没有都出现在各自包的直接依赖表中。拆开安装、改打包收集范围或移动公共类型时要同时查调用点，工作区整装通过不能证明各包可独立运行。

## 源码目录的边界

| 容易混淆的入口 | 实际职责 |
| --- | --- |
| `frontend/src`、`frontend/src-tauri/src` 与 `client/` | React 入口和 Rust 宿主都在 `frontend/`。本次核对的 `client/` 仅含说明。跨语言契约应同时核对两端类型和调用，`shared/` 当前没有统一的协议实现 |
| `agent/src/agent/tools`、`tools/` 与 `scripts/` | 第一处是[模型可用工具][tools]，后两处承载[开发与验证入口][dev]。实际进入安装包的内容见[构建与安装][build] |
| 产品 Skill、仓库 Skill 和独立指南 | [产品能力][skills]通过内置和本机目录装配。仓库的 Coding Agent 工作流服务于开发。用户指南有独立的发布与生效路径 |
| `agent_eval/`、`memory_eval/`、`experiments/` | 两套[评测][evaluation]分别检查行为与记忆。实验目录保留独立原型，判断当前产品行为时要回到实际装配和入口 |

[chat]: ../../frontend/src/pages/chat/main.tsx
[http]: ../../frontend/src/services/http.ts
[host]: ../../frontend/src-tauri/src/lib.rs
[subscriber]: ../../frontend/src-tauri/src/push_subscriber.rs
[supervisor]: ../../frontend/src-tauri/src/runtime_services/supervisor.rs
[voice-app]: ../../voice_bridge/src/voice_bridge/app.py
[py:AgentBridgeClient]: ../../voice_bridge/src/voice_bridge/clients/agent_bridge.py
[py:create_app]: ../../agent_bridge/src/agent_bridge/app.py
[py:_make_lifespan]: ../../agent_bridge/src/agent_bridge/app.py
[py:build_runtime]: ../../agent_bridge/src/agent_bridge/assembly.py
[py:BridgeRuntime]: ../../agent_bridge/src/agent_bridge/assembly.py
[py:BridgeRuntime.close]: ../../agent_bridge/src/agent_bridge/assembly.py
[py:build_agent_runtime]: ../../agent_bridge/src/agent_bridge/agent_runtime_factory.py
[py:SessionManager.open_for_execution]: ../../agent/src/agent/sessions/manager.py
[py:test_runtime_starts_without_llm_credentials_for_local_control_plane]: ../../agent_bridge/tests/test_assembly.py
[py:test_quiesce_during_scheduled_recovery_keeps_due_work_for_next_start]: ../../agent_bridge/tests/test_assembly.py
[workspace]: ../../pyproject.toml
[py:workspace_diagram]: ../../scripts/check/architecture/workspace.py
[a]: ../../agent/pyproject.toml
[b]: ../../agent_bridge/pyproject.toml
[v]: ../../voice_bridge/pyproject.toml
[m]: ../../memory/pyproject.toml
[p]: ../../llm_providers/pyproject.toml
[c]: ../../runtime_config/pyproject.toml
[t]: ../../tools/pyproject.toml
[e]: ../../agent_eval/pyproject.toml
[r]: ../../memory_eval/pyproject.toml
[info]: ../../agent/src/agent/product_info/service.py
[social]: ../../agent/src/agent/tools/builtin/social_platforms/connectors/bilibili_auth.py
[eval]: ../../agent_eval/src/agent_eval/runner.py
[aux]: ../../tools/src/tools/pokemon/runner.py
[frontend]: topics/frontend-state.md
[protocol]: topics/bridge.md
[desktop]: topics/desktop-runtime.md
[im]: topics/im.md
[providers]: topics/providers.md
[startup]: topics/data-access-performance.md
[recovery]: recovery.md
[tools]: topics/tools-approvals.md
[dev]: topics/development.md
[build]: topics/packaging.md
[skills]: topics/skills.md
[evaluation]: topics/evaluation.md
[py:QQVoiceMessageResolver._transcribe_attachment]: ../../agent_bridge/src/agent_bridge/protocols/im/voice.py
