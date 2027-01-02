# 桌面构建、安装与版本更新

**有更新入口的 Windows x64 公开稳定安装版**可从设置或对话发起更新，也可开启自动更新。还没有入口的旧版需要先手动安装一次。判断“我已经更新了吗”要分别核对三件事。公开 Release 说明发布了哪个版本，安装事务记录说明这台机器成功安装了哪份构建，桌面壳与服务的身份说明它们正在运行哪份代码。公开指南可以独立更新，指南变新不会改变桌面版本。

## 开发环境能验证到哪一步？

[Windows 开发入口][dev-win]和 [macOS、Linux 开发入口][dev-sh]默认启动 Tauri，桌面壳按[源码启动策略][source]从项目根运行 Bridge 和语音服务。[开发实例租约][py:RuntimeManager.status]有助于定位工作树，实际加载的代码和浏览器模式的验证范围见[开发运行环境][development]。开发服务可用仍无法证明安装载荷完整。

完整的安装包构建和验证目前仅支持 **Windows x64**，构建主机也须满足这一条件。`scripts/package/run.*` 的[调度入口][dispatch]按源码来源选择工作树，再进入下列流程。

1. [冻结运行时][py:_build_runtime]时先核对[依赖分类][py:validate_frozen_runtime_dependency_policy]，按 [PyInstaller 配置][spec]把 Python 入口和构建身份冻结到可执行文件。[暂存阶段][py:_stage_runtime]补齐记忆模型、受管执行环境、原生工具等资源，在组装后的目录运行 [doctor 与能力检查][runtime-entry]，再启动冻结的 Bridge 和语音服务核对就绪结果。源码环境能导入某个模块，仍可能漏掉冻结时需要的动态导入或资源。
2. [组装载荷][py:_stage_payload]时把运行时和初始形象资源放在一起，写入构建身份和逐文件清单。[安装包构建][py:_build_installer]再编译前端、安装助手与桌面壳，生成当前用户的 NSIS 安装器，并复核壳内嵌入的前端和维护助手。仅验证冻结能力时无需生成安装器，完整构建已包含冻结验证。
3. [构建目录管理][py:resolve_package_roots]把可再生成的工作目录和制品库分开，二者均在仓库外。[归档][py:publish_installer]校验安装器、SHA-256 文件与 `release.json` 后将临时目录改名，已有制品目录拒绝覆盖。原生调试符号按安装身份和构建 ID 单独归档，不随安装包公开。[本机测试包保留策略][py:Retention.inventory]单独管理，默认不自动淘汰，正式包与符号不在清理范围。

## 哪份候选可以交付？

[项目版本][py:read_project_version]要求 Tauri、前端、Cargo 清单与锁文件一致。产品版本按 SemVer 判断升级、同版修复和降级。[构建身份][py:build_identity]另记 build ID、源码提交和摘要、工作树修改状态、构建模式、分发种类与安装身份。同版本可以有多次构建，不能按 build ID 排新旧。

| 用途 | 来源和可交付范围 |
| --- | --- |
| 本机验证 | `local-test` 可在[独立检出][py:package_checkout]中包含未提交改动，产物仅供本机。它仍可使用日常安装身份 `production`。隔离验证使用 `installer-smoke`，单独分配程序根、注册表项、数据、设置、日志、凭据命名空间和服务端口。 |
| 定向内测 | 正式 `trusted-beta` 要求干净的工作树，按已配置的目标稳定版、UTC 日期和序号[派生预发布版本][py:next_trusted_beta_version]。包内含敏感凭据，仅限指定可信接收者，禁止公开。 |
| 公开稳定版 | `release` 要求工作树干净且 HEAD 与[本次抓取的远端主干][py:fetch_release_main]精确一致，在固定提交的独立工作树构建，普通分发包不携带内测凭据。制品保留 `source.main_at_build`。主干随后前进不改变原包的来源。 |

[公开指南][skills]有独立的不可变 Release。构建流程选取与产品版本兼容的已发布指南，并绑定受管 Guide 仓库可在远端核实的精确提交和快照摘要。本机与隔离验证在独立检出中[临时应用并恢复][py:transient_baseline]，已有未提交的受管快照修改会阻止覆盖。可分发包只接受[产品仓库已提交且一致的离线快照][py:require_committed_baseline]。日常发布指南不改这份快照。

## 哪些验证能复用？

[变更影响分类][py:checkout_installer_impact]给出交付前的最低等级。[实际等级][py:_effective_package_verification_level]取代码影响、构建事件和显式要求中的最高值。开发与排查先用源码、组件、原生专项或 Tauri dev。只有明确需要新包，或当前问题需要冻结或安装态独有证据且已有候选不足，才提前构建。其余验证集中到最终候选。

| 等级 | 对应证据 |
| --- | --- |
| `standard` | 普通业务和界面改动按影响做源码检查，默认无需构建。 |
| `package-sensitive` | 冻结依赖、动态加载或资源收集等变化需要真实暂存目录中的 doctor 和能力验证。只涉及冻结时可止于运行时。 |
| `full-matrix` | 改变安装状态转换或构建公开稳定版，需[完整隔离矩阵][py:run_smoke]。按候选核对适用的安装、覆盖、迁移和失败恢复场景。 |

隔离矩阵先核对与生产身份无冲突及磁盘空间，默认用同一候选提供经校验的测试夹具。[验证输入 v2][py:build_installer_verification_inputs]分开记录构建与验证协议。

- `packageInputSha256` 绑定经 Git 规范化的构建输入及工具链、平台环境。变化后原候选无法代表当前输入。Git 提交号和源码追溯摘要都不能代替它。
- 仅 `verificationProtocolSha256` 变化时，旧报告失效。原候选、构建报告和必要夹具仍完整且校验通过，可以在原候选上重跑矩阵。
- 两者匹配时，[报告复核][py:verify_smoke_report_for_reuse]还核对指定候选的 build ID、安装器内容、制品清单、生产隔离和必需场景。需要完整矩阵的生产构建会在生成安装器前复核隔离报告。公开稳定版把隔离矩阵摘要写入自己的清单，生产包有独立的 ID 和摘要。

隔离结果不覆盖用户机器上的真实升级、交互式语言选择或其他平台。按[验收边界][integrity-rule]，真实生产覆盖还需核对本机安装与目标候选，并有针对该次操作的明确授权。

## 哪些发布内容能让客户端识别新版？

稳定版构建用[同一份用户说明][py:parse_release_notes]生成发布页正文和更新清单中的目标版本摘要。按[发布约定][release-policy]，从同平台、同渠道上一交付版写起，说明实际使用变化、操作要求和限制。若上一公开版更早，额外标明补充区间。源码差异、构建身份、校验数据与验证范围放在折叠附录中。修订历史正文保留已签名的摘要快照。

[正式打包][py:write_updates]在安装器字节确定后签名，再对包含版本、构建 ID、安装器地址、大小、摘要和签名的 `latest.json` 单独签名。私钥只在发布机使用。发布前用可信公钥[离线复核][py:verify_stable_release]原始主干来源、Guide 基线、矩阵摘要、安装器校验文件与符号归档，并[核对两份签名和说明][py:verify_updates]。标签须指向打包提交。公开附件只有安装器、校验文件、更新清单和两份签名。`release.json` 与调试符号留在本地。旧制品缺少这些证据时，不能直接作为可更新版本发布。

## 发布以后，什么时候会自动安装？

[桌面宿主][updates]仅对已核实的 `production` 普通正式稳定版启用更新，要求内置公钥和可用的本机更新记录。即使使用日常安装身份，本机测试包和定向内测也不参与。设置和[对话请求][external]读取同一份宿主状态。自动更新默认关闭，主动告知是另一项偏好。

1. **检查与准备。** 宿主启动后和运行期间定期[检查固定发布源][feed]。清单通过验签、产品、平台、渠道与版本检查后，才接受严格高于本机版本的候选。检查失败不能解释为已经最新。开启自动更新或收到本次安装请求后，宿主[下载并校验安装器][cache]。下载中断或校验失败的文件不能执行。
2. **选择时机。** [安装调度][install]在启动开放输入前可使用已准备的包，不等待网络。进入日常使用后，自动安装要求持续锁屏、外接电源及窗口和服务均允许重启。未就绪时推迟，解锁或条件失效时撤销等待。手动请求不要求锁屏，仍须保护进行中的工作和未保存输入。运行期间的交接见[桌面运行时][desktop]。
3. **交给安装器。** [交接进程][worker]核实宿主与已锁定的安装器。磁盘记录仅用于恢复，必须收到本次宿主最终确认并等它退出，才能再次核验并静默启动安装器。重启依据安装事务和当前程序身份。记录失败的目标不会循环自动重装，用户可以手动重试。

**断网后还会重启吗？** 宿主只从 GitHub Releases 获取更新。每一跳都重新核实目标并遵循[本机代理和例外][update-network]。没有代理时直连，代理出错时不绕过。处于计费网络或费用未知时暂停自动下载，用户可以明确允许在当前网络继续。切换网络后重新判断。

[续传][transfer]只复用同一候选的进度，完整文件仍需验签。手动重启许可从点击设置按钮或确认对话回复送达起最多有效 30 分钟。查询、重复请求、继续或重试下载都不会延长许可。超过时限或重开 AF 后，旧许可失效。先前开启的自动更新仍按启动或锁屏条件独立判断，遵守[本次运行的暂停和取消约束][desktop]。

**刚才要求的更新去哪了？** [宿主快照][update-state]分别保留本次进程内当前或最近一笔手动请求、候选下载进度和已核实的安装结果。对话和设置能查到同一请求的版本、状态和原因。授权等待、暂缓或取消不会写成安装器失败，之后的自动等待也不覆盖这次请求的结果。正式交接后不再接受取消。新进程按下面的安装历史与实际运行身份核实结果。

## 覆盖安装到哪一步才算成功？

[本机安装计划][py:_production_install_plan]读取当前用户的注册表、活动回执和构建身份，核对程序根、版本与摘要。记录矛盾时停止判断。隔离矩阵另有旧版固定目录升级场景。若注册表已有安装记录而缺少活动回执，计划不能将它视为首次安装。

[安装器模板][py:_apply_nsis_template_overlay]在交互安装时始终显示语言选择，默认简体中文，可选英文。历史选择只作预选，静默安装跳过选择。随后由 [NSIS 安装钩子][hooks]和 [Rust 安装助手][helper]分步交接。

1. **确认目标。** 安装器在停进程、建立事务之前按已登记版本拒绝降级。同一安装身份只管理一个程序根。助手先处理目标根中未完成的事务。换目录需要明确迁移意图，新旧根不能嵌套，目标除受保护内容外须为空。助手依据程序路径、活动清单和文件占用信息确认可关闭的进程。无法确认的占用会阻止安装。
2. **保存恢复依据。** 助手保存原桌面程序、活动回执、注册表和快捷方式等状态，记录升级前版本。程序根迁移保留用户数据、设置、日志和凭据的位置。
3. **切换活动载荷。** 安装器将载荷写到 `packages/<buildId>`。助手验证清单和文件，原子替换 `active-install.json`。回执记录安装身份、构建 ID、载荷相对路径、身份和清单摘要及事务 ID。迁移时旧程序根先改名保留，安装器处理快捷方式与自启。
4. **提交。** 助手复核活动载荷，在事务记录写入 `committed`，随后补入版本历史并清理备份。清理旧载荷失败可以留待后续处理。

**恢复以事务提交状态为准。** 失败或取消时安装器尝试回滚。安装进程中断后，助手会在再次安装时检查目标根内的 `.installer-transactions`。未提交时按快照恢复旧入口与回执，必要时还原迁移源。已提交时继续补写历史、清理备份。若同一根下有多个已建立的事务，助手停止自动恢复。这里的回滚限于记录的安装状态，不保证撤销所有外部写入，也不提供安装成功后任意降版的能力。

启动时，[桌面壳][install-contract]核对自身内嵌身份、活动回执和载荷清单，逐文件校验后再复核回执。身份或文件不符时拒绝使用该载荷，不回退到旧固定目录。[服务管理器][supervisor]还会核对[服务就绪身份][py:readiness_identity]。运行进程归属和各阶段能证明的事实见[桌面运行时][desktop]。

无论从应用内发起还是手动运行安装器，[宿主][updates]都要等本机历史确认版本前进、预期服务就绪并再次核实运行身份后，才记录升级成功。受理请求、下载完成或安装进程退出都不足以证明成功。首次安装、同版修复和失败回滚不会产生新的升级成功事件。

## “这次更新了什么”依据哪两个版本？

[本机版本历史][history]在升级前验证旧回执和载荷。同版本修复沿用最近一次成功升级前的版本。历史还未补写时，运行时只从与活动回执匹配的已提交事务恢复。首次安装、证据不足、分发种类不兼容分别保留相应状态。

[`get_product_info`][product-tool] 的 `versions` 只读取[本地事实][py:runtime_product_info]。[`changes` 查询][py:ProductInfoService.query]仅在前后都是可信的公开稳定构建且区间已知时，汇总高于旧版、截至当前版本的变化。例如从 0.4.0 跳到 0.4.2，区间包含 0.4.1 和 0.4.2。同版修复后仍查这段。[可用更新查询][py:ProductInfoService.available_changes]从当前版本算到宿主查到的目标版本，首次安装也能查询。

两条路径共用[公开发布记录][py:GitHubProductReleases.fetch]和缓存，先[提取适用的用户正文][py:user_release_body]再应用长度限制。新版跳过技术附录，未分区的历史正文按原文读取。边界或正文缺失、版本重复、结果截断和网络失败都会标记资料不完整或不可用，过期缓存注明来源。目标版摘要不能代替整个升级区间。

设置里的“上次更新”先显示本机已有的说明。手动运行安装包可能没有下载缓存，旧版留下的成功记录也可能缺少说明。宿主确认升级后或重读这类记录时，通过 [Bridge][installed-notes] 在后台查询同一区间的用户摘要。返回的前后版本和当前构建必须与本机记录相符，[宿主才保存说明][update-state]。补齐说明沿用原来的成功事件，不会再次提醒、下载安装包或重启。

完整的区间摘要随升级记录保存，重启可以离线查看。资料不全时保留已有说明，没有可用说明时仍可打开对应版本的发布页。后续检查更新或 Bridge 重新启动时可以[再次补查][notes-refresh]，下载进度变化不会反复触发联网。

## 可复查的回归

- [打包测试][package-tests]、[来源固定][stable-tests]和[指南基线][guide-tests]覆盖错误来源、临时基线恢复、过期前端嵌入和旧制品复核。
- [发布说明][notes-tests]、[签名与附件][update-tests]和[下载校验][download-tests]覆盖说明分区、清单与安装器的一致性、来源和内容不符时的拒绝。
- [安装契约][contract-tests]和[矩阵测试][smoke-tests]覆盖版本关系、身份隔离、指纹变化、报告错配及缺失场景。安装助手与桌面壳的 Rust 测试随对应实现维护。
- [版本查询测试][history-tests]覆盖跨版本、首次安装、缺失历史、离线缓存和非公开构建。

[dev-win]: ../../../scripts/dev/run.ps1
[dev-sh]: ../../../scripts/dev/run.sh
[source]: ../../../frontend/src-tauri/src/runtime_services/source.rs
[desktop]: desktop-runtime.md
[py:RuntimeManager.status]: ../../../scripts/dev/runtime_guard.py
[dispatch]: ../../../scripts/package/dispatch.py
[py:_build_runtime]: ../../../scripts/package/run.py
[py:validate_frozen_runtime_dependency_policy]: ../../../scripts/package/dependency_policy.py
[spec]: ../../../scripts/package/windows/agent_friend_runtime.spec
[py:_stage_runtime]: ../../../scripts/package/run.py
[runtime-entry]: ../../../scripts/package/runtime_entry.py
[py:_stage_payload]: ../../../scripts/package/run.py
[py:_build_installer]: ../../../scripts/package/run.py
[py:resolve_package_roots]: ../../../scripts/package/paths.py
[py:publish_installer]: ../../../scripts/package/releases.py
[py:Retention.inventory]: ../../../scripts/package/release_retention.py
[py:read_project_version]: ../../../scripts/package/versioning.py
[py:build_identity]: ../../../scripts/package/install_contract.py
[py:package_checkout]: ../../../scripts/package/source_checkout.py
[py:next_trusted_beta_version]: ../../../scripts/package/versioning.py
[py:fetch_release_main]: ../../../scripts/package/source_checkout.py
[skills]: skills.md
[py:transient_baseline]: ../../../scripts/package/guide_baseline.py
[py:require_committed_baseline]: ../../../scripts/package/guide_baseline.py
[py:checkout_installer_impact]: ../../../scripts/package/install_contract.py
[py:_effective_package_verification_level]: ../../../scripts/package/run.py
[py:run_smoke]: ../../../scripts/package/installer_smoke.py
[py:build_installer_verification_inputs]: ../../../scripts/package/install_contract.py
[py:verify_smoke_report_for_reuse]: ../../../scripts/package/installer_smoke.py
[py:verify_stable_release]: ../../../scripts/package/releases.py
[py:parse_release_notes]: ../../../scripts/package/release_notes.py
[py:write_updates]: ../../../scripts/package/update_artifacts.py
[py:verify_updates]: ../../../scripts/package/update_artifacts.py
[updates]: ../../../frontend/src-tauri/src/app_updates/mod.rs
[feed]: ../../../frontend/src-tauri/src/app_updates/download.rs
[update-network]: ../../../frontend/src-tauri/src/app_updates/network.rs
[transfer]: ../../../frontend/src-tauri/src/app_updates/transfer.rs
[cache]: ../../../frontend/src-tauri/src/app_updates/download/cache.rs
[install]: ../../../frontend/src-tauri/src/app_updates/install.rs
[worker]: ../../../frontend/src-tauri/src/app_updates/handoff/worker.rs
[external]: external-services.md
[integrity-rule]: ../../../.cursor/rules/windows-installer-integrity.mdc
[release-policy]: ../../../.cursor/skills/package-release/SKILL.md
[py:_production_install_plan]: ../../../scripts/package/run.py
[py:_apply_nsis_template_overlay]: ../../../scripts/package/run.py
[hooks]: ../../../scripts/package/windows/nsis-hooks.nsh
[helper]: ../../../frontend/src-tauri/src/bin/agent-friend-installer-helper.rs
[install-contract]: ../../../frontend/src-tauri/src/install_contract.rs
[supervisor]: ../../../frontend/src-tauri/src/runtime_services/supervisor.rs
[py:readiness_identity]: ../../../runtime_config/src/runtime_config/build_identity.py
[history]: ../../../frontend/src-tauri/src/install_contract/version_history.rs
[installed-notes]: ../../../agent_bridge/src/agent_bridge/app_updates/routes.py
[update-state]: ../../../frontend/src-tauri/src/app_updates/state.rs
[notes-refresh]: ../../../frontend/src-tauri/src/app_updates/services.rs
[product-tool]: ../../../agent/src/agent/tools/builtin/product_info/tool.py
[py:runtime_product_info]: ../../../runtime_config/src/runtime_config/product_info.py
[py:ProductInfoService.query]: ../../../agent/src/agent/product_info/service.py
[py:ProductInfoService.available_changes]: ../../../agent/src/agent/product_info/service.py
[py:user_release_body]: ../../../agent/src/agent/product_info/releases.py
[py:GitHubProductReleases.fetch]: ../../../agent/src/agent/product_info/releases.py
[package-tests]: ../../../scripts/package/test_package.py
[stable-tests]: ../../../scripts/package/test_stable_release.py
[notes-tests]: ../../../scripts/package/test_release_notes.py
[update-tests]: ../../../scripts/package/test_update_artifacts.py
[download-tests]: ../../../frontend/src-tauri/src/app_updates/download/tests.rs
[guide-tests]: ../../../scripts/package/test_guide_baseline.py
[contract-tests]: ../../../scripts/package/test_install_contract.py
[smoke-tests]: ../../../scripts/package/test_installer_smoke.py
[history-tests]: ../../../agent/tests/test_product_info.py
[development]: development.md
