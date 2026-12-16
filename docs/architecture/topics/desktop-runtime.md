# 桌面实例、窗口与本机服务

桌面壳可以先显示桌宠、接收托盘操作，此时 Bridge 可能还在等待安装文件校验。判断“启动到了哪一步”，先区分三个问题。哪个进程拥有桌面？它托管的服务是否开始接收工作？当前窗口是否已核对会话和运行状态？前两个问题由 Rust 壳与服务的生命周期接口回答，第三个问题见[前端状态][frontend]和[启动时发送][cost]。

## 再点一次应用，会打开哪个实例？

[可执行入口][main]先分流工作区恢复、设置助手命令和内部崩溃处理模式。常规启动进入[桌面壳][shell]，在普通日志插件可用前开始记录启动尝试。先核对[实例身份][identity]中的构建类型、内嵌安装配置、Tauri 标识和实例域。发行构建还要求内嵌构建身份。开发版与生产版共用一个实例域，安装冒烟版使用独立实例域。

[启动锁][gate]只串行化归属判定和登记。Windows 用命名互斥量，其他平台用文件独占锁。已有记录还要核对 PID 和进程启动身份。

| 检查结果 | 启动方如何处理 |
| --- | --- |
| 没有记录，或确认原进程已退出、PID 被复用 | 新壳先建立单实例通信，再在 `setup` 中发布自己的归属记录并释放启动锁 |
| 同类实例仍在运行 | 释放启动锁，交给单实例插件转发。原壳优先处理设置助手命令，普通手动启动打开聊天，重复的 `--autostart` 不抢焦点 |
| 生产版与开发版冲突，记录损坏，或无法核实进程身份 | 拒绝本次启动并记录原因，保留原实例 |

开发脚本另有[运行租约][lease]。多个工作树不会因此获得多个桌面实例域。排查“当前进程是否已加载这次修改”时，按[开发实例与源码核对方法][development]定位各个进程。

## 窗口出现后，本机服务还等什么？

下图表示[桌面壳][shell]的自动启动路径。窗口初始化与服务准备可以重叠，WebView 发起的显式启动也会进入同一个[服务管理器][supervisor]。

```mermaid
flowchart TD
    Owner["取得实例归属"] --> Verify["后台查找并校验运行环境"]
    Owner --> Setup["创建窗口和托盘并接入推送"]
    Verify -->|成功| Recover["检查并恢复未完成的迁移"]
    Verify -->|失败| Unavailable["不可用，等待显式重试"]
    Recover -->|失败| Blocked["阻止普通启动"]
    Recover -->|无需回滚| Assets["异步准备桌宠资源"]
    Recover -.->|需要回滚| Restore["恢复原资产，启动仅管理模式的 Bridge"]
    Restore --> Rebuild["重建索引并恢复 IM 凭据与状态"]
    Rebuild -->|停止管理实例并写入回滚终态| Restored["恢复结束"]
    Restored --> Assets
    Restored --> Bridge["进入常规 Bridge 启动路径"]
    Recover -->|无需回滚| Bridge
    Bridge --> Defaults["恢复默认模型并判断是否打开助手"]
    Bridge -->|语音模式未关闭| Voice["尝试启动 Voice"]
```

**迁移管理实例只处理内部请求。** [中断恢复][restore-coordinator]期间，主管核对的是 `maintenance` 和 `accepting=false`，不会向窗口发布常规服务就绪。恢复失败仍阻止普通启动。哪些写入受保护，见[迁移日志与阶段][migration]。

[运行环境查找][discovery]让并发调用方共享一次校验及失败结果。显式启动或重启可触发重新校验，退出会唤醒等待者并拒绝迟到的结果。[迁移][migration]独占服务启停，普通启动和重启还会核实迁移日志已收尾。

Bridge 启动尝试返回后，壳安排[默认模型恢复][defaults]，再按配置决定是否启动 Voice。两个服务有独立的状态。能否[自动打开设置助手][assistant]还取决于[本次启动与设置状态][config]。

| 从哪里启动 | 谁提供服务 |
| --- | --- |
| Tauri 开发版 | 壳按[源码启动策略][source]从开发脚本传入的仓库根启动 `agent_bridge` 和 `voice_bridge`，使用本机 uv。缺少有效工作树时无法按该路径启动 |
| Windows 安装版 | 依据[当前生效的安装记录和清单][install]核对版本目录、构建身份及文件完整性，使用该目录内的冻结运行时和配套资源。派生进程前再次核对激活记录，旧校验结果不能用于已切换的[安装版本][package] |
| 浏览器开发模式 | [开发脚本][dev]负责服务，[前端就绪入口][ready]跳过桌面命令。这个模式无法验证原生窗口、实例互斥或进程托管 |

[本机地址][endpoints]由内嵌配置提供，在每个 WebView 加载应用模块前与设置一起注入。端口被其他进程占用时，服务管理器报告 `port_conflict`，不会接管已有监听者。同一服务的启动和停止操作共用一把互斥锁。

Windows 先挂起子进程，绑定服务专属 Job Object，安装版还要绑定外层 Job Object，成功后才恢复执行。Unix 创建独立进程组。[进程树管理][process]覆盖启动器派生的后代，启动器退出后仍可能有 Python 进程持有文件锁。

## 怎样判断现在可以发送？

| 看到的信号 | 这一步能确认什么 |
| --- | --- |
| 窗口显示或导航完成 | 窗口能接收交互。聊天窗口可在服务就绪前显示一条等待中的文字 |
| 服务启动时的 `readiness` 返回 `ready` | 服务管理器用启动子进程时生成的令牌[核验身份和接收状态][lifecycle]。[Bridge][py:BridgeLifecycleController.readiness]须允许接收，实例 ID 非空，启动代次与主管记录一致。[Voice][py:VoiceLifecycleController.readiness]检查尚未进入停收阶段。安装版另核对服务名、构建 ID、安装配置 ID 和构建身份摘要 |
| 前端[连接状态][connection]为在线 | 最近一次健康检查成功。当前运行实例、目标会话、模型和输入准备还要分别核对，提交后的结果见[收件与恢复][persistence] |

启动时进程树提前退出、身份不符、等待超时分别记录失败原因。身份不符或超时会尝试清理本次进程树。无法确认清理完成时保留所有权，拒绝直接启动替代进程。[服务快照][snapshot]中的 `generation` 随启动或停收操作递增，`operationId` 标识该操作。它们与 Bridge 实例 ID、会话 ID 各有用途。

[前端就绪入口][ready]在当前 WebView 内按服务复用启动请求和成功结果，失败后有重试间隔，受控重启前清除对应缓存。已有 `ready` 快照也可直接返回。判断故障发生后的实时可用性，还要检查实际请求。[启动等待界面][waiting]先订阅 `runtime-service://changed` 再读快照，期间收到的新事件优先，避免旧快照盖过刚发生的失败。

## 托盘、桌宠和通知如何打开正确的页面？

[窗口配置][windows]里的 `chat`、`voice-call`、`pet`、`bubble` 最初隐藏。桌宠和气泡各自管理[覆盖范围与显隐][pet]。聊天、设置、IM 连接、定时任务、待办和记忆检查共用 `chat`，记忆检查另受本机能力开关限制。

- [原生导航][shell]在内存中只保留最新目标和参数，安排主线程恢复窗口，再发出 `workspace://navigate`。[工作区监听][navigation]先订阅再取走待处理目标，按递增的 `requestId` 排除重复和迟到的请求。
- 语音窗可以单独打开。带启动参数时，壳先保存一份待取请求，由[语音窗口][voice-ui]单独取走。仅显示窗口不会创建新的启动参数。
- 显示、解除最小化和聚焦是独立动作。macOS 在保持 Accessory 模式时还会激活应用。[窗口位置管理][placement]为聊天、语音和开发调试窗保存尺寸、位置和最大化状态。旧位置离屏时优先在光标所在屏居中，再回退到主屏。关闭这些窗口会保存位置并隐藏，托盘和服务继续运行。

## 为什么重启可能被拒绝，而退出会结束服务？

[受控重启][control]先停旧服务，成功后再启动。服务管理器用该服务的令牌请求 `/internal/lifecycle/shutdown`。两种服务对在途工作的处理不同。

- [Bridge 停机][py:BridgeLifecycleController.shutdown]调用[调度器排空][py:RunScheduler.drain]，停止接收、取消排队任务，给正在执行的任务留出完成时间，再请求协作取消。仍有任务超时则返回 409。此前的停收和取消已经生效。
- [Voice 停机][py:VoiceLifecycleController.quiesce]遇到待接通或进行中的通话会先返回 409。[通话][voice]需要公网回调时，服务管理器在确认用户同意后另行管理隧道进程。创建隧道失败时会尝试恢复本地语音。

**重启失败后，原服务何时还能用？** 先看[本次停收目的和回执][lifecycle]。原进程存活只能证明它还没退出。

| 情况 | 主管如何处理 |
| --- | --- |
| 原本就绪的 Bridge 因配置变更重启，明确返回 `409 drain_timeout` | [恢复接收][py:BridgeLifecycleController.resume]只允许同一所有者、原 Bridge 实例、原启动代次和本次停收操作使用一次。工作线程仍须可用，出现新的停收、退出或迁移便失去资格。原取消请求和未结束工作占用继续有效，[其他会话可用剩余名额][py:test_config_timeout_resumes_same_instance_and_other_session_can_actually_run]。 |
| Voice 明确报告仍有通话 | 核实阻塞通话和实际就绪状态。Voice 在停收前拒绝重启，无需请求恢复接收。 |
| 通信失败、响应含义不明或实例身份不符 | 保留原进程归属，标记 `blocked` 并记录错误。Bridge 恢复结果不明时，主管可用更新的操作代次请求停收，防止迟到的恢复生效。停收也未确认时，须保留这项不确定性。 |

前两种情况都要重新查询就绪状态，核实原服务仍接收工作后才能把快照恢复为 `ready`。`lastError` 保留重启受阻的原因。[凭据操作][credentials]仍显示已保存、尚未应用，需重试应用。普通停止、退出和迁移[没有恢复接收的权限][py:test_other_shutdown_purposes_or_legacy_owner_cannot_reopen]。

服务接受停机后，主管等待进程树退出，超时才强制清理。托盘“退出”走[应用退出处理][shell]，取消启动、释放电源请求，优先发起 Bridge 限时排空。即使排空失败，[主管][supervisor]仍会清理自有进程树和隧道，最后只移除仍属于自己的实例记录。

## 自启与后台在线分别由谁控制？

[开机自启][autostart]仅向 Windows 非调试构建的主工作区开放。启用时规范化当前用户的启动命令并附带 `--autostart`，写完回读系统状态。命令规范化失败时尝试撤销。其他平台或调试构建返回不支持。

[电源管理器][power]定期读取 [Bridge 的后台需求][py:BridgeLifecycleController.background_demand]，恢复运行时也会刷新。排队或执行中的任务、IM 期望在线都可构成需求。读取失败会报告不可用并按空需求处理。默认跟随系统。存在需求时，[电源策略][policy]可选只在确认接电时或不论供电方式都申请阻止系统空闲睡眠。需求消失时释放请求。[平台适配][platform]覆盖 Windows 和 macOS，其他平台报告不支持。实际申请结果看快照中的 `inhibitorState` 与 `lastError`。

## 从哪里验证交接？

| 场景 | 对照入口 |
| --- | --- |
| 同时启动、旧进程退出和重复激活 | [启动锁并发测试][gate]、[归属判定测试][identity]、[手动与自启分流测试][shell] |
| 校验被取消、安装身份变化、服务重启 | [共享校验][discovery]、[服务状态与身份校验][supervisor]、[进程树退出和锁释放][process]、[前端启动请求复用][ready-test] |
| 退出和重启时存在工作 | [Bridge 停收及排空][bridge-test]、[主管恢复核验与退出交错][lifecycle-tests]、[通话阻止停机][voice-test]、[电源请求获取与释放][power] |
| 窗口未挂载、已隐藏或处于最小化 | [导航乱序测试][navigation-test]、[窗口位置测试][placement]。原生焦点、托盘和系统睡眠行为还要在目标平台核对 |

[frontend]: frontend-state.md
[cost]: data-access-performance.md
[main]: ../../../frontend/src-tauri/src/main.rs
[shell]: ../../../frontend/src-tauri/src/lib.rs
[identity]: ../../../frontend/src-tauri/src/desktop_instance.rs
[gate]: ../../../frontend/src-tauri/src/startup_instance_gate.rs
[lease]: ../../../scripts/dev/runtime_guard.py
[supervisor]: ../../../frontend/src-tauri/src/runtime_services/supervisor.rs
[lifecycle]: ../../../frontend/src-tauri/src/runtime_services/supervisor/lifecycle.rs
[lifecycle-tests]: ../../../frontend/src-tauri/src/runtime_services/supervisor/lifecycle_tests.rs
[credentials]: ../../../frontend/src-tauri/src/runtime_credentials/mod.rs
[discovery]: ../../../frontend/src-tauri/src/runtime_services/discovery.rs
[migration]: migration.md
[assistant]: ../../../frontend/src-tauri/src/onboarding/window.rs
[defaults]: ../../../frontend/src-tauri/src/onboarding/defaults.rs
[source]: ../../../frontend/src-tauri/src/runtime_services/source.rs
[install]: ../../../frontend/src-tauri/src/install_contract.rs
[package]: packaging.md
[dev]: ../../../scripts/README.md
[ready]: ../../../frontend/src/services/runtime.ts
[endpoints]: ../../../frontend/src-tauri/src/runtime_services/endpoints.rs
[process]: ../../../frontend/src-tauri/src/runtime_services/process.rs
[py:BridgeLifecycleController.readiness]: ../../../agent_bridge/src/agent_bridge/lifecycle.py
[py:VoiceLifecycleController.readiness]: ../../../voice_bridge/src/voice_bridge/lifecycle.py
[connection]: ../../../frontend/src/stores/connection.ts
[persistence]: session-persistence.md
[snapshot]: ../../../frontend/src-tauri/src/runtime_services/model.rs
[waiting]: ../../../frontend/src/pages/chat/components/StartupTextStatus.tsx
[windows]: ../../../frontend/src-tauri/tauri.conf.json
[pet]: pet.md
[navigation]: ../../../frontend/src/lib/workspace/navigation.ts
[voice-ui]: ../../../frontend/src/stores/voice.ts
[voice]: voice.md
[placement]: ../../../frontend/src-tauri/src/window_placement.rs
[control]: ../../../frontend/src-tauri/src/runtime_services/mod.rs
[py:BridgeLifecycleController.shutdown]: ../../../agent_bridge/src/agent_bridge/lifecycle.py
[py:BridgeLifecycleController.resume]: ../../../agent_bridge/src/agent_bridge/lifecycle.py
[py:test_config_timeout_resumes_same_instance_and_other_session_can_actually_run]: ../../../agent_bridge/tests/test_lifecycle.py
[py:test_other_shutdown_purposes_or_legacy_owner_cannot_reopen]: ../../../agent_bridge/tests/test_lifecycle.py
[py:RunScheduler.drain]: ../../../agent/src/agent/runtime/scheduler.py
[py:VoiceLifecycleController.quiesce]: ../../../voice_bridge/src/voice_bridge/lifecycle.py
[autostart]: ../../../frontend/src-tauri/src/autostart.rs
[power]: ../../../frontend/src-tauri/src/power_policy/manager.rs
[py:BridgeLifecycleController.background_demand]: ../../../agent_bridge/src/agent_bridge/lifecycle.py
[policy]: ../../../frontend/src-tauri/src/power_policy/evaluator.rs
[platform]: ../../../frontend/src-tauri/src/power_policy/platform/mod.rs
[ready-test]: ../../../frontend/src/services/runtime.test.ts
[bridge-test]: ../../../agent_bridge/tests/test_lifecycle.py
[voice-test]: ../../../voice_bridge/tests/unit/test_voice_lifecycle.py
[navigation-test]: ../../../frontend/src/lib/workspace/navigation.test.ts
[restore-coordinator]: ../../../frontend/src-tauri/src/data_migration/coordinator.rs
[development]: development.md
[config]: configuration.md
