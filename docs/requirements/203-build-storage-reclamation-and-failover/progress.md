# 203 · 构建存储自动回收与跨盘切换进度

## 总体状态

COMPLETED

## 任务列表

- [x] T1 确认需求、技术方案与实现授权，核对主干基线。
- [x] T2 统一容量、回收、候选根选择与配置，补充隔离测试。
- [x] T3 接入开发准备、桌面启动器、Rust 检查和运行时回归。
- [x] T4 衔接打包宿主、跨盘续跑、安装验证与固定写入。
- [x] T5 完善存量盘点、固定项复核和安装验证包退出机制。
- [x] T6 同步脚本、Skill 和规则，核对实际影响并完成 Windows 验证。

## AC 验证

- [x] AC-1 新缓存登记与开发顺序。启动器专用目标和旧目录保护由 test_dev_targets.py、test_placement.py 覆盖。
- [x] AC-2 容量维护与低水位提示。模拟回收到目标或空间仍低但任务可执行两条路径，实机打包准入见日志。
- [x] AC-3 双向切换和单盘行为。test_placement.py 的独立卷、显式限定与 test_package_placement.py 的传递测试。
- [x] AC-4 固定写入、并发和真实释放量。覆盖共享卷、预算二次竞争、固定卷缺口、可回收量与实际释放不符。
- [x] AC-5 只读预览和历史保护。test_discovery.py、test_legacy_cargo.py 和 test_storage.py 覆盖链接、归属、并发与历史候选。
- [x] AC-6 测试包及保护复核。test_release_retention.py 覆盖独立授权、引用、证据、过期与删除重试。
- [x] AC-7 精确跨盘续跑。实机从 C 默认根按报告定位 D 盘候选、C 盘基线，失败后以同一身份续跑。临时构建目录释放后独立验证报告成功。
- [x] AC-8 跨入口与指引一致。开发和回归使用隔离测试，Windows Rust 检查、两盘打包准入和安装容量复核实跑，脚本说明、项目 Rule 与 package-release Skill 已同步。
- [x] AC-9 Windows 项目检查、专项、双盘配置复核及集成复验通过。用户于 2026-12-20 确认验收并要求合入主干、推送远端。

## 实现日志

| 日期 | 完成内容 | 验证或备注 |
|---|---|---|
| 2026-12-19 | 确认需求与设计，进入实现 | Windows，分支 feature/203-build-storage-reclamation-and-failover，origin/main 与 HEAD 均为 892ea20b。仅文档新增，未操作本机历史文件。 |
| 2026-12-19 | T2 容量预估、两盘选择、低水位维护和兼容设置 | build-storage 隔离测试组 81 项通过。新版选盘设置独立于严格校验的旧配置。用户另行明确授权验证后保存本机 C 盘优先、D 盘备用，未授权历史接管与测试包自动淘汰。 |
| 2026-12-19 | T3 开发准备和检查入口 | 启动器使用独立受管编译目录，运行时租约持有程序及身份副本。开发、回归和引导相关 80 项通过，包含与 T2 重合的场景。 |
| 2026-12-19 | T5 盘点与验证制品收尾 | 只读盘点列出受管、历史、授权根和固定保护原因。安装验证包收尾与保护重试测试 28 项通过。未对本机制品执行淘汰。 |
| 2026-12-19 | T6 指引和前端检查 | 项目 adapter sync、doctor 和 Skill 校验通过。Windows 前端 lint、类型检查、216 文件的 1935 项测试与构建通过。 |
| 2026-12-19 | T4 路径与安装验证联调 | 构建入口、工作区与验证专项 135 项通过。并发预算复核后 build-storage 与两组打包路径测试 95 项通过。Windows Rust 全阶段通过。 |
| 2026-12-19 | 实际构建选址 | 初始 C 盘空闲 46,690,910,208 B，打包需 51,539,607,552 B。标准入口回收了已登记的 Rust 检查和打包编译缓存各一个，无跳过或失败，复测 65,508,356,096 B。在 C 盘继续构建，无需改盘。该变化包含同一时段其他程序的影响。 |
| 2026-12-19 | 验证基线 | 0.4.7，工作区覆盖 892ea20b，Guide r153 ca388fe3a4fcf40e56780d50d457512aa0205b51 仅临时应用。installer-contract 要求 full-matrix。C 盘首包 20261219T142940Z-892ea20bb0e7-ca93b667 构建通过，仅用作升级基线。 |
| 2026-12-19 | 缺盘修正 | 隔离配置下不存在的 Z 盘曾使有效盘也无法入选。修正后，实机只读预览验证 C 首选、Z 失联时使用 C，Z 首选失联时使用 D。覆盖两种方向及固定位置要求的专项合计 167 项通过。 |
| 2026-12-19 | 双盘实机联调 | 用 --state-dir 指定 D 盘构建最终候选并按 ID 保护 C 盘基线。回收了 D、C 各一个已登记的空闲打包编译缓存，前后实测分别增加 10,183,426,048 B、7,346,274,304 B，无跳过或失败。自动换盘另由隔离测试验证。 |
| 2026-12-19 | 后端首次检查 | 6,968 通过，12 跳过，6 失败。会话、IM、Python 就绪、超时与图片客户端的六项单独合跑均通过，未修改这些用例。 |
| 2026-12-19 | Windows 全阶段结果 | scripts/check/run.ps1 --stage backend --tb=short --durations=10 在最终代码完整复跑，架构检查、lint、类型检查及 6,978 项测试通过，12 跳过，23 项警告。bilibili_api 退出时有异步清理警告，阶段退出 0。前端 1,935 项通过。Rust 使用独立目录，主库 465 通过、3 忽略，其余组 1、9、29 通过，release 检查通过。独立验证编译缓存经受管入口回收。 |
| 2026-12-20 | D 盘最终候选 | 20261219T152122Z-892ea20bb0e7-cd9b317f，安装器 SHA-256 为 e4a27647a7af6782a578f107a5a33d0b4f9efd4962e0c54ee2a0ace3ec7e9f78。报告位于 D:/agent-friend-builds/package/work/4aa1f81a6164/be3c975fd4f9/installer-smoke-reports/build-20261219T152122Z-892ea20bb0e7-cd9b317f.json。工作目录在 D，安装器和符号仍在 C。 |
| 2026-12-20 | 续跑与输入核对 | 原共享 Guide checkout 前进，首次 installer-smoke 在安装前按预期拒绝不一致的 HEAD。用同一仓库独立检出 r153，复核远端 tag、精确提交和 17 文件快照 f64203a21defb14270083f08fa1be0afe64d50af049b28a806cb300da0a40276。重试仅提供原构建报告，不指定 state-dir，找回 D 盘候选和 C 盘基线。C 盘安装预留 3,762,092,876 B，D 盘报告预留 16,777,216 B。 |
| 2026-12-20 | 第一轮隔离安装 | 同一报告目录下 smoke-20261219T152122Z-892ea20bb0e7-cd9b317f.json 保留 15/16 通过的结果。running_shell_upgrade 未能关闭基线程序。对应的安装日志后缀 134421721009897813-49360.log 记录 preinstall 返回 32 和 restart_manager_list_failed 234。未改动的安装助手第二次 RmGetList 仍返回 ERROR_MORE_DATA 时中止，未进入安装写入。使用同一候选和基线复核这一时序，无重建。 |
| 2026-12-20 | 第二轮隔离安装 | smoke-20261219T152122Z-892ea20bb0e7-cd9b317f-20261219T172454186360Z.json 的 16 项全部通过，包含 running_shell_upgrade。此次未重现 234，未修复该独立问题。两套工作目录由脚本按 ID 回收。installer-smoke-verify 对原始安装器、精确 ID 和新报告校验通过，临时 Guide 检出已清理。未运行交互式语言选择、生产升级或发布。 |
| 2026-12-20 | 配置和保留复核 | 已按授权执行 scripts/build-storage/run.ps1 configure --fallback-root D:\agent-friend-builds。status 回读 C 默认、D 备用，低水位 60 GiB、回收目标 80 GiB、共享预算 80 GiB。package plan --purpose all 确认 C 需 48 GiB，备用为 D 需 40 GiB 且 C 仍需 8 GiB，两种均可用。专项重跑 167 通过。约 01:30 实测 C 余 62.2 GiB、D 余 80.9 GiB，受并发活动影响。 |
| 2026-12-20 | 保护边界 | 本次未新增人工固定项，清单中的 5 个历史固定项保留。受管缓存逻辑大小约 34.4 GiB，未测的历史条目不计作可释放量。未接管历史目录，未开启测试包自动淘汰。artifact-close-validation 实机预览正确匹配两盘身份，applied=false。旧 0.1.7 的 4 项异常制品保持保护。 |

## 合入复核与验证边界

- 2026-12-20 将功能分支快进至 102fc651，集成 204、205。新增 4 个提交涉及对话、消息阶段和通知及相关测试和说明，与 203 的 58 个文件无交集。公开指南 727d9cd 的产品基线 6b21100a 和主干源码树一致。203 仅涉及开发、构建及验证，不改变安装用户的操作、数据和排错方式，无需更新公开知识。
- Windows 再次执行 `scripts/check/run.ps1 --plan --base origin/main --affected-platform windows`，选中 backend、frontend、rust。前端全阶段通过，216 个文件、1,937 项测试。后端通过架构检查、lint、1,220 个文件类型检查。复用原全量中未受影响的结果，组合复验覆盖 scripts/build-storage、scripts/package、scripts/check、桌面压力和开发租约测试及上游变更的 11 个后端测试文件，1,193 通过、1 跳过。项目 adapter doctor 通过。
- 892ea20b 和 102fc651 的 frontend/src-tauri 树相同，复用 Windows Rust 全阶段结果。installer-contract 仍为 full-matrix。主干增量未改动安装器、验证协议、构建脚本或冻结收集机制，保留原 203 候选的 16/16 及独立核验证据。构建输入有变化，原报告只对应上文的确切安装器，本次未构建或发布集成后的安装包。
- 本机仅验证 Windows。双端脚本已做语法检查。macOS / Linux 原生环境未运行，可在对应主机执行 `./scripts/test/run.sh scripts/build-storage scripts/package/test_package_placement.py tools/tests/test_dev_runtime_guard.py`，核对单根默认、指定备选、固定写入及租约保护。
- 双盘配置已在本机保存，仅接入新逻辑的工作树可以读取。
