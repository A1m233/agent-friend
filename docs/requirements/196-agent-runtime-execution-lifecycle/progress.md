# 196 · Agent Runtime 执行生命周期重构 · 实施与验收

## 总体状态

COMPLETED

2026-12-16，用户已确认[需求](requirement.md)与[方案](design.md)，授权实施。分支 `feature/196-agent-runtime-execution-lifecycle`，基线 `d466e7447f4145bad4d8caa2878b0aefd9a06d9b`。

## 实施任务

- [x] 调度器按实际工作名额领取，统一撤销、排空与重启。
- [x] 收件、采纳与后继交接，停止传播与终态一致性。
- [x] 输出缓冲和连接清理，慢读、断连和断连后继续。
- [x] 配置重启受阻时安全恢复，隔离退出及迁移。
- [x] 定时执行逐条跟踪、补记与启动核对。
- [x] 六页现行说明、跨入口与成本回归、Windows 交付检查及隔离安装验证。
- [x] 用户验收。

## 验收证据

| 验收项 | 关键核对 | 记录 |
| --- | --- | --- |
| AC-01 | 容量、过期、优先级及合并 | 原调度、计时 24 项通过。新增 `test_worker_lifecycle` 固定跨会话 1+1、满载替换及跨会话过期。 |
| AC-02 | 启动、目标和在途收件 | `test_input_stop` 及启动组合通过。写入尚在进行时只查原票据，查无不能用于新建重投。 |
| AC-03 | 插话截止、采纳、继续及后继 | 停在采纳前、提交后、发布后三个屏障，原运行中断，后继仅执行一次。见下方即时衔接复查。 |
| AC-04 | 停止、派发、唯一结果及通知 | 模型、工具、审批与命令相关 463 个专项分别通过。保存中停止和落盘后响应丢失通过 HTTP 对照，历史与快照结束时刻一致。 |
| AC-05 | 首帧、中途、终态断流及慢读 | 新增 Bridge 37 项、语音代理 4 项。可控时钟模拟每帧 29.99 秒、300 个增量，模型空等 10 倍时限仍正常。仅发送或消费连续停滞 30 秒判定断开。 |
| AC-06 | 排空、超时重试及重启 | 新增同会话和跨会话停机后计数、迟到返回、重启实际领取对照。 |
| AC-07 | 配置重启、退出与迁移 | Bridge 65 项、Rust 55 项通过。以本地 HTTP、子进程和模型替身核实旧代拒绝、恢复、重新停机及管理路由隔离。 |
| AC-08 | 定时写锁、补记、下次触发及重开 | 62 项专项通过，含 12 项新增跟踪测试。覆盖真实临时 SQLite 写锁、单项异常、提交回执丢失、重启、后续计划点和 IM 替身每目标一次。 |
| AC-09 | 跨入口、协议及成本 | Windows 进程内对照见下文。前端全量 210 个文件、1,852 项通过，生产构建成功。 |

## 实施日志

| 日期 | 工作 | 证据与边界 |
| --- | --- | --- |
| 2026-12-16 | 续接原工作树并核对主干 | 刷新远端后 HEAD 与 origin/main 一致。Windows 改前隔离复现及对照见[方案第一节](design.md#11-基线复查)。 |
| 2026-12-16 | 工作线程直接领取，按入队序号校验就绪项。统一撤销与容量释放，锁外处理回调。 | 测试命令以 `scripts/test/run.ps1` 为入口。首次组合 121 通过，新增的两个停止与派发反例在工具处理改动前失败。 |
| 2026-12-16 | 增加独立输出关闭信号、异步可读等待、同锁停止与结算、重复身份隔离。 | 分组 87 通过，原工具中断等待用例曾超时，随后单独复查。AC-07 Python 专项 65 通过，含原实例恢复、新会话实际执行与重试退出。 |
| 2026-12-16 | 核对本次检查范围 | Windows、macOS 均涉及。计划选择 backend、frontend、rust。生命周期控制器和服务主管触发 Windows full-matrix。产品版本未变。 |
| 2026-12-16 | 停止后立即发送出现读取冲突，限定为同一会话原执行正在停止时等待释放，最长 250 毫秒，仅重试原读取。 | `test_input_stop` 与 `test_worker_lifecycle` 合跑 20 项通过。持续拒读或没有停止中的执行不放宽检查，后继提交仍需核实原指纹与目标。 |
| 2026-12-16 | 桌面结算只查询，服务主管核实旧实例，定时结果按原触发补记，六页现行架构同步。 | Rust 系统临时目录曾触发 workspace_admin_unsafe_path。仅给复验进程设置用户目录独立 TEMP/TMP，未放宽路径保护。全量 470 通过、3 忽略，release 检查通过。保留未使用代码、前端 CSS 和分块告警。 |

## 收件与停止对照

Windows 11、Python 3.12.6，旧主干与 196 分别使用各自的虚拟环境和隔离目录。使用 `test_human_input.make_runtime`、`test_startup_input_target.body`、真实 AG-UI 和停止路由。模型替身发出首段后等待取消，后继正常完成。用单调时钟、调度器领取与退出、准备日志、首个文本发布、停止回执和终态观察器分别取时。每次重新读取落盘日志、两条收件和运行计数。五包摘要按 agent、agent_bridge、runtime_config、llm_providers、memory 顺序，分别取 src 下排序后的 Python 文件，对仓库相对 POSIX 路径及原始字节依次计算 SHA-256。

首轮固定源码对照为主干 `19f83cfa4aad6778c9586c88611b5d32e452986a6eb04b62c62ab57604cbce55` 和交接读保护加入前 `b65347db17a323079a21ed233ad5e381043c08fe524f9d4665e2b56fe0b4ec3b`。每种场景预热 1 次，正式交错 4 次。分别等待旧轮释放、先让后继排队、停止回执后立即发。每侧正式样本均有 24 次收件、采纳、运行开始、模型替身调用和唯一终态，顺序为中断后完成。

| 中位耗时，毫秒 | 每侧样本 | 主干 | 196 首轮 |
| --- | ---: | ---: | ---: |
| 提交到收件 | 12 | 140.64 | 131.56 |
| 调度等待 | 12 | 4.59 | 0.31 |
| 准备 | 12 | 124.98 | 130.45 |
| 提交到首段发布 | 12 | 553.19 | 515.30 |
| 停止回执 | 12 | 2.87 | 3.13 |
| 停止到实际模型中断 | 8 | 1.84 | 1.97 |
| 停止到终态发布 | 8 | 98.15 | 95.17 |
| 旧轮释放到已排队的后继开始 | 4 | 1.69 | 0.04 |

立即发送组在两侧各有 3/4 个样本首次请求返回 503，旧轮释放后核对既有目标为 404，按原 ID 与指纹补交后只执行一次。加入交接读保护后，摘要 `24d5104e8a9c54f1d5007807f549a21d82d2ee4122aacebac754b99dabba3529`，该组 1 次预热和 7 次正式均首次提交 200。正式组 5 次会话头读取 PermissionError、2 次历史版本变化，每次仅等原执行一次，中位 105.10 毫秒。后继收件中位 214.11 毫秒。共 14 条输入，每条一次采纳、一次模型请求、一个终态，排队和运行数归零。并发检查期间宿主负载较高，小样本仅用于验证机制。未证明消除全部争用、通用读取 503 或实际网络延迟。

## 交付检查

在 Windows 的 `af196` 工作树运行 `scripts/check/run.ps1 --plan --base origin/main --affected-platform windows --affected-platform macos`，并逐层运行 `--stage backend`、`--stage frontend`、`--stage rust`。现行架构引用、导航和图表检查通过。用户同意同步执行、Bridge、桌面、迁移、定时与恢复六页。需求确认稿保持原样，验收按上表记录。

- 后端首轮 6,462 通过、12 跳过、23 警告。测试收集之后补入停止后读取冲突保护、命令派发前再查取消及用例。对最终代码用 `scripts/test/run.ps1` 合跑以下 16 个文件，187 项通过。启动收件回执未知只查原请求，已有会话确认未收时才允许原样补交，命令回执未知仅核对原派发。
  - `agent/tests/` 的 `test_runtime_scheduler.py`、`test_runtime_lifecycle.py`、`test_worker_lifecycle.py`、`test_command_preparation_lifecycle.py`、`test_command_executor_isolation.py`、`test_command_executor_races.py`、`test_command_executor_capacity.py`、`test_workspace_command_integration.py`、`test_managed_command_environment.py`。
  - `agent_bridge/tests/` 的 `test_input_stop.py`、`test_human_input.py`、`test_human_input_index_lock.py`、`test_startup_input_contention.py`、`test_startup_input_target.py`、`test_scheduled_command_qq_recovery.py`、`test_session_request_observers.py`。
- 最终代码再跑后端全量，lint、1,440 个文件格式和 1,148 个文件类型检查通过，6,467 通过、12 跳过、23 警告。比首轮增加的 5 项分别是 `test_input_stop.py` 3 项与 `test_workspace_command_integration.py` 2 项。专项结果与全量有重叠，未累加。
- 本机代理配置中有 HTTP 客户端无法解析的 `::1/128`。仅在相关检查进程中过滤该项，保留 `::1`。开发期个别模拟工具及同步屏障等待曾超时，未证实根因。新增同步屏障延长了测试死锁保护时间，按事件先后断言，产品等待时限和既有用例断言未因此放宽。仍见 LiteLLM 协程及 bilibili_api 退出清理告警。
- 前端 lint、类型、单测与构建通过。Rust 验证与临时目录处理见日志。原生服务重启和退出存在平台差异，macOS 待在同源码执行 `./scripts/check/run.sh --stage backend`、`--stage frontend`、`--stage rust` 并复核首发、停止后续发、配置重启受阻后原实例接收、再次重启、语音状态、退出和迁移隔离。未恢复前不得报就绪，退出或迁移不能恢复接收。

### Windows 隔离安装验证

服务关停和原生主管影响安装时的进程交接，需在同一最终候选上执行完整安装矩阵。2026-12-16 至 17 日用 `scripts/package/run.ps1` 顺序执行 `installer-smoke-build`、`installer-smoke`、`installer-smoke-verify`。仅构建一次，使用 `installer-smoke` 隔离标识。三个步骤都临时绑定公开指南 r147 的提交 `6f689dbce75d7d3353b4ea19d5789606ef6cf9c6`。没有修改内置快照、产品版本或生产安装。

- 候选 `20261216T142804Z-d466e7447f41-a36db4e3`，0.4.6，基线加本需求未提交内容，源码树摘要 `408688abee68dd884fecd2a1488583e7b645d3edfbdfa33cafa092bc46dcc173`。冻结 doctor、Bridge、语音通过。安装矩阵 16/16 通过，含运行中升级、遗留子进程、文件锁失败与重试、路径迁移回滚和版本记录保留。脚本按成功流程清理候选临时构建工作区。原安装器与构建编号独立核验通过。
- v2 构建输入 `8f498b634c7543dccc1a6d4aae9c53b31d3f7d69cca92b03d58a35e2f45d524f`，协议 `fdbe6fdf9ffac3e82819d91780d2aab9669157e91cc0096f7370522803e8a70c`。
- 本地测试安装器 `C:\Users\chens\agent-friend-releases\_local-test\0.4.6\windows-x64\ordinary\20261216T142804Z-d466e7447f41-a36db4e3\agent-friend_0.4.6_windows_x64-local-test-NOT-FOR-DISTRIBUTION-setup.exe`，SHA-256 为 `c1df5f577cc071a2d0a9d9911506be3bac2093869e3f05999f4eb74b5293cf28`。
- 构建报告 `C:\Users\chens\AppData\Local\agent-friend\packaging\work\4aa1f81a6164\5e1de5744293\installer-smoke-reports\build-20261216T142804Z-d466e7447f41-a36db4e3.json`。
- 矩阵报告 `C:\Users\chens\AppData\Local\agent-friend\packaging\work\4aa1f81a6164\5e1de5744293\installer-smoke-reports\smoke-20261216T142804Z-d466e7447f41-a36db4e3.json`。

一次安装自检中 LiteLLM 远程价格表读取超时，回退内置数据，自检通过。未使用计费模型。安装语言选择需人工观察，未执行。未进行生产升级、真实 QQ 或游戏业务、真实语音通话、物理断电和 macOS 实机验证。本次桌面改动集中在停止状态与查询，使用组件及原生专项，未做真实桌面视觉验收。

## 验收与交接

2026-12-17，Windows 自动化覆盖 AC-01 至 AC-09。用户确认 C 验收通过，并授权合入主干、推送远端、向总协调会话交接。上述未验项和平台边界保留。后续实机复核可优先关注停止后马上发下一条、排队和等待审批时停止、保存结果时迟到的停止，以及配置重启受阻时原服务状态和“尚未应用”的提示。

- 停止已受理后仍以原运行最终事实为准。进入保存阶段时只查询原运行。执行结束与命令资源释放、外部业务成功分别核实，不能用对话完成推断设备或任务完成。
- D 继续保持桌面与 QQ 单条输入、引用、回复段及投递身份。E 承接跨实例、窗口和版本一致性。迁移管理阶段只约束 Agent 工作，未实现全局维护模式。F 拆分 Conversation 时保留采纳、结算和实际工具结果的归属。
- 本次仅临时使用 r147。合入并推送时需复核公开指南的停止与审批、配置已保存但未应用和重试说明。
