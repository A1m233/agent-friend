---
name: package-release
description: 在 agent-friend 项目中管理桌面产品版本、构建 Windows 安装包、发布或更新产品 GitHub Release 及 changelog，并管理打包工作区。Use when 用户要求打包、查询或设置产品版本、发布或更新产品 Release / 变更说明、管理打包缓存或制品，或 frozen-runtime-packaging Rule 明确调用 runtime-only 验证时使用；不因单纯 commit、merge、push 或已完成验收触发，Guide 知识库发布由 maintain-agent-friend-guide 负责。
---

# Package Release

本地版本、制品路径和构建约束以 `scripts/package/run.*` 的输出及其校验的 manifest 为准；远端发布状态以产品仓库的 GitHub Release 为准。不要自行拼接制品路径、重写版本比较算法、搜索替换版本字段，或运行裸 `pnpm tauri build` 冒充完整产品安装包。

先按请求选路径。只发布已有安装包、更新 Release 或整理 changelog 时，直接进入“产品 GitHub Release 与变更说明”；这些动作本身不要求重新打包、升级版本、刷新 Guide baseline 或执行安装验收。发布已有正式包仍须核对原构建的完整矩阵和制品证据，不能仅凭主干来源记录认定验证通过；缺失时停止发布，不能把“无需重跑”解释为免除验证。

## 入口

Windows 使用：

```powershell
.\scripts\package\run.ps1 version-status
.\scripts\package\run.ps1 release-verify --path <EXACT_RELEASE_DIRECTORY> [--releases-dir <ROOT>]
.\scripts\package\run.ps1 workspace-status [--scan]
.\scripts\package\run.ps1 workspace-gc [--scan] [--apply]
.\scripts\package\run.ps1 artifact-status
.\scripts\package\run.ps1 artifact-configure [--automatic on|off] [--keep-count N] [--keep-days N] [--apply]
.\scripts\package\run.ps1 artifact-adopt --path <EXACT_DIRECTORY> [--apply]
.\scripts\package\run.ps1 artifact-pin --path <EXACT_DIRECTORY> --reason <REASON>
.\scripts\package\run.ps1 artifact-unpin --path <EXACT_DIRECTORY>
.\scripts\package\run.ps1 artifact-gc [--apply]
.\scripts\package\run.ps1 artifact-retry --path <EXACT_DIRECTORY> [--apply]
.\scripts\package\run.ps1 plan [--purpose <STEP>] [--state-dir <PATH>] [--releases-dir <PATH>]
.\scripts\package\run.ps1 version-set <semver>
.\scripts\package\run.ps1 trusted-beta-configure <next-stable-semver>
.\scripts\package\run.ps1 installer-contract
.\scripts\package\run.ps1 installer-smoke-build --guide-repo <PATH> --guide-commit <SHA>
.\scripts\package\run.ps1 installer-smoke --guide-repo <PATH> --guide-commit <SHA> --smoke-build-report <PATH>
.\scripts\package\run.ps1 installer-smoke-verify --guide-repo <PATH> --guide-commit <SHA> --smoke-report <PATH> --candidate-build-id <ID> --candidate-installer <PATH>
.\scripts\package\run.ps1 all --release --guide-repo <PATH> --guide-commit <SHA> --smoke-report <PATH>
.\scripts\package\run.ps1 all --trusted-beta --guide-repo <PATH> --guide-commit <SHA> [--verification-level <LEVEL>] [--smoke-report <PATH>]
.\scripts\package\run.ps1 all --local-test --guide-repo <PATH> --guide-commit <SHA> [--trusted-beta] [--verification-level <LEVEL>] [--smoke-report <PATH>]
```

macOS/Linux 使用同语义的 `./scripts/package/run.sh`。当前真正的 installer 构建只支持 Windows x64；版本命令不需要启动桌面端。

## 公开稳定版的源码来源

**公开稳定版必须从本次正式构建开始前，成功刷新得到的最新远端 `origin/main` 精确提交构建。** 本节拥有稳定版的源码来源规则；`dev-workflow` 负责待发布变更的验收、合入与推送。`local-test`、安装矩阵候选和 `trusted-beta` 不受本节的主干来源限制，继续遵守各自渠道规则。

- 待发布修复、产品版本及 Guide baseline 必须已经包含在远端主干。缺少任何一项，先完成现有交付流程；不得为了通过门禁，悄悄改打没有包含本次修复的主干。发布请求不等于需求验收通过，也不自动豁免合入条件。
- 标准入口在创建构建工作区、安装依赖或冻结 runtime 前执行远端刷新；失败就停止，不使用缓存的 `origin/main`。调用者的干净源码 `HEAD` 必须等于本次刷新得到的完整 SHA；只叫 `main`、只提交未推送、落后主干或仍有分支独有提交，都不能满足条件。分支名不作为依据，精确匹配的 detached checkout 也可使用。
- 隔离构建只检出固定提交，不携带工作区 overlay。单次构建开始后主干前进不改变本次输入；新的正式构建命令重新刷新，`--reuse-build-id` 必须与本次固定提交和 Guide 输入匹配，不能跨提交复用或改写原来源。
- 正式制品在 `release.json` 的 `source.main_at_build` 记录远端、ref、完整提交和刷新时间，提交必须等于 `source.commit`。新发布或替换稳定版安装包前，运行 `release-verify` 核验实际制品、校验文件、符号归档与来源，并把 Release tag 绑定到该源码提交。不得把分支测试包改称正式包，或手工补写来源凭据。
- `version-status` 只做本地预检，其 `formal.ordinary.main_check=not-checked` 不代表远端来源已通过。历史制品仍可用于版本占用和历史查询；缺少来源证据时不能新发布。只修改历史 Release 正文或补 changelog 不追溯要求重建。

## 首次实际构建的共同前置

本节由 `runtime-only` 与安装包工作流共同使用；在第一次执行任何实际构建（包括 `installer-smoke-build`）前完成。`version-status`、`version-set`、`trusted-beta-configure`、`installer-contract`、`workspace-status` 和 `workspace-gc` 等只读/配置动作不触发。

源码验证由 `dev-workflow` 负责：核对精确构建提交及其相对已刷新、可信 `origin/main` 的变化，复用主干和本次任务已通过且输入、平台、环境与配置未变的结果。仅因开始打包、切换到隔离构建工作树或进入正式包阶段，不重跑前端、后端、Rust 全量检查。新增变化只补受影响验证；Guide baseline 纯内容同步执行 `frozen-runtime-packaging` 的内容专项。基线失败、来源不明或验证条件变化时不沿用旧结果。此复用不替代新制品的内置检查与安装矩阵证据。

自动显式调用 `maintain-agent-friend-guide` 的 `package-baseline` 模式，完成只读知识检查并解析最新兼容、已发布且 immutable 的 Guide checkout、commit 与 snapshot；不要再询问用户是否进入该流程。把返回的 checkout 和 commit 作为 `--guide-repo`、`--guide-commit` 传给每次 `runtime-verify`、`runtime`、`installer`、`all`、`installer-smoke-build`、`installer-smoke` 和 `installer-smoke-verify`；内部 candidate 子构建通过受校验 receipt 继承，不自行重新选择版本。自动入口不授权修改公开知识、创建 release 或提交产品仓库；发现公开内容需要更新时只报告。

- `local-test` 与 installer smoke 的 baseline 是临时打包输入。标准 package 入口从调用者的源码（含未提交内容）创建独立工作树和 Python 环境，临时 Guide 仅在该工作树内应用；无关 dirty 必须原样保留，Guide 管理路径预先 dirty 时 fail closed。Agent 不直接运行持久化 `sync`，也不在收尾时留下 baseline overlay。
- stable release 与可分发 trusted-beta 只接受已经提交的精确 baseline。package runner 发现不匹配时在构建前返回 `baseline-update-required` 且不修改工作树；随后只有在当前 Git 授权覆盖时，才在任务自有分支用 maintainer `sync` 生成独立 baseline changeset。trusted-beta 完成提交后从 clean commit 重新构建；stable release 还须完成合入与推送，再按“公开稳定版的源码来源”重新固定远端主干。

同一任务内按 `product_state_summary + package:<channel>` 去重 Guide 检查与 baseline 刷新：相同产品 HEAD、tracked diff、untracked 文件集合/内容和相同渠道已经检查或维护后，不重复执行；产品状态实质变化后重新检查。用户直接要求检查或更新知识时直接进入 maintainer Skill。

## 仅验证冻结 runtime（runtime-only）

由 `frozen-runtime-packaging` Rule 明确要求验证打包敏感变更时，使用本路径；用户只要求构建 runtime 时也保持这一范围。它不进入下方安装包工作流，不修改版本、不构建 installer、不安装或发布。

1. 确认 Windows x64 环境和 Rule 要求的受影响源码检查结果；运行 `version-status`、`installer-contract` 核对源码状态、打包目录与验证等级，不降低脚本给出的 floor。
2. 完成“首次实际构建的共同前置”，取得本次验证的精确 Guide 输入，再执行：

   ```powershell
   .\scripts\package\run.ps1 runtime-verify --local-test --verification-level package-sensitive --guide-repo <PATH> --guide-commit <SHA>
   ```

3. 以 staging 后 doctor 和 frozen capability smoke 为结果，回报 build ID、持久验证报告、精确版本与验证状态，然后返回原任务。纯验证成功后中间 runtime 会回收，不把已经删除的 runtime 路径作为交付物；需要稍后继续 installer 时明确使用保留型 `runtime`。若代码 floor 另要求 `full-matrix`，说明本次 runtime 证据只覆盖冻结能力，剩余安装器验收仍由原工作流按 `windows-installer-integrity` Rule 处理，不能把本路径当成完整验收。

## 安装包工作流

1. 先运行 `version-status` 和 `installer-contract`，向用户展示项目稳定版本、源码 dirty 状态、本机最新正式版本、trusted-beta 目标与下一自动候选版本、正式制品可构建状态、脚本解析出的目录、`impact.packageRequired`、`impact.minimumVerificationLevel` 和 `verificationInputs.packageInputSha256`。不要自行降低脚本给出的最低等级。若当前目标包含安装到本机 production，必须在任何实际构建前按同一渠道参数运行 `production-install-plan`；它读取真实安装注册表、active receipt 与 build identity，确定 `absent / upgrade / repair / downgrade-blocked`。不得用 `version-status` 的制品库版本代替真实安装身份。
2. 产品稳定版本仍只接受用户明确给出的 SemVer，通过 `version-set` 同步。可信内测每个开发周期只配置一次用户明确给出的下一稳定版本：`trusted-beta-configure <next-stable-semver>`；脚本随后自动生成单调递增的 `<target>-beta.<UTC YYYYMMDD>.<sequence>`。目标缺失或过期时询问用户，不自行选择 major/minor/patch，也不联网查远端版本。
3. 独立判断是否需要产包。一级改动默认不自动打包；只有用户要求测试包、AC 要求真实安装、准备交付用户或 release 时才产包。二级/三级代码改动即使用户没有要求分发包，也必须在合入前构建验证 candidate。然后根据用户意图选择渠道：
   - 正式公开发布：只有用户明确要求 release 时使用 `all --release`；先满足“公开稳定版的源码来源”，再由脚本验证稳定项目版本、clean worktree、版本与不可变制品门禁。裸 `all` 不是有效构建意图。
   - 可信内测分发：用户明确要求给可信测试者使用时使用 `all --trusted-beta`，不得加 `--local-test`；脚本从已配置目标自动分配预发布版本。提醒安装包可被提取长期凭据、不得公开发布。
   - 本机验证未提交代码：`all --local-test`；不得把 dirty 的 release/trusted-beta 静默降级为 local-test。只有验证凭据封装本身时才组合 `--local-test --trusted-beta`，该产物仍不可分发。
4. 先完成“首次实际构建的共同前置”，再按最低验证等级执行：
   - `standard`：如果决定产包，执行一次标准完整构建及其内置确定性检查；普通需求未要求包时不打包。
   - `package-sensitive`：合入前至少构建真实 frozen candidate，并以 doctor/capability smoke 为证据；用户需要完整包时再继续 installer。语义上需要但脚本未自动识别时用 `--verification-level package-sensitive` 升档。
   - `full-matrix`：先确定是否已有当前工作流明确记录且指纹匹配的 smoke report；不得搜索或猜测“最近报告”。已有报告时交给 production `installer|all --smoke-report <PATH>` 的门禁校验并复用，不重复构建 smoke candidate 或重跑矩阵。无匹配报告时运行 `installer-smoke-build` → `installer-smoke` → `installer-smoke-verify`，三个步骤都传入本次 package-baseline 的同一组 `--guide-repo` / `--guide-commit`，确保构建和验证重算的是同一 package input。默认只构建一次 candidate 并由它提供受校验 fixture；只有显式给出已验证 baseline build ID 时才复用历史 baseline。矩阵覆盖升级/修复、降级拒绝、目录漂移/迁移/回滚、进程占用、失败恢复和身份错配。stable release 自动升到该级，必须具有匹配的完整矩阵证据，不要求重复执行已被门禁确认可复用的验证。
   - 安装器语言发生变化时，`installer-contract` 必须报告交互式 selector 为 `always`。可见 UI 验收同时覆盖无历史语言与已保存 English 的身份；仅在全新隔离身份看到一次 selector，不能证明真实产品升级仍允许选语言。
5. 调用脚本完成目标构建。准备安装到当前机器时，production `installer|all` 必须附带 `--for-current-install`，让脚本在创建 build workspace 和冻结 runtime 前重新执行同一安装计划并 fail closed；`--trusted-beta --local-test` 使用受治理的下一 beta 版本，`--local-test` 只改变可发布性，不得把候选版本降回项目稳定版本。脚本计算 `effective_verification_level=max(代码 floor, release floor, 用户升档)`；用户传入较低等级不会降档。`full-matrix` production `installer|all` 必须传入已验证的 `--smoke-report <PATH>`。打包 smoke 使用 fake/missing credential，不调用真实 LLM 或 provider API；凭据值或 hash 不进入验证指纹。若另行执行真实对话/语音验收，遵守 `llm-api-confirm`。
6. 构建开始时核对脚本输出的 `package_version`、`release_channel` 和可选 `target_release_version`；回报绝对安装包路径、build ID、精确版本、模式、敏感标识和 SHA/manifest 核验结果。不得把同版本包描述为升级包，不得用 build ID 判断版本先后。失败时原样保留脚本的 fail-closed 原因，不绕过门禁。

## 产品 GitHub Release 与变更说明

每次创建或更新产品 GitHub Release，正文都必须带上**相对上一正式打包版本的 changelog**，不能只写本次任务摘要或只附 commit 列表。仅整理说明时产出草稿；发布或修改远端 Release 沿用用户本次已有授权。本节不负责 Guide 仓库的 immutable release。

1. **确认两个安装包。** 写明 `上一版本 → 本次版本`。公开稳定版默认以上一个同渠道、同平台且已经交付的正式安装包为基线；排除 local-test、敏感 trusted-beta、未交付的本地构建和 Guide 版本。更新既有 Release 时，仍取目标版本之前的基线，不能把当前 `latest` 或目标本身当作上一版。查询远端仅用于确认发布记录，不据此自动选择或修改产品版本。首次发布明确注明没有前版；基线存在但无法确认时先报告证据缺口，不猜版本。
2. **绑定实际源码。** 核对两端安装包对应的 `release.json`、版本、build ID、`source.commit` 和安装包 SHA；本地制品使用 `scripts/package/releases.py` 的现有校验入口。新发布或替换稳定版安装包时，必须先通过 `release-verify --path <精确制品目录>`，再核对目标 tag 指向其源码提交；缺少构建时远端主干证据就停止，不从当前 main 或 tag 反推补证。仅回顾历史或修改正文时，只有远端资料可用则使用可核验的官方发布记录与制品身份；历史 tag 与构建 commit 不一致时检查源码树是否等价。来源无法核实则不声称完成了精确版本对比。
3. **按完整区间整理净变化。** 从两端实际源码的 diff 出发，结合提交、需求和验证记录解释新增、修复、行为变化及确有必要的升级注意事项。覆盖区间内所有用户可见变化，不局限于当前需求；已撤销或未进入目标安装包的变化不写成已发布能力。内部重构只有影响使用时才展开，未验证的能力不写成已通过。
4. **正文可独立阅读。** 包含明确的比较版本、面向用户的变化摘要及精确比较链接，并保留本次安装包的版本、源码 commit、build ID、校验信息和实际验证边界。比较链接使用已核实的两端源码；只有 tag 对应打包源码或已证明源码树等价时才用 tag compare。公开正文不包含本机绝对路径、私有凭据或 native symbols。
5. **更新后回读。** 在授权范围内写入正文、上传制品后，重新核对目标仓库、tag、正文的比较区间、安装包身份和远端发布状态。只补说明时保留已有下载链接、校验信息及其他有效内容；不因此改 tag 或替换安装包。首次发布与已有 Release 的说明更新都不能漏掉 changelog。

这些发布说明提供公共版本差异，不代表 AF 已能识别用户电脑升级前安装的版本；本机安装历史与 AF 对话可见的版本事实需要由产品能力另行提供。

## 打包工作区治理

- 发布前必须成功生成私有 native symbols 归档（桌面 EXE、匹配 GUID/age 的 PDB、代码段身份及构建元数据），release manifest 绑定归档 SHA。入口自动校验；失败不可绕过。归档位于 releases 根的 `_symbols/windows-x64/<profile>/<build-id>/`，独立于 workspace GC，不能随缓存删除或公开。trusted-beta 归档含敏感 EXE；诊断包永不附带符号。离线定位使用 `scripts/crash-diagnostics/run.* symbolize --dump <PATH> --symbols <ARCHIVE_DIR> --output <NEW_JSON>`，不自动下载符号。

- 先用 `package run.* plan` 查看实际目录与统一的 `allowed` 结果，同时核对卷空间、并发预留和缓存预算；不要只看 `space.allowed`。预览不执行回收，`allowed=false` 时先区分可回收缓存与受保护/未知对象；实际构建会自动尝试必要回收后重新核验。计划不代表 Guide、smoke 或正式发布门禁已经通过。
- `workspace-status` 是轻量只读查询，不初始化项目虚拟环境；默认展示已有统计及历史未接管目录。需要精确体积时显式加 `--scan`，关注完整性和统计时间，不把 unknown 当作零。
- `workspace-gc` 默认只展示 package 类别的独立维护计划；用户要求清理时可加 `--apply`。构建所需的回收直接交给标准构建入口，不必先让用户选择缓存目录或额外批准 GC。不会删除源码、安装包（含 local-test）、manifest、native symbols、下载缓存或用户资产。
- 开发、Rust 检查和专项回归缓存使用 `scripts/build-storage/run.*` 的统一管理入口；具体参数与范围以该入口和 `scripts/README.md` 为准，不自行拼接删除路径。
- 请求构建即覆盖本次必要的安全缓存回收：标准入口自动处理本仓库已登记、空闲且未受 pin/保留期/锁保护的可再生成构建对象，满足本次卷空间与预算要求即停止。Agent 调用标准入口并简短回报结果，不手工拼路径删除，也不为常规回收再次询问。
- `automaticCategories` / `configure --automatic` 只控制构建结束后的可选维护，默认关闭；它按闲置期限与低水位回收，与构建前按需回收分开。构建请求不隐含修改这一持久配置。
- 旧目录只能先盘点和识别；`workspace-adopt --path <精确目录>` 默认预览，显式 `--apply` 后登记并保护。缺少原工作区凭据的纯 Cargo 缓存，可显式加 `--cargo-evidence`：脚本核验编译记录与仓库/源码路径身份并归档证据，不补造原凭据；损坏或冲突的已有凭据不走此回退。确认旧消费者已停止后才按对象 ID 解除保护，不凭目录年龄推断空闲。
- 仅清理明确选定对象时，使用 `build-storage run.* gc --only-object-id <ID>`（可重复）；默认预览，`--apply` 才执行。它只收窄候选，仍遵守既有保护与容量策略，不手写删除循环或临时修改预算强迫回收。
- `runtime-verify` 用于纯冻结验证，成功后保留报告并回收本次中间目录；`runtime` 用于等待 `installer --reuse-build-id`，按脚本给出的期限保留。失败现场和显式 pin 也遵循同一可查询记录。
- 构建与清理采用稳定控制目录中的互斥保护；更换 state root 不能绕过。锁冲突只报告，不删除 lock 或强杀未知进程。
- 空间门槛、预算、保留期限及实际可回收量全部以脚本计划为准；运行中对象保持保护，有有效容量预留时以已有体积加预留增长量估算，不把暂时过期的统计直接当作零或全局故障。安全回收后仍不足或无法确认占用时报告具体缺口/保护原因，未经授权不换盘、接管未知目录或解除保护。
- 中断操作按 `build-storage status` 的对象和 reservation 记录定位；只有核实整棵子进程树停止后，才使用显式 reconcile 入口解除保护。不得把 PID 消失当作所有后代已经退出。

## 本地测试制品保留

`artifact-*` 是轻量制品管理路径，不构建、不发布、不刷新 Guide；与 workspace GC 分开。默认关闭自动淘汰，具体保留参数和候选以脚本输出为准。

- 先 `artifact-status` 查看登记、未管、固定保留、验证保护和删除残留；`artifact-configure` 默认预览变更后的影响，明确授权后才加 `--apply`。构建请求不隐含启用持久策略。
- 旧测试包先 `artifact-adopt --path <精确制品目录>` 预览，授权后 `--apply` 纳入；启用策略不追溯接管旧包。新生成 local-test 自动登记，只有已启用策略才在成功构建后维护。
- 正在人工验收、需要跨会话保留或用作验证依赖的 production-profile 测试包，先按精确目录 `artifact-pin`；不再依赖时显式 unpin。installer-smoke profile 始终受保护。
- 用户要求清理测试包时查看 `artifact-gc`，核对具体候选后按授权执行 `--apply`；保留正式包、native symbols 和未登记/身份不明制品。读取失败或缺少可靠身份时停止，不手工删目录绕过。
- 部分删除失败查看删除记录，`artifact-retry --path <精确目录> --apply` 仅重试记录中已授权且身份仍匹配的残留。必要证据先持久化，再删大文件；实际回收以卷空间变化为准。

## 模式边界

- `local-test` 使用 release 优化编译，但属于不可分发的本机测试制品；它不是 Tauri/Cargo debug profile。
- `local-test` 的 Guide baseline 只进入制品，不成为产品工作树的持久修改；release manifest 记录精确 Guide commit、snapshot digest 与 lifecycle。构建返回后 Git 状态必须与进入 baseline 事务前一致。
- `trusted-beta` 是可分发给明确可信对象的敏感预发布渠道，不是 local-test，也不是稳定 release；正式制品一旦生成不可覆盖。
- stable release 版本来自同步的项目版本；trusted-beta 精确包版本由脚本从一次性配置的下一稳定版本派生。build ID 只负责构建追溯和完整性，不参与安装器新旧比较。
- `version-status` 的“最新版本”只来自本机有效正式 manifest；local-test、损坏目录和远端 GitHub Release 不参与。真实安装兼容性只以 `production-install-plan` 为准。
- 分步重试只能使用脚本返回的 build ID 和 `--reuse-build-id`，不要猜测“最近一次”worktree 产物。
- `sourceTreeSha256` 用于完整源码追溯，`packageInputSha256` 与 candidate build/hash 用于验证证据复用。输入未变时可显式复用当前工作流记录的证据；脚本拒绝旧 schema、输入、环境、build 或 installer hash 不匹配的报告。
- `installer-smoke` 只允许受治理的 `installer-smoke` profile，并在同一账户使用完全隔离的安装、注册表、快捷方式、启动项、数据、设置、日志、keyring 和端口 namespace；它不授权修改 production。
- 打包或 smoke 产生的旧 build 只能按精确 build ID 在受治理 work/release 根内清理或迁出；不得把低磁盘导致的文件截断当作安装器回归，也不得为了腾空间删除当前 baseline、candidate、源码或真实用户状态。
- 真实 production 覆盖升级不是普通 build 的隐含步骤。只有匹配候选的隔离 smoke report 和项目检查通过后，展示脚本 preflight、当前安装与候选身份，并为该候选的一次升级取得用户明确授权；未授权时保持停止。

