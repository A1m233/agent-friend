# 实现进度

状态：IN_PROGRESS（2026-12-07）

188 已在独立分支 `fix/release-main-and-sandbox-recovery` 与含 190 的主干基线完成集成，尚未合入主干或发布新版本。当前集成验证见 [E-019 至 E-029](./evidence-index.md) 和 [脱敏摘要](./artifacts/main-integration-verification.json)。下方 0.4.4 记录是历史发布证据。

Windows x64 普通稳定版 0.4.4 已于北京时间 2026-12-02 02:21 发布。隔离安装矩阵 16 项通过，GitHub 上的安装器和校验文件均与本地制品一致。原故障机保留数据升级及用户验收仍待完成。[下载 v0.4.4](https://github.com/A1m233/agent-friend/releases/tag/v0.4.4)

## 授权与源码

- 需求和方案已确认，用户明确授权开始实现。
- 分支：`feature/188-windows-sandbox-failure-recovery`。
- 刷新主干与共同祖先：`b511b6cef82c4d0dff06e1d638d9ac240edbb801`。
- 以无提交 cherry-pick 承接 `8c3d63d9` 自检修复；未承接旧版本号及 Guide pin。

## 实现任务

- [x] 固化已确认方案和实施边界。
- [x] 承接原自检修复。
- [x] 方法级权威结果解释器及即时/迟到接线。
- [x] 辅助程序原生派发边界及受控提权回执。
- [x] journal v2、旧状态迁移、原子父子归并。
- [x] 机器绑定启动周期观测与保守比较。
- [x] 运行时准入、退出和安全续接接线。
- [x] 设置、工具及诊断一致性。
- [x] 故障链回归、受影响源码门禁和冻结运行时专项。
- [ ] 安装态与真实平台缺口核实。
- [ ] 用户验收。

## AC 证据

| AC | 当前状态 | 验证入口 |
| --- | --- | --- |
| 1 完整回包 | 确定性验证通过 | 方法解释器、真实 IPC 故障/迟到/矛盾回包 |
| 2 未派发 | 创建边界和无提权替身通过；真实 UAC 待验 | WinError 2、创建前取消、创建后失败、受控回执与 DACL |
| 3 退出 | 通过 | 真实 Windows Job、journal 关闭重开，业务未知仍保留 |
| 4 父子一致 | 通过 | 原子保存、重载、写失败及未完子项保护 |
| 5 旧版兼容 | v1 等价状态迁移和隔离旧布局升级通过；真实 0.4.3 故障安装保留数据升级待验 | journal 二次重开、安装矩阵的已验证旧身份夹具 |
| 6 重启边界 | 合成正反例和本机同周期读取通过；真实周期变化待验 | 源码及冻结 DPAPI/CIM，未执行 Restart/S4/Fast Startup |
| 7 完整恢复 | 隔离故障链通过，冻结实际沙箱探针及新命令通过；用户故障系统组合仍待验 | 15 项同输入对照、frozen doctor |
| 8 相邻保护 | 通过当前 Windows 覆盖 | 未知/健康/宿主/并发/重复/取消；冻结宿主与后代清理 |
| 9 跨层证据 | 通过自动化覆盖 | 真实 HTTP 导出、旧/新 ZIP 解析、设置组件；未做桌面视觉检查 |
| 10 交付验证 | 本次 `a858a165` 的冻结自检、16 项隔离矩阵及独立校验通过。目标平台与原故障机仍待验 | [本次集成](./artifacts/main-integration-verification.json) · [历史 0.4.4 发布](./artifacts/release-0.4.4-verification.json) |

## 实施记录

- 2026-12-01：进入实现。原方案声明的真实 UAC、不同账户、Windows 10、S4、快速启动及真实 Windows 重启缺口尚未解决；未申请或推断延期，未执行生产安装或发布。
- 同一故障注入测试与可控 RPC fixture 对照：独立导出并核验导入来源的 `aa6e1ad6` 为 9 failed / 4 passed；候选 13 passed。使用真实 Windows pipe、Job、journal 关闭重开；沙箱执行器和修复主体为 fixture，不据此宣称真实 UAC／隔离身份通过。
- journal／boot／既有准备生命周期专项 33 passed；真实同机跨进程 DPAPI 与 PID4 CIM 读取成立。没有执行 Windows 重启。
- 诊断 schemaRevision 26 / command-runtime-health-v4，实际 HTTP 导出与 ZIP 消费专项 74 passed；原用户 revision 25 包仍可解析，无未知 capability、无臆造 bootProof。
- Rust 完整阶段通过：373 + 1 + 9 tests passed，3 个既有专项 ignored；release check 通过。命令 `scripts/check/run.ps1 --stage rust`，Windows。
- 工具恢复动作与混合阻塞专项 27 passed；前端最终完整阶段、后端完整阶段和 frozen 验证尚待最终结果。
- v1 迁移验证范围为同机原地保留数据升级。旧 v1 无主机身份，跨机复制后由另一机器写入、裁剪再搬回不属于已验证迁移；v2 机器绑定证明无法解封时保留未知，不重锚。
- 最终同输入对照扩展到 15 项：旧版 11 failed / 4 passed、候选 15 passed。原始报告与正式回归/fixture 的 SHA 已核验并记录在 `artifacts/integration-comparison.json`；运行将后台线程异常升为错误。
- 最终前端完整阶段 1692/1692 tests、类型/lint/production build 通过（`scripts/check/run.ps1 --stage frontend`）。未执行真实桌面视觉检查。
- 原生回执专项覆盖正常等待、未等待、1223 发生阶段、预置对象冒用、实际保护 DACL 与普通账户无法另开修改句柄；使用真实 PowerShell 5.1 和无提权替身，未触发 UAC。典型/500/1000 字符路径下父/监督/实际命令长度均低于 Windows 上限。
- 最后一次日志脱敏调整后 `runtime.py` / `elevation.py` Ruff、Mypy 通过，完整 lint 1261 文件通过；准备/提权/15项故障链回归 52 passed。旧正常目录夹具由 `{}` 对齐为真实协议的 `isDirectory: true`，没有放宽生产校验。
- 完整后端正在运行。冻结构建预检因 C 盘容量与另两条 dev 预留不满足门槛；正在只读核实预留，未停止已有环境或手动删除目录。
- v1 原有 `system_restarted/closed` 事实在同机升级时保存为 `legacy_system_restarted`，二次打开迁移后的 journal 仍保持关闭；未验证项继续等待新证据。存储专项新增该回归后 16 passed，Ruff/Mypy 通过。
- 空间核查结果：预检 required 51.54 GB，两个当前代 dev 预留合计 25.77 GB；可自动回收缓存 25.29 GB，按采样全部回收后仍缺约 3.67 GB。现有 stopped 回执不覆盖当前代，不能解除保护。已询问用户释放空间、指定其他磁盘或明确暂缓冻结验证；尚无决定，不视为延期。
- 共享 exec-server 退出路径在 Windows 上有真实管道验证；macOS 原生退出专项没有主机，需目标平台补证，不把 Windows 通过外推。
- 用户要求补查两个清理入口后，按项目原有盘点规则发现旧打包缓存。用户明确授权精确目标的接管和清理后，标准 adopt/unpin/单对象 GC 实际释放约 10.88 GB；同层凭据及报告保留，未删除任何原有源码 worktree。构建准入随后正常回收 3 份已登记闲置缓存，空间门槛通过。
- 完整后端首轮 5269 passed / 7 skipped / 1 旧夹具失败；该夹具修正后的相关 52 项通过。最终 `scripts/check/run.ps1 --stage backend --lf -q`：完整 lint 1261 文件、Mypy 1030 文件、唯一失败项复验 1 passed，exit 0。补充的存储、原生回执测试另有前述通过证据，未重复整套已通过测试。
- 冻结 runtime 验证成功：build `20261201T153349Z-b511b6cef82c-f2d4fb08`，ordinary/local-test，产品版本沿用 0.4.2；源码为 `b511b6ce` 加工作区 overlay，sourceTree SHA `705494ebd963575a6429ee263fca44e7fe769912e8f7e80a05a590c54b7c3616`。实际 doctor、Bridge/voice 冻结服务通过，新增 boot 观测 same，Windows 真实修复探针/读写隔离/独立命令通过。详见 [脱敏报告摘要](./artifacts/frozen-runtime-verification.json)。
- 构建使用已核验 immutable Guide r134，commit `161a7362b5ad986f65bee2a4e6989357c3e5956d`；仅临时应用到隔离工作区，结束后恢复，无版本/Guide overlay 遗留。标准流程保留验证报告并移除本次临时 runtime；未构建或安装 installer。

## 0.4.4 正式制品

2026-12-02，用户授权发布 Windows x64 普通稳定版。实现提交为 `d57bf184`，版本提交为 `69d21b1d`，正式构建使用已提交 Guide r135 的干净源码 `1616178a4399ac7d11b974bafc37a403c0492e02`。

- 隔离候选的 16 项自动安装场景全部通过，随后 `installer-smoke-verify` 独立校验报告通过。版本历史场景用 `0.0.0` 旧身份夹具验证 0.4.4 的修复与迁移，交互式中英文选择器未人工观察。
- 正式构建 `20261201T171816Z-1616178a4399-472642f5` 通过同一安装验证输入的门禁。正式冻结自检通过 Windows 命令沙箱探针；同次启动观测为 `same`，未知业务保持未重放。安装器、SHA-256、发行清单和原生符号均已核对。[制品身份与矩阵范围](./artifacts/release-0.4.4-verification.json)

## 验收剩余项

真实 Windows Restart/S4/Fast Startup、UAC/不同账户、Windows 10、macOS 受影响退出路径仍待专项验证。仍需在保留原数据的精确 0.4.3 故障安装上升级，观察系统权限页是否结清已有记录、沙箱自检及独立新任务是否通过，并取得用户验收。公开 Guide 的设置参考和故障排查仍需对齐新的恢复提示。

2026-12-02 盘点时另发现并行预留分支 `feature/188-managed-session-workspace-reliability`，与本需求编号重合。该工作区需求后续已迁为 [190](../190-managed-session-workspace-reliability/requirement.md)，本需求仍为 188。

## 2026-12-06 集成验证

- 以 `2c9137dd` 为基线，先加入稳定版远端主干检查 `e95c9734`，再通过 `76355fcf` 合并 188 原分支，保留主干 0.4.5 的版本与离线 Guide。
- 工作区与沙箱生命周期组合专项首轮 6 失败、37 通过。调整启动证据和准备助手夹具并补齐合成 v1/v2 回归后，四个文件共 48 项通过。全量后端随后暴露启动断连竞态，`d3d32d46` 修复后相关 13 个文件 309 项通过，未重跑全量 pytest。
- 原生工作区探针在 `af14d084` 完成，`d3d32d46` 首轮因 MAA 返回 DNS 11001 中止。`74dbc83e` 仅修正探针分类和相关测试、说明，产品代码仍为 `d3d32d46`。复验完成，计量恢复未重放业务，截图、附件和清理通过。MAA 启动一次后返回 10013，任务计划未验证，新分类的 11001 分支仅有单测覆盖。
- `d3d32d46` 隔离候选构建成功。探针修改改变了安装验证输入，该候选未运行矩阵。`669e83a4` 相对 `74dbc83e` 仅增加 188 证据，候选构建和冻结 doctor、Bridge、voice 通过。受限身份执行由构建阶段的冻结 doctor 和原生工作区探针覆盖。安装后 doctor 的 `governed_command_runtime` 为 `not-injected`，未实际执行该能力。
- `669e83a4` 隔离安装矩阵未通过。16 项中 14 项通过，版本历史升级修复迁移和运行中桌面升级均触发安装器进程 180 秒超时。两项预安装都返回成功，剩余时间均短于本轮 7 次成功解压的最短用时。未执行独立通过校验。
- `947ab057` 将验证脚本对正常安装器进程的总等待调整到 600 秒，保留 90 秒中断注入和 10 秒退出断言。脚本专项 47 项通过，调整测试正则写法后单独复验新增用例通过。新候选尚未构建，完整矩阵和独立校验待执行。
- 本次候选为不可分发的 0.4.5 本机测试包。Guide r139 仅临时应用于隔离构建，清单按预期标为 `dirty=true`。未更新公开知识，原验收剩余项未获豁免。

## 2026-12-07 安装矩阵复验

- `a858a165` 的新隔离候选构建成功，冻结 doctor、Bridge、voice 通过。16 个自动场景全部通过，使用同一构建 ID、安装器、Guide 与验证输入执行独立校验，退出码为 0。上轮超时的两个场景均实测通过，版本历史场景中的升级安装耗时 239.238 秒，运行中桌面升级耗时 206.435 秒，均超过原 180 秒上限。
- 版本历史使用 `0.0.0` 旧身份夹具，未观察交互语言选择器，未执行生产升级。未验证用户原故障机的保留数据升级，未将本轮结果视为用户验收或平台缺口豁免。
