# 开发运行环境与验证证据

浏览器里的聊天页能发消息，桌面端仍可能连不上服务。开发时两者都能从 Vite 加载页面，但请求走不同的路径。排查时先确认**谁启动了服务、页面实际连到哪里、进程加载了哪份代码**。

## 同一份前端如何连接服务？

[Windows][setup-win] 和 [macOS、Linux][setup-sh] 的环境初始化脚本同步 Python 工作区并准备命令运行时。缺少合适的 Node 或 pnpm 时可以跳过前端依赖安装，因此初始化成功后，前端检查仍会单独核对依赖。

[`scripts/dev` 的 Windows 入口][dev-win]和 [macOS、Linux 入口][dev-sh]默认启动 Tauri，向子进程传递工作树、配置模式和语音模式。默认使用桌面配置和本地语音输入。[完整通话][voice]还依赖公网回调，本地转写成功只能证明语音输入路径可用。

| 入口 | 页面和服务由谁启动 | 前端怎样访问服务 |
| --- | --- | --- |
| 桌面开发 | [Tauri 开发配置][tauri]启动 Vite。桌面壳从工作树[启动 Python 模块][source] | WebView 向壳请求服务就绪，直连壳注入的本机地址 |
| 浏览器开发（`--web`） | 开发脚本编排 Vite、Bridge 和选用的语音服务。[单独的 web 入口][web]只启动 Vite | 浏览器跳过桌面就绪命令，开发服务器把 `/healthz`、`/v1`、`/ag-ui` 转给 Bridge，把 `/voice` 转给语音服务 |
| Windows 安装版 | 壳加载构建后的页面，由[服务主管][supervisor]启动已核验的冻结运行时 | 同样直连壳提供的本机地址。隔离安装使用自己的服务端口 |

[地址解析][addresses]同时约束 HTTP 和 WebSocket。桌面缺少配置身份、两个服务端口相同或地址格式非法时直接失败，防止隔离实例误接生产服务。[地址回归][address-tests]覆盖三种入口和隔离配置，[就绪回归][ready-tests]覆盖浏览器跳过、桌面并发请求合并与失败退避。服务启动后的生命周期见[桌面实例、窗口与本机服务][desktop]。

## 改了源码，窗口还在用哪一版？

[开发租约][py:RuntimeManager.acquire]由当前用户的开发脚本跨工作树共享。启动时在锁内核对原脚本的 PID 和启动身份、桌面实例归属及端口占用。普通启动遇到活跃租约、仍在运行的桌面实例、无法确认的桌面归属或已有监听者会停止。显式接管也保留未知监听者。

[状态查询][py:RuntimeManager.status]分别报告租约、桌面实例和实际监听者。租约中的端口是检查范围，可能包含未启用的服务。区分 [Vite 与热更新][vite]、两个本机服务和 [Windows 桌面调试端口][dev-win]。调试端口可改或关闭，不能只按默认端口判断实例归属。

租约记录工作树、分支、模式与启动时间。Vite 的热更新只覆盖前端，监听范围排除了 `src-tauri`。核对跨层变化时，还要逐一比对 Rust 壳、Bridge 和语音进程的启动时间与对应源码修改时间，或核对等价构建身份。页面已更新时，旧服务仍可能继续处理新请求。

切换工作树不会自动隔离数据。会话、记忆和 CLI 历史沿用[用户数据目录][py:user_data_dir]。桌面设置按安装配置的命名空间读取，[日志与实例归属][paths]也有各自的目录。测试只覆盖数据根时，按[配置来源与隔离范围][config]复核其余位置和实例归属。[开发日志][py:run_logged]按启动方式镜像前台输出，桌面模式看 `tauri.log.dev`，浏览器模式下由脚本启动的服务分别写入 `dev-bridge.log` 和 `dev-voice.log`。

## 调试操作会留下什么？

- 浏览器根页 [DevHub][hub]挂载时[探测 Bridge 健康状态][health]，提供桌宠页和对话页链接。`online` 只表示这次健康请求返回正常。多页构建包含该入口，桌面窗口配置直接指定各自的页面。
- [桌面观察入口][py:cmd_start]把启动交回开发脚本。Windows 可分别采集 WebView 内容和桌面合成画面。前者能核对页面渲染，窗口遮挡、透明与最终显示仍要看桌面画面。
- [Bridge 装配][py:create_app_with_runtime]只在开发模式注册[调试路由][dev-routes]。安装版服务启动时显式关闭该模式。`/dev/fire-source` 触发已注册且支持立即触发的事件源，返回成功只说明触发动作已执行。
- `/dev/mock-session-event` 把带标记的外部消息写入会话，缺少对应会话时可新建，不调度对话。[离线模拟][py:persist_offline]要求指定会话 ID，直接经存储和修订通知层追加。两种模拟都会改变历史。[端点测试][dev-tests]覆盖禁用时路由缺失、触发条件及在线模拟落盘。
- 记忆检查器单独读取[本机能力][capabilities]。调试构建默认启用，发行构建只认格式和版本有效的显式开启记录。该能力与 Bridge 开发路由各自判断。

## CLI 验证了哪条对话路径？

[`scripts/cli`][cli]进入 [tools.cli][py:main]。CLI 启动时加载 `.env`，桌面开发默认使用桌面配置，比较模型行为前需核对两边实际选择的配置。默认进程内模式自行装配会话管理、工具、审批和记忆。没有显式恢复时，首条消息才绑定新会话，随后直接消费对话事件流。记忆初始化失败时会提示并继续无记忆对话。

显式指定 `--bridge` 或通过 `AGENT_BRIDGE_URL` 提供地址时，CLI 探活和恢复最近会话只请求[普通目录的首条记录][py:BridgeClient.latest_session]。按 ID 前缀恢复需要[逐页核对歧义][py:BridgeClient.iter_sessions]，旧服务缺少分页接口时才读取旧列表。会话状态由服务维护，CLI 保留线程 ID 和本地命令历史。[流式客户端][py:BridgeClient.run]向 `/ag-ui/run` 发消息并解码 SSE。该路径可以观察流式回复，无法覆盖桌面启动时指定目标的提交与收件回查。这些行为由[收件路由][input]和[目标校验测试][input-tests]单独覆盖。

[工作区][workspace]包含 `tools` 开发包。仓库操作入口集中在 [scripts][scripts]，实验性工具及 `experiments` 下的独立原型不承担产品服务启动职责。`client` 当前只有[占位说明][client]。

## 检查结果能证明什么？

[检查入口][checks]默认基于主干、当前提交和工作树变化确定范围，覆盖暂存、未暂存、未跟踪及重命名前后的路径。[路径分类][py:stages_for_path]给出最低检查范围。跨层契约同时检查生产者和消费者，共享基础设施和未知路径选全部阶段。基线缺失或尚未集成时，受影响范围无法成立，详见[范围回归][check-tests]。

| 证据 | 覆盖范围 |
| --- | --- |
| `--plan` | [列出本机阶段、目标平台和最低制品验证等级][py:plan_for_checkout]。另按当前架构文档的显式引用[反查变更线索][py:architecture_impact]。命中和遗漏都要结合真实调用方判断，此命令不执行检查 |
| 实际执行检查入口 | 先[核验架构引用与导航][py:check_references]、[工作区依赖图][py:check_workspace]，再按[图表检查条件][guide]解析 Mermaid。纯文档变动可能没有产品阶段，检查通过不说明业务语义正确 |
| 本机产品阶段 | 后端覆盖 lint、类型与测试，前端覆盖 lint、测试与生产构建，[Rust 阶段][rust]覆盖格式、测试和 release 编译检查。各阶段只证明本次执行的平台与输入 |
| 专项冒烟 | 以记录中的数据来源、运行环境和实际请求为准。例如[通知冒烟][notification]的预检只核对配置、人格与记忆来源。单独授权的实跑使用记忆副本，限制请求次数并在仓库外保留私有输入证据。[脚本测试][notification-tests]核对默认拒绝请求、证据脱敏与保存失败时阻止发送 |

开发、Rust 检查和原生专项共用[构建存储][py:Storage.target]，默认在仓库外按用途、仓库和工作树分开目标目录。[开发构建][py:run_cargo]先检查空间、预留容量并保护目标，再把本次存储操作绑定到运行租约。停止时只有核实已记录的进程树退出，才对绑定的操作完成清理确认。仍有子进程存活时保留未确认状态。相关反例见[租约回归][lease-tests]与[构建存储回归][storage-tests]。

构建缓存回收与制品验证独立。源码阶段通过后，冻结加载、安装及升级仍需按实际风险核对[候选与安装验证证据][packaging]。

[setup-win]: ../../../scripts/setup/run.ps1
[setup-sh]: ../../../scripts/setup/run.sh
[dev-win]: ../../../scripts/dev/run.ps1
[dev-sh]: ../../../scripts/dev/run.sh
[tauri]: ../../../frontend/src-tauri/tauri.conf.json
[source]: ../../../frontend/src-tauri/src/runtime_services/source.rs
[web]: ../../../scripts/frontend/web.ps1
[supervisor]: ../../../frontend/src-tauri/src/runtime_services/supervisor.rs
[addresses]: ../../../frontend/src/constants/index.ts
[address-tests]: ../../../frontend/src/constants/index.test.ts
[ready-tests]: ../../../frontend/src/services/runtime.test.ts
[desktop]: desktop-runtime.md
[py:RuntimeManager.acquire]: ../../../scripts/dev/runtime_guard.py
[py:RuntimeManager.status]: ../../../scripts/dev/runtime_guard.py
[vite]: ../../../frontend/vite.config.ts
[py:user_data_dir]: ../../../agent/src/agent/paths.py
[paths]: ../../../frontend/src-tauri/src/paths.rs
[py:run_logged]: ../../../scripts/dev/foreground_log.py
[hub]: ../../../frontend/src/pages/devhub/App.tsx
[health]: ../../../frontend/src/services/health.ts
[py:cmd_start]: ../../../scripts/desktop-visual/run.py
[py:create_app_with_runtime]: ../../../agent_bridge/src/agent_bridge/app.py
[dev-routes]: ../../../agent_bridge/src/agent_bridge/dev/fire_source.py
[py:persist_offline]: ../../../scripts/dev-session-mock/run.py
[dev-tests]: ../../../agent_bridge/tests/test_dev_endpoint.py
[capabilities]: ../../../frontend/src-tauri/src/owner_capabilities.rs
[cli]: ../../../scripts/cli/run.sh
[py:main]: ../../../tools/src/tools/cli/__main__.py
[py:BridgeClient.run]: ../../../tools/src/tools/cli/bridge_client.py
[py:BridgeClient.latest_session]: ../../../tools/src/tools/cli/bridge_client.py
[py:BridgeClient.iter_sessions]: ../../../tools/src/tools/cli/bridge_client.py
[input]: ../../../agent_bridge/src/agent_bridge/protocols/ag_ui/routes.py
[input-tests]: ../../../agent_bridge/tests/test_startup_input_target.py
[workspace]: ../../../pyproject.toml
[scripts]: ../../../scripts/README.md
[client]: ../../../client/README.md
[checks]: ../../../scripts/check/run.py
[py:stages_for_path]: ../../../scripts/check/impact.py
[py:plan_for_checkout]: ../../../scripts/check/platform_plan.py
[py:check_references]: ../../../scripts/check/architecture/references.py
[py:check_workspace]: ../../../scripts/check/architecture/workspace.py
[py:architecture_impact]: ../../../scripts/check/architecture/impact.py
[guide]: ../README.md
[check-tests]: ../../../scripts/check/test_impact.py
[rust]: ../../../scripts/rust-check/run.py
[notification]: ../../../scripts/notification-smoke/run.py
[notification-tests]: ../../../scripts/check/test_notification_smoke.py
[py:Storage.target]: ../../../scripts/_lib/build_storage/store.py
[py:run_cargo]: ../../../scripts/_lib/build_storage/execution.py
[lease-tests]: ../../../tools/tests/test_dev_runtime_guard.py
[storage-tests]: ../../../scripts/build-storage/test_storage.py
[packaging]: packaging.md
[voice]: voice.md
[config]: configuration.md
