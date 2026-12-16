# 198 · 实施与验收

## 总体状态

COMPLETED

2026-12-16，基线 `85470dbe5d3d9c2eb3c400e91f89a2775ed3c2b9`，分支 `feature/198-harness-execution-reliability`。第一轮按[近 30 天现场证据](evidence-index.md)和当时获准的方案实施。第二轮实现及 Windows 验证完成。2026-12-16 用户确认 X 验收通过，同意合入主干并推送。平台限制与未验证项见下文。

## 第二轮 · 实施与复验

用户确认取消工作区容量管控及专用恢复，加入大型工作区清理。见[需求修订](requirement.md)和[技术方案](design.md)。保留第一轮实现和证据。2026-12-16 获准实施。

- [x] 复核 M3、M4 与 AC-01、02、06、07。原用量拒绝、提示修复及改换目录的通过结果只能证明旧行为。
- [x] 在隔离夹具的原 QQ 默认工作目录保持历史子目录拒读，验证原地核实、按需续行、重复入站与次日调度。
- [x] 补 AC-08 历史增长、实际写入失败和独立限制，AC-09 大型工作区清理及中断保护。
- [x] 复核 AC-03 至 05 涉及的旧占用、异常准备、退出和恢复，按实际影响更新回归和现行说明。

## 第二轮实施日志

| 日期 | 变更与复验 | 边界 |
|---|---|---|
| 2026-12-16 | 原 QQ 隔离链在改前 3 项均未启动查询。改后模拟传输和真实 Windows 宿主分别通过 3 项。原地核实、另有明确授权的独立目录和拒绝审批分别对照。 | 20 个拒读位置由宿主故障注入，实际核实工作目录及副作用。QQ、模型、设备与游戏为替身。 |
| 2026-12-16 | 命令入口、工作区绑定、占用和发布保护移除计量。命令与工作区组合 211 项通过。增长专项及工作区准入 3 项通过。 | 独立写入进程并发时，2,000、10,000、50,000 个历史文件下各两次命令，受测 Python 进程枚举工作区目录均为 0。另测 11 × 96 MiB 和单文件 100 MiB 加 1 字节。 |
| 2026-12-16 | Windows 已就绪受限身份在临时目录执行原生安全验证，硬链接、重解析点、替换、权限传播、拒绝访问 5 项通过。 | 验证维护程序对固定对象的保护，不能外推任意命令所有文件访问。未提权或初始化沙箱。 |
| 2026-12-16 | 关闭新计量恢复、旧提醒和提权。通知与 Bridge 151 项、相邻投递 72 项、桌面组件 103 项、原生恢复 28 项通过。 | 旧请求仅核实原操作。原生测试的默认临时目录未满足权限前提，使用工作树父目录作为进程级临时目录后通过。 |
| 2026-12-16 | Windows 受限身份建立真实拒读历史目录，原目录沙箱与宿主、独立会话、读取附件副本、创建新产物、下一命令共 6 次业务启动各一次。 | 原根和新目录均证实拒读，重开仍能使用，清理完成、原件保留。维护 worker 独立实测通过。见下方报告。 |
| 2026-12-16 | 大目录实际验证，4,098 个文件在第一项删除后中断，重开核实，用户确认一次续清完成。 | 同级组按最多 64 项记录待删身份，兼容对照中旧版保留未决而不续删，其他会话可用。慢磁盘、过深目录及真实权限恢复仍受独立保护。 |
| 2026-12-16 | 同一文件获批前后新增硬链接的只读授权反例先失败，补准入和派发前链接数核验后读写 4 项通过。 | 另验图片、附件和文件读写组合 123 通过、1 跳过。磁盘满注入覆盖写入、同步和替换，未填满真实磁盘。 |
| 2026-12-16 | Windows 前端 210 个文件 1,833 项通过并构建成功，Rust 461 通过、3 忽略，release 检查通过。 | 构建体积、CSS 和未使用代码警告仍在。 |

### 第二轮验收证据

| 条件 | 本轮核对 |
|---|---|
| AC-01、06 原目录可用与安全续行 | [定时与 QQ 重放](../../../agent_bridge/tests/test_scheduled_command_qq_recovery.py)沿用下方真实宿主运行方式。首轮中断后，原默认目录中保留拒读历史，核实忙时不接管，外部释放并再次获准后仅做 A 剩余步骤和 B。重复入站没有重跑，次日两份新结果均可核对。另验[工作区与授权](../../../agent/tests/test_workspace_command_integration.py)及[截图路径](../../../agent/tests/test_screenshot_output_identity.py)。 |
| AC-02 旧记录与权限 | [旧耗尽](../../../agent/tests/test_workspace_exhausted_recheck.py)、[旧普通维护](../../../agent/tests/test_workspace_count_reconciliation.py)、[旧管理员维护](../../../agent/tests/test_workspace_admin_recovery.py)与[旧路由](../../../agent_bridge/tests/test_workspace_recovery_routes.py)覆盖历史可读、拒绝新计量恢复和原占用继续核对。实际对象的读、删维护独立验证。 |
| AC-03 至 05 准备、独立收尾与失联 | 复核第一轮所列状态重开、执行器隔离、容量、迟到回执和发布竞态。最终原生宿主探针 8 项通过，各自 Job 剩余进程为 0。另一命令留有后代时，12 个正常命令结清，目标超时 2,140 ms 返回，实际占用保留 1 条。对照为 2,109 ms、0 条。单轮观察不作为延迟保证。 |
| AC-07 诊断 | [命令运行说明](../../architecture/topics/command-runtime.md)、[工作区说明](../../architecture/topics/session-workspace.md)和消费者已同步。历史错误保留原因，旧计量恢复不再提供操作。桌面分层验证见 E-019。 |
| AC-08 增长与失败 | [并发增长](../../../agent/tests/workspace_scan_stress.py)按文件名显式运行，计数限本进程 os.scandir。[重开](../../../agent/tests/test_session_workspace_admission.py)和[附件发布](../../../agent/tests/test_session_files.py)核对历史拒读、临时写入、同步、替换失败与既有文件身份。保留图片、附件、命令输出及受管环境的独立限制。 |
| AC-09 可继续清理 | [健康目录](../../../agent/tests/test_session_workspace_cleanup.py)中共 4,097 个文件，含目录累计处理 4,100 项。[中断和重开](../../../agent/tests/test_workspace_cleanup_batches.py)在 4,098 个文件中删第一项后中断，两次核对都保留其余 4,097 个文件，显式继续后才完成，历史累计删除数保持未知。改名、替换、同名会话及回执异常各有拒绝对照。 |

### 第二轮桌面验证

用户授权正常退出安装版。隔离数据、WebView、日志和模型，关闭真实 IM。在本分支的 Windows Tauri dev 中核实 chat.html，1472 × 896 CSS 像素。用 CDP 观察 WebView2 DOM、交互、网络和截图。

- 历史命令卡用内存中的旧失败记录。显示当时的未启动原因，无计量修复或提权按钮。
- 设置页点击刷新、重新核对占用，真实 Bridge 的 GET 与 POST 均返回 200。
- 仅模拟清理目录响应。点击继续清理，确认框和两个按钮均可见且命中正常，点取消后没有删除请求，恢复真实查询。此项只验证交互，清理结果由上述真实临时目录验证。

验后停止本次隔离实例，核实开发租约与端口已释放，共享设置摘要前后一致。恢复原安装版 0.4.6（62ab4148），核实 production 归属以及 18800、18900 两个服务就绪。安装版未包含 X。

### 第二轮原生证据

运行 `scripts/command-runtime/run.ps1 workspace-probe --case <safety|reliability|production> --report <新文件>`。三个报告及各自源码归档保留在本机临时目录。使用已初始化的受限身份与隔离文件，未初始化、未提权、未操作生产工作区。首份用于改前安全对照，另两份用于改后复验。报告各自绑定当时的源码。

| 报告 | SHA-256 |
|---|---|
| `af198-safety-12fdc0e53aff49ae87398ecca0ae0783.json` | `5416ce517bc5a290a1d53249463901d8f49dfe79915990b4d5054a99a64bba6e` |
| `af198-reliability-1797418901713.json` | `045f637f2147d1c59ed476d4a97b1caf6bbbba757157c907a8f65db8fbf30ff7` |
| `af198-worker-1797419045143.json` | `046f602308a4dffed68df03006b7d3d5c91987ee615c3114ef6f988b44a8727f` |

最终宿主执行 `scripts/command-runtime/run.ps1 host-lifecycle-probe --report <新文件>`，报告 `af198-host-final-1797420051753.json`，SHA-256 为 `f365a03113553bcad8dd5313a0a5dd8a49497064977aebdfe9cc2ea32483ed38`。

### 第二轮平台和冻结验证

Windows 11 x64，基线与当前提交均为 `85470dbe5d3d9c2eb3c400e91f89a2775ed3c2b9`，含本地未提交实现。以 `scripts/check/run.ps1 --plan --base origin/main --affected-platform windows --affected-platform macos` 核对范围，分别执行 backend、frontend、rust。架构引用、导航、工作区与图表检查通过。前端与 Rust 结果见第二轮实施日志。

- 后端以进程级回环地址配置 `NO_PROXY=127.0.0.1,localhost` 并使用本地模型费用表。原环境中 IPv6 的 NO_PROXY 条目导致模拟图片测试的 HTTP 客户端构造失败，调整后相应用例通过。未修改系统配置。
- 前两轮完整检查各有 6,347 通过、12 跳过、1 失败。一次在 `test_session_rollout.py` 等待假工具启动 1 秒超时，模块单跑 65 项和下一次完整检查中的该项通过。另一次在 `test_social_auth_e2e.py` 模拟 QQ 授权后 3 秒仍为 continuing，运行日志在 3,175 ms 记下 completed。两次当时有其他构建活动，不能据此确定原因。没有修改断言或放宽等待。
- 冻结编译结束后，单独执行 `scripts/check/run.ps1 --stage backend --tb=short` 成功。1,430 项格式检查、lint、1,138 个源文件类型检查通过，测试 6,348 通过、12 跳过、23 警告。上述两项和三项定时至 QQ 联合场景均在同一轮通过。保留第三方 bilibili_api 在解释器退出时事件循环已关闭的警告。

冻结入口和维护程序的自检有改动，源码测试无法验证受限身份能否实际执行冻结后的程序，旧候选也不包含这次改动。installer-contract 要求 `package-sensitive`。一次 `runtime-verify --local-test --verification-level package-sensitive` 通过。固定公开指南 r146 的 `e011645dc53d0ede6a413e1943f6400cde84b49e`，仅在临时构建目录应用。未更改内置快照、产品版本或安装版。

| 项目 | 本机证据 |
|---|---|
| 冻结候选 | 0.4.6，`20261216T113817Z-85470dbe5d3d-ce18ca9b`。源码树 SHA-256 为 `bc579ecc786581e8e86f4f756fa3cdbb057d0307e8b034ce2d96a1938e507667`。 |
| 归档 | `%LOCALAPPDATA%/agent-friend/build-control/reports/4aa1f81a61648489128b75ae/9e0db2161aaaf6046c5cd7ab-39d4e7131d174996b3d7ea4c23f39007.json`，SHA-256 为 `7a70fe5594a2823e4f9dad25fc0cff6cf22466315520a1129f58714dbc283e62`。doctor、冻结 Bridge 和语音服务检查通过。 |
| 工作区专项 | `%LOCALAPPDATA%/agent-friend/packaging/work/4aa1f81a6164/78a3532435a0/host-runs/0c35dd863a2044ad84c3efd22072fd3a/output.log`，SHA-256 为 `ffc413cd8767af3abc0e89071c58c2056cb4c19bf72b1e23f9728ecf4f2781f7`。受限身份创建私有文件，重开后选中内容可读，未选中内容拒读。私有目录仅因后续清理取得枚举权限，清理完成 5 项，读、枚举、删除三个进程均已结清。 |

#### 验证边界与交接

- 旧版实际拒读目录已由用户授权单独备份移出。未对该目录改权限或再做迁回实验。新实现不再依赖迁出，直接使用该目录中的文件仍需真实权限。通用宿主命令按获准权限执行，不能推断其全部文件访问。极深目录、慢磁盘、真实拒读、占用未明仍可能需要后续核对或续清。
- 未运行 macOS 实机、真实 QQ 网络与游戏、计费模型、真实提权、物理断电或产品安装升级。macOS 应通过 `scripts/test/run.sh` 复核上述命令、工作区、附件及联合场景，特别是目录描述符保护、进程收尾和占用。Windows 本次无需安装矩阵，未构建安装器。仍有第三方退出清理、前端构建、原生未用代码和冻结收集警告。
- 公开指南需在获准合入并推送主干时复核。涉及 `using-agent-friend.md` 中旧配额、`troubleshooting.md` 的计量恢复、`data-and-privacy.md` 及 `settings-reference.md` 的权限、占用和清理说明。当前未修改或发布公开指南。

## 第一轮任务与验证记录

- [x] M0 对照近一个月的现场和当前代码，固定可重复的失败及健康对照。
- [x] M1 按原命令证据释放工作区与环境，验证取消及未知结果。
- [x] M2 隔离未决命令，验证执行器复用、容量和退出。
- [x] M3 验证工作区、状态恢复及兼容路径，修复确认的缺口。
- [x] M4 复核调用方、当前架构和整体验收证据。

### 第一轮 AC 验证

| 条件 | 当前状态 |
|---|---|
| AC-01 隔离与保护 | [命令与工作区](../../../agent/tests/test_workspace_command_integration.py)、[联合场景](../../../agent_bridge/tests/test_scheduled_command_qq_recovery.py)覆盖目录拒读、授权前拒绝、授权后换根、独立任务目录和全局占用。E-008 记录移出旧依赖前的历史现场，后续处置见实现日志。 |
| AC-02 耗尽后恢复 | [普通恢复已耗尽](../../../agent/tests/test_workspace_exhausted_recheck.py)覆盖旧回执、外部权限变化、超限、重新合规、管理员资格正反例及重复请求。E-006 的大回执在既有实现已通过。没有改变重试次数，没有真实提权。 |
| AC-03 兼容与准备 | [状态重开](../../../agent/tests/test_workspace_state_reopen.py)和[托管环境](../../../agent/tests/test_managed_command_environment.py)覆盖同源重新打开、损坏与替换保护、并发恢复、取消、未确认派发。见 E-005、E-011。 |
| AC-04 独立收尾 | [执行器隔离](../../../agent/tests/test_command_executor_isolation.py)、[容量与来源](../../../agent/tests/test_command_executor_capacity.py)及[原生探针](../../../scripts/command-runtime/lifecycle_probe/host.py)覆盖真实宿主后代、模拟沙箱、未决请求及错误来源。见 E-009、E-010、E-013。 |
| AC-05 失联与重开 | [发布与重试竞态](../../../agent/tests/test_command_executor_races.py)、[沙箱迟到回执](../../../agent/tests/test_sandbox_recovery_chain.py)、[生命周期日志](../../../agent/tests/test_command_lifecycle_store.py)及宿主失联探针分别核对已发生的结果、未确认占用和重开证据。 |
| AC-06 执行核对与安全重试 | [联合场景](../../../agent_bridge/tests/test_scheduled_command_qq_recovery.py)和[原进程控制](../../../agent/tests/test_command_runtime.py)核对原句柄归属、授权及实际副作用。两种路径都验证重复入站不会自动重跑。见 E-012。 |
| AC-07 可诊断性 | [维护目录](../../../agent_bridge/tests/test_workspace_maintenance_routes.py)限定只返回已知原因和固定建议。[维护面板](../../../frontend/src/pages/settings/permissions/WorkspaceMaintenancePanel.test.ts)和[命令卡片](../../../frontend/src/pages/chat/components/ToolCard.test.ts)分别验证原因、记录时的未知状态及原进程后续结清。保留旧记录，未新增控制权限。 |

## 实现日志

| 日期 | 内容 | 证据 |
|---|---|---|
| 2026-12-16 | 确认移除设备互斥与专用业务接入，按月度样本准备失败回归。 | E-001 至 E-006 |
| 2026-12-16 | Windows 按命令独占执行器及 Job，宿主和沙箱各限 8 个，优先复用一个空闲连接。只有原派发的完成证据能解除登记后的环境和工作区保护。 | E-007、E-009、E-010、E-013 |
| 2026-12-16 | 初始打开和启动核对遵循同一短锁恢复条件。只在维护目录提供受限错误分类。保留原审批和工具协议。 | E-008、E-011 |
| 2026-12-16 | 更新[命令运行](../../architecture/topics/command-runtime.md)和[会话工作区](../../architecture/topics/session-workspace.md)现行说明。桌面卡片区分资源与退出，维护面板保留详细提示。 | E-009、E-012 |
| 2026-12-16 | 执行器退出由按连接遍历历史改为一次集中核对。清理暂时失败后，下一次满额申请可重查空闲连接，不能释放未结命令。 | E-013、E-014 |
| 2026-12-16 | 经用户授权，同盘备份移出旧依赖，原 QQ 根复查合规。未改权限或重置记录。 | E-008 是处置前观察。人工移出不能证明程序在持续拒读时可工作。 |
| 2026-12-16 | 第二轮需求确认，技术方案回到待确认。 | 见上方第二轮复核范围。下列运行结果均属第一轮。 |

## 第一轮联合场景复验

默认回归通过项目测试入口运行 `agent_bridge/tests/test_scheduled_command_qq_recovery.py`。Windows 如需以真实宿主替代模拟协议，在隔离 PowerShell 进程中运行以下命令。该用例只在临时目录执行固定的本地 Python 夹具，禁止调用沙箱设置和提权。

```powershell
$env:AGENT_FRIEND_TEST_HOST_EXECUTABLE = .\scripts\command-runtime\run.ps1 path
if ($LASTEXITCODE -or -not $env:AGENT_FRIEND_TEST_HOST_EXECUTABLE) { throw "Missing verified host executable" }
.\scripts\test\run.ps1 agent_bridge/tests/test_scheduled_command_qq_recovery.py -q
```

两个会话、四次运行、三个实际启动。首轮 A 写入部分进度，模拟设备忙，命令超时，定时跟踪仍可为 completed。QQ 的第一次查询因旧目录拒读被拦截，未请求批准。外部释放后，新的 QQ 指令经审批继续，工作进程核实设备空闲和旧进度后，只生成 A 的剩余结果和 B 的结果。重复执行会在独占创建进度文件时失败。次日由定时驱动触发两份新结果。一次走原目录恢复，另一次保持旧目录拒读，按新指令明确使用独立的任务目录，仍须宿主审批。没有自动换目录、设备发现或管理员授权。

## 给 C 的边界

| 原操作证据 | C 可采用的事实 |
|---|---|
| 请求未提交或已在启动前拒绝 | 原业务没有启动。核实准备、授权、目标及取消，再按已有规则决定原调用能否续行。 |
| 已提交，回执缺失 | 只查原操作。查无进程、失联、历史回放和恢复完成都不产生重投授权。 |
| 主进程退出，资源仍未核实 | 保留已有结果，等待原资源证据。不能把对话结束或退出码当成任务成功。 |
| 资源已结清 | 只解除对应占用。实际设备状态、已完成步骤、外部副作用和业务成功需另行核实。 |

## 第一轮平台与边界

Windows 计划选择 backend、frontend、rust，最低验证等级 standard，未要求构建安装包。三阶段分别执行 `scripts/check/run.ps1 --stage`。引用、导航、工作区和图表检查随入口通过。

| 范围 | Windows 结果 |
|---|---|
| 后端 | 格式、lint、类型通过。全量 6,353 通过、15 跳过、23 警告。全量启动后又加强退出核对、满额清理、启动锁和联合夹具，以下列专项作为最终变化的证据。 |
| 后端专项 | 旧耗尽与状态恢复等 71 项、维护目录与状态重开 20 项、故障对照和联合回放 36 项、执行与恢复组合 356 项通过。最后调整满额复查后，再验 94 项和真实宿主联合链 2 项，格式、lint 和类型检查通过。各组有重叠，不叠加计数。 |
| 前端 | 211 个测试文件、1,891 项通过，lint、类型检查及生产构建通过。 |
| Rust | 458 通过、3 忽略，release 检查通过。 |
| 原生进程 | `scripts/command-runtime/run.ps1 host-lifecycle-probe --report <新报告>`。最终 8 个场景通过，清理后各自 Job 剩余进程为 0。 |
| 桌面 | 经用户同意，用 `scripts/scheduled-request-desktop/run.ps1` 启动当前分支的 Tauri，隔离数据、日志、模型与 WebView。核实桌面运行身份、真实点击、WebView2 DOM 和截图，详见 E-015。 |

仍有第三方 bilibili_api 退出时事件循环已关闭、前端构建和 Rust 未使用代码警告。真实 QQ 传输、游戏、付费模型、生产安装升级、用户目录修复、系统提权、物理断电、真实受限沙箱账号及 macOS 实机未验证。macOS 应使用 `./scripts/test/run.sh` 复跑命令运行、工作区、托管环境与联合场景，核对不依赖 Windows Job 的控制、退出和占用语义。
