# 188 · Windows 沙箱失败后的恢复 — 证据索引

## 用途与范围

本索引服务 [已确认需求](./requirement.md)，区分用户运行时事实、隔离反事实、源码解释与待确认设计。只归档脱敏摘要和无用户数据的复现材料，不把原始诊断 ZIP、会话、命令、账户路径或凭据放入仓库。最近对账为 2026-12-07。

## 当前综合判断

0.4.3 用户现场中，自检于 2026-12-01 00:38（UTC+08）成功；02:26 的目录准备收到包装后的辅助程序启动失败，随后六次手动修复被两条未确认资源记录拦截。对同构建原始回包运行错误识别器，完整回包漏判、仅去掉固定外层包装则识别，支持持续阻塞的具体机制。

隔离验证另确认三类恢复缺口：启动器明确未创建却保留未知守卫；退出时丢失未提交／已关闭资源事实；准备完成回执和父子完成关系跨重启丢失。它们不是已证实在该用户电脑上逐项发生的事实。Windows 1223 的最初触发原因仍未知。

需求基线为 `b511b6cef82c4d0dff06e1d638d9ac240edbb801`，历史故障调查基于 0.4.3 的 `aa6e1ad6b4df956eef21a907d80f7eaa4cbca9cb`。早期验证使用工作区变更，见 E-012 至 E-015。0.4.4 正式制品来自干净提交 `1616178a4399ac7d11b974bafc37a403c0492e02`；同输入隔离矩阵和正式包实测分别见 E-016、E-017。用户故障机升级结果待核实。[实现进度](./progress.md)

0.4.4 的发布提交未进入 0.4.5 所用主干。E-019 至 E-029 记录独立集成分支上的补入和组合验证。已覆盖旧日志迁移、重开、资源闭合、断连竞态及原生工作区恢复。`669e83a4` 的隔离矩阵有两项超时。调整单次安装等待时间后，`a858a165` 新候选的 16 个自动场景及独立校验全部通过。

2026-12-07，用户按上述证据确认 188 验收通过，明确同意[清单内的专项](./progress.md#延期待验清单)延期，并授权合入、推送 `main`。清单中的验证仍未执行，E-024 的 MAA 任务计划仍未验证。本次主干交付保留集成提交 `8d4646de` 的历史，交付边界见[进度记录](./progress.md#2026-12-07-主干交付)。

## 证据账本

| ID | 日期 | 主张 | 类型与版本锚点 | 观察、局限与置信度 | 状态 |
|---|---|---|---|---|---|
| E-001 | 2026-12-01 | 现场确在 0.4.3 通过自检后再次失败 | runtime-supported；`aa6e1ad6`，build `20261130T153326Z-aa6e1ad6b4df-3bcf62aa` | application、shell、Bridge 身份一致；00:38 修复成功，02:26 visibility/native 1223，六次后续修复约 3–5 ms 即受阻；confirmed。未复刻全部用户系统环境 | active |
| E-002 | 2026-12-01 | 固定包装使已知拒绝漏判 | runtime/code/reproduction-supported；`aa6e1ad6` 的 `runtime.py:_known_setup_rejection` 与原始回包 | 只改变外层 `fs sandbox helper failed with status exit code: 1: `：原文 False，去掉包装 True；未知消息仍 False。业务未启动不单独证明全部提权资源结束；confirmed | active |
| E-003 | 2026-12-01 | 已结束的文件操作错误同样可能阻塞 | code/reproduction-supported；固定后端 0.147.0 的隔离 RPC 与 `aa6e1ad6` 真实准备入口 | 不存在目标的 `-32004` 原始回包，即时及迟到都留 preparation_unconfirmed；源码显示对应同步助手结束后转发业务错误。仅覆盖该请求，不外推独立提权操作；confirmed | active |
| E-004 | 2026-12-01 | 启动器未创建仍留下提权阻塞 | reproduction-supported；`aa6e1ad6` 的 `_run_elevated_helper` 和 `run_windows_helper` | 创建前取消、真实 WinError 2 均没有启动器或 UAC，下一次核对仍 blocked；两条独立调查交叉确认。未执行真实账户修改；confirmed | active |
| E-005 | 2026-12-01 | 退出把可确定的资源状态丢成未知 | reproduction-supported；`aa6e1ad6`，Windows、真实 AF 类／Job、假 RPC 业务 | 未提交且无子项，或已收到启动 ACK 且 Job 资源全部关闭，退出重开后仍阻塞。业务结果未知应独立保留；confirmed。详见归档 | active |
| E-006 | 2026-12-01 | 完成回执和父子证据跨重启丢失 | controlled-comparison；同 E-005 | 同一迟到成功回执：直接退出后 2 条阻塞，先核对再退出后 0 条；合成可达中断边界下，子记录已 closed，加载覆盖父原因后仍阻塞；confirmed。后一个场景是持久化边界模拟 | active |
| E-007 | 2026-12-01 | 仅依据 uptime 下降不能识别全部重启 | code/reproduction-supported；生命周期存储；模拟旧 10000 ms、新 60000／1000 ms | 前者保留未知，后者认定重启；证明当前观察能力的局限，不证明用户当天发生的重启路径；confirmed 范围仅为判定规则 | active |
| E-008 | 2026-12-01 | 并发协调器不是已证实的持续阻塞根因 | controlled-comparison；`aa6e1ad6` | 取消、deadline、维护锁占用、前任异常退出条件解除后，新请求重新核对可成功；已有准备／恢复专项 37 passed。未据此宣称全部原生边界通过 | retained |
| E-009 | 2026-12-01 | 取消文案存在本地化识别缺口 | code/host-observed；Windows FormatMessageW(1223, zh-CN) 与当前识别器 | 标准中文“操作已被用户取消。”未匹配，英文匹配；尚无真实提权 PowerShell 回包将其绑定到本次事故；分类函数局限 confirmed，事故归因 unconfirmed | active |
| E-010 | 2026-11-30—12-01 | 自检修复已有独立验证成果 | code/runtime-supported；`8c3d63d9`，0.4.3 `aa6e1ad6` | 真实 CMD／ACL 正反场景、实际沙箱和正式冻结探针通过；安装矩阵 16 项通过。只证明对应输入与场景，不能替代本需求故障链验收 | retained |
| E-011 | 2026-12-01 | 本机可只读取得两种独立的启动相关观测 | host-observed + 官方字段契约；Windows 11 build 26200、两个普通进程 | 当前进程遥测 BootId 与 WMI 的 System/PID4 固定 CreationDate 在两次读取中一致；直接 OpenProcess(4) 被拒绝，psutil 对 PID4 返回零值，估算 boot_time 不能用作证明。只验证同周期可读取，未执行真实重启、S4、快速启动或跨机迁移；候选证明组合尚待方案确认 | active |
| E-012 | 2026-12-01 | 已固化的故障与保护对照在候选中通过 | controlled-comparison；同测试和 fixture，旧 `aa6e1ad6` 对比 188 overlay | 最终 15 项旧版 11 failed / 4 passed，候选 15 passed；包括超时异常传播与权威回包插序、无效 ACK 和矛盾帧。真实 Windows pipe/Job/journal，系统沙箱和提权是 fixture。原始 JUnit 计数与 SHA 已独立核对；见比较摘要 | active |
| E-013 | 2026-12-01 | 新诊断与旧包兼容、无启动副作用或原始身份泄漏 | deterministic contract；188 overlay revision 26 | HTTP 导出、合成 ZIP、解析器共 74 passed；实际用户 revision 25 包仍读到首次失败，未补造新 bootProof。诊断只读既有比较缓存 | active |
| E-014 | 2026-12-01 | 启动观测实现可执行，迁移与保护规则有确定性覆盖 | host-observed + deterministic；188 overlay | 真实同机跨进程 DPAPI/CIM 读取及 journal/boot/准备生命周期专项 33 passed；Windows 周期真实变化仍未执行，不等同于重启资格验收 | active |
| E-015 | 2026-12-01 | 新能力在真实冻结 runtime 内可用 | frozen-runtime-supported；build `20261201T153349Z-b511b6cef82c-f2d4fb08` | doctor、Bridge/voice 通过；实际 boot 同周期观测、Windows 修复探针、只读拒写、独立命令和后代清理通过。ordinary/local-test 0.4.2，未生成/安装安装包，未执行真实 UAC 或内核周期转换 | active |
| E-016 | 2026-12-02 | 0.4.4 的 Windows 隔离安装行为已验证 | installer-smoke；候选 `20261201T160952Z-1616178a4399-4ffcf895` | 16 项自动场景全部通过，独立报告校验通过。升级使用已验证旧身份夹具，交互式语言选择器未人工观察，未安装到生产环境 | active |
| E-017 | 2026-12-02 | 0.4.4 普通稳定安装包与正式冻结沙箱自检已验证 | formal build；`1616178a`，见脱敏摘要 | 已校验安装器、发行清单和原生符号；沙箱执行探针通过，两次启动观测一致，未知业务未重放。正式制品与 E-016 的安装验证输入摘要相同。用户故障机保留数据升级及实际内核周期变化仍待验 | active |
| E-018 | 2026-12-02 | GitHub 已发布 E-017 的正式安装器和校验文件 | GitHub Releases API、远端 Git 标签与本地资产摘要 | `v0.4.4` 指向正式构建提交。发布时 latest 为该版本，两项资产均为 uploaded，大小及 SHA-256 与本地一致，发布说明已回读核对。[正式发布页](https://github.com/A1m233/agent-friend/releases/tag/v0.4.4) | active |
| E-019 | 2026-12-06 | 188 已并入独立集成分支 | Git 历史及发布门禁专项，基线 `2c9137dd`，合并 `76355fcf` | 合并保留原 188 历史和主干 0.4.5。门禁 `e95c9734` 的打包专项 120 项通过。未合入主干，未发布新版本 | active |
| E-020 | 2026-12-06 | 188 日志与 190 工作区组合保护 | Windows 确定性回归，测试锚点 `af14d084` | 旧夹具 6 失败、37 通过，调整后 33 + 15 项通过。启动证据不足继续阻塞，迟到子项结清后不重放。v1/v2 为格式等价样本，未验证真实安装升级 | active |
| E-021 | 2026-12-06 | 启动断连修复与分层检查 | Windows 全量检查及 `d3d32d46` 定向复验 | 后端首轮 5540 通过、8 跳过、1 失败。修复后 13 个文件 309 项通过，未重跑全量 pytest。前端与 Rust 通过，范围见摘要 | active |
| E-022 | 2026-12-06 | 原生探针的覆盖边界 | `af14d084` 的 lifecycle-probe 与 workspace-probe workflow | 宿主/RPC 5 个场景均观测到 Job 归零，资格仍为 `not_established`。工作区流程完成，MAA 启动一次后返回 10013，任务计划未验证 | retained |
| E-023 | 2026-12-06 | 修复后原生工作区首轮未通过 | `d3d32d46` 的 workspace-probe workflow | 恢复后 MAA 启动一次，DNS 11001、退出码 1。已有探针只接受 10013，提前中止。不能由此推断产品回归、沙箱阻网或任务成功 | inconclusive |
| E-024 | 2026-12-06 | 修正探针分类后原生工作区流程完成 | `74dbc83e`，32 项入口测试及 workspace-probe workflow | 45 个归档源码文件与提交一致，运行中无变化。3 项受阻命令均未启动，维护后计数为 0，恢复后 6 项请求各启动 1 次。截图、附件与清理验证通过。MAA 返回 10013，未验证任务计划。新增 5 个分类用例覆盖 DNS 等边界，原生复验未重现 E-023 的 11001 | active |
| E-025 | 2026-12-06 | 原安装候选不能用于最终矩阵 | `d3d32d46` → `74dbc83e`，安装输入分类 | 产品代码未变，4 个探针脚本参与 `packageInputSha256`。旧候选在构建中即被替换，不运行其矩阵，待新候选验证 | active |
| E-026 | 2026-12-06 | 隔离安装候选构建及冻结自检通过 | `669e83a4`，build `20261206T142054Z-669e83a44047-aa3e5251` | E-025 旧候选构建成功，未运行矩阵。新候选安装器、构建报告与清单哈希已核对，冻结 doctor、Bridge、voice 通过。Guide r139 临时应用，`dirty=true`，不可分发。安装矩阵另见 E-027 | active |
| E-027 | 2026-12-06 | 隔离安装矩阵未通过 | E-026 候选完整矩阵与版本历史场景安装日志 | 14 项通过、2 项触发 180 秒安装器超时。版本历史场景预安装成功耗时 134.330 秒，从安装日志起点到进入解压已用 136.144 秒，距场景结束约 43 秒。安装后 doctor 未注入命令执行器，不能据此证明受限执行通过。两项超时对照见 E-028 | active |
| E-028 | 2026-12-06 | 两次安装的整进程等待时间不足 | 运行中桌面升级日志、E-027 场景结束时间和 `947ab057` 脚本专项 | 运行中升级预安装 124.698 秒成功，结束 2 个自有进程，进程检查与主程序复制成功。自日志起点 126.532 秒进入解压，距场景结束约 52 秒。本轮 7 次成功解压耗时 63.83–75.23 秒。两项都在解压开始后超时。脚本专项 47 项通过，超时仍使场景失败、独立校验拒绝报告。新候选矩阵待验 | active |
| E-029 | 2026-12-07 | 新候选完整隔离矩阵及独立校验通过 | `a858a165`，build `20261206T155818Z-a858a165eedb-9ce5ec08` | 16 项通过、0 失败，独立校验退出码为 0。E-027 的版本历史与运行中升级场景分别用时约 609.65、347.74 秒，包含夹具准备和安装后检查。对应的升级安装进程分别用时 239.238、206.435 秒，均成功结束。600 秒上限作用于每次安装进程。旧身份夹具为 `0.0.0`，未执行生产升级 | active |

## 采集覆盖与隐私

- 原始诊断包：`agent-friend-diagnostics-20261201-024954.zip`；SHA-256 `3af7ade0f7dc4799e0ad793d99b7f0845bddce2ba39383c926cd9639a40cff98`。归用户私有保管，本仓库不包含该文件。
- ZIP 共 213 项，CRC、安全文件名检查通过；formatVersion 1、schemaRevision 25，无未识别 capability。所选两段会话在请求范围内完整，provider 私有推理正文已移除，无 payload 泄漏。
- 导出结果 partial：执行环境快照请求失败、某历史崩溃转储生成失败；另有历史进程退出观察缺口。日志采用 recent 范围，健康事件及事故列表有保留淘汰。完整日志或原始 native 首因不在本次证据中。
- 本次两条新事故及相关操作回包／生命周期可关联，足以支持 E-001/E-002；上述覆盖缺口限制 1223 起因判断。
- 归档复现只使用临时 journal、假 RPC fixture 和 Windows Job；不创建真实沙箱账户、不触发 UAC、不请求模型、不修改 production 安装或用户状态。

## Artifact 映射

[MANIFEST.sha256](./artifacts/MANIFEST.sha256) 里的仓内 JSON 按 Git 保存的 UTF-8 无 BOM、LF 字节计算，不重新序列化。Windows 检出为 CRLF 时可直接校验 Git blob。ZIP 按容器原始字节计算，`!/` 后的成员按解压后未经转换的字节计算。摘要内的安装器、私有报告、清单和日志哈希均按各自原始文件字节计算。

| 证据 | 原始产物 | 归档 | 完整性与访问边界 |
|---|---|---|---|
| E-001/E-002 | 私有诊断 ZIP 与限定字段查询 | 仅本索引脱敏结论 | ZIP hash 如上；原始内容不公开 |
| E-005/E-006/E-007 | 本机临时调查的 `replay.py`、`result.txt` | [baseline-lifecycle-replay.zip](./artifacts/baseline-lifecycle-replay.zip) | [MANIFEST.sha256](./artifacts/MANIFEST.sha256) 记录归档与成员 hash；无原始用户材料 |
| E-003/E-004/E-008/E-009 | 诊断期间的终端隔离验证 | 无完整终端原始产物归档 | 保留源码、输入类别和观察边界；不伪称具备完整运行包，实施时补正式回归 |
| E-010 | 本地标准 package runner 的 0.4.3 制品及报告 | 本索引保留 build／commit 绑定 | 制品并非本需求候选，不复用为修改后通过证据 |
| E-012 | 新旧源码在同一测试与 fixture 上的 JUnit | [integration-comparison.json](./artifacts/integration-comparison.json) 与正式回归测试 | 摘要记录测试/fixture/私有原始报告 hash；原始报告含临时环境路径，不进入仓库；候选后续变化按进度记录复验 |
| E-015 | 标准 build-storage 的持久 runtime 验证报告与 doctor stdout | [frozen-runtime-verification.json](./artifacts/frozen-runtime-verification.json) | 记录 build/source tree/runtime inventory/原报告 SHA 与 Guide pin；原报告本机保留，临时 runtime 按标准流程回收 |
| E-016/E-017/E-018 | 正式安装器、`release.json`、正式 doctor 输出、隔离矩阵报告及 GitHub 发布元数据 | [release-0.4.4-verification.json](./artifacts/release-0.4.4-verification.json) | 分别记录正式包和隔离候选的 build ID、安装器 SHA-256，共享输入指纹及矩阵报告摘要。公开资产为安装器和校验文件。原始报告和原生符号由维护者保管 |
| E-019—E-025 | Git 提交、阶段与专项终端结果、原生探针 JSON 和源码归档 | [main-integration-verification.json](./artifacts/main-integration-verification.json) | 摘要记录源码、范围与原生报告 SHA-256。原始报告和源码 ZIP 由维护者本机保管，终端输出未另行归档 |
| E-026 | 两次隔离构建报告及清单、最终安装器与 `runtime-verification.json` | [main-integration-verification.json](./artifacts/main-integration-verification.json) | 摘要记录构建、安装输入、Guide 快照、原始报告及制品哈希。原始制品和报告仅在维护者本机，未公开 |
| E-027 | 私有完整矩阵报告、版本历史场景安装日志及 E-026 冻结报告副本 | [main-integration-verification.json](./artifacts/main-integration-verification.json) | 已核对报告与候选安装器、安装输入的绑定。仅保留归档文件名、哈希、结果及时间，原始错误命令和账户路径不公开 |
| E-028 | 运行中桌面升级安装日志、同轮解压时长汇总与验证脚本回归 | [main-integration-verification.json](./artifacts/main-integration-verification.json) | 日志时间与矩阵结束时间交叉核对，仅保存自有进程计数。脚本专项使用提交前工作区，提交为复查锚点 |
| E-029 | 新候选构建与冻结报告、制品清单、完整矩阵报告、4 份安装日志与独立校验回执 | [main-integration-verification.json](./artifacts/main-integration-verification.json) | 以构建 ID、安装器哈希及安装输入核对报告，保留 E-027 的失败记录。独立校验回执由工具记录命令输出和退出码，执行脚本未另生成 JSON 报告 |

归档脚本历史执行于干净 `aa6e1ad6`；它保留对该 commit 和 Windows 的断言。文件复制到新需求仅是归档，不是已在新基线上重跑，也不是正式开发者脚本入口。后续实现应把必要场景固化进标准测试入口。

E-011 的官方契约来源（2026-12-01 查阅）：[进程遥测 BootId](https://learn.microsoft.com/en-us/windows/win32/devnotes/process_telemetry_id_information_type) 将其定义为加载器启动尝试序列，不能单独证明旧内核资源结束；[Win32_Process.CreationDate](https://learn.microsoft.com/en-us/windows/win32/cimwin32prov/win32-process) 是固定的进程开始时间；[Windows 启动模式](https://learn.microsoft.com/en-us/windows-hardware/drivers/kernel/distinguishing-fast-startup-from-wake-from-hibernation) 区分内核初始化和休眠恢复。机器范围 [DPAPI](https://learn.microsoft.com/en-us/windows/win32/api/dpapi/nf-dpapi-cryptprotectdata) 用于已确认方案中的观察点本机绑定，实现观测见 E-014。原生内部进程表只用于只读交叉检查，不把未公开的结构布局当作正式兼容保证。

## 未决问题

以下保留证据局限。原机升级与完整恢复链、真实 Windows 周期转换、真实 UAC、不同账户、Windows 10 和 macOS 退出路径的延期范围及复验入口以[进度清单](./progress.md#延期待验清单)为准。Windows 1223 首因仍属独立调查。

| 问题 | 下一项区分性工作 | 影响 |
|---|---|---|
| Windows 为什么最初返回 1223，用户状态文件为何变化 | 获取与原生身份维护过程绑定的首个失败证据；不从最终码归责 | 独立调查，不阻塞修复已证实的 AF 持续阻塞机制 |
| 旧记录缺少新资源／启动身份时怎样安全恢复 | 已实施严格 v1 迁移和持久观察点，仍需安装态同机原地升级及真实周期变化验证 | 单测充分／不足证据已覆盖，不能无条件清记录 |
| 实际 UAC、不同账户及 Windows 10 行为 | 在具备隔离条件的目标环境验证；缺少环境明确待验 | 不把历史延期自动变成本需求豁免 |
| 两项启动观测在完整重启、S4 与快速启动下的组合行为 | 先固定同机绑定、失败保护和合成反例，再在可用隔离环境执行真实周期转换 | 同周期读取已观测；完整周期原生验证仍待完成 |

## 决策影响

| 决定 | 依赖证据 | 当前状态 | 重新打开条件 |
|---|---|---|---|
| 聚焦四类恢复缺口及旧版兼容 | E-001—E-007 | 需求／方案已确认，实现已获授权 | 证据要求改变权限／资源所有权边界 |
| 保留未知业务、未知提权保护，不直接清空故障状态 | E-001、E-005、E-006、E-008 | 已确认需求约束 | 获得更强的、归属明确的终态证据 |
| 承接已验证自检修复，不带入无关版本和 Guide changeset | E-010 | 已承接 `8c3d63d9` | 上游已合入等价修复或新的探针契约变化 |
| 不把 1223 原生原因认定为已解决 | E-001、E-009 | 持续开放 | 新现场证据证明具体因果 |
| 按本轮组合验证结果验收 188 | E-019—E-029、2026-12-07 用户明确确认 | 验收通过，指定专项延期，实测结果保持原样 | 后续专项发现新故障或与当前证据不一致 |

## 对账记录

| 日期 | 范围 | 结果 |
|---|---|---|
| 2026-12-01 | 用户确认范围、历史构建、源码差异、归档及新主干 | requirement CONFIRMED；当前仅需求／证据文档，设计与代码尚未落地；原 0.4.3 修复分支保留 |
| 2026-12-01 | 用户确认方案并授权实现、故障对照与新旧诊断契约 | design CONFIRMED；progress IN_PROGRESS，E-012—014 新增实现验证，原生及安装态缺口保留 |
| 2026-12-02 | 0.4.4 发布构建、冻结自检、隔离安装矩阵与 GitHub 发布 | E-016—E-018 已核对，IN_PROGRESS。精确旧版故障安装、用户故障机和目标平台验收仍开放 |
| 2026-12-06 | 188 与 190 集成、远端主干门禁、源码和原生专项 | E-019—E-023。IN_PROGRESS，原验收缺口保留，未合入主干或发布新版本 |
| 2026-12-06 | MAA 探针分类与安装验证输入 | E-024—E-025。原生复验完成，原候选已排除，最终安装矩阵待验 |
| 2026-12-06 | 两次隔离构建及最终候选冻结自检 | E-026。最终制品绑定 `669e83a4` 与临时 Guide r139，安装矩阵及独立校验尚无通过结论 |
| 2026-12-06 | 隔离安装矩阵及第 7 次安装日志 | E-027。14 项通过、2 项超时，未执行生产升级。保留失败运行，后续新候选完整矩阵待验 |
| 2026-12-06 | 运行中升级日志与验证脚本修正 | E-028。正常安装总等待为 600 秒，场景起止、结果和耗时即时输出，未输出命令路径。脚本专项通过，尚未实跑新候选 |
| 2026-12-07 | 新隔离候选、完整矩阵与独立校验 | E-029。16 项通过，独立校验通过。仍为 IN_PROGRESS，未合入主干或发布新版本 |
| 2026-12-07 | 用户确认验收与延期范围 | 按 E-019—E-029 确认本轮验收完成，progress 为 COMPLETED。专项保留待验，合入及推送主干待执行 |
| 2026-12-07 | 主干交付与公开指南 | 本次合并承接 `8d4646de`，相对验证候选仅增加文档记录，复用已有验证。Guide r140 已发布并核对不可变状态及附件摘要；原待验项仍保留 |
