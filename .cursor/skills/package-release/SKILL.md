---
name: package-release
description: 在 agent-friend 中执行桌面产品版本管理、Windows 构建、产品 GitHub Release 与 changelog、打包缓存或制品管理。用户要求上述操作，或项目规则确定当前需要冻结或安装态验证时使用。开发迭代、指纹变化和 Git 操作本身不触发构建。Guide 发布由 maintain-agent-friend-guide 负责。
---

# Package Release

本地版本、制品路径和构建约束以 `scripts/package/run.*` 的输出及其校验的 manifest 为准；远端发布状态以产品仓库的 GitHub Release 为准。不要自行拼接制品路径、重写版本比较算法、搜索替换版本字段，或运行裸 `pnpm tauri build` 冒充完整产品安装包。

先按请求选路径，到目标完成即止。

- 版本查询或设置、影响评估、工作区或制品管理只执行所需入口。只发布已有安装包、更新 Release 或整理 changelog 时，直接进入“产品 GitHub Release 与变更说明”。这些动作本身不触发构建、Guide 刷新或安装验收。发布已有正式包须核对原构建的完整矩阵及制品证据，缺失时停止发布。
- 准备构建或验收时，先按 [打包验证时机](../../rules/dev-workflow.mdc#打包验证时机需求与修复) 判断当前是否需要新制品，再按 [windows-installer-integrity](../../rules/windows-installer-integrity.mdc) 核对所需证据和复用范围。仅需冻结验证走 `runtime-only`。还需安装候选时直接走安装包工作流，用同一候选覆盖冻结检查、安装态专项和所需矩阵。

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
.\scripts\package\run.ps1 artifact-close-validation --path <EXACT_DIRECTORY> --smoke-build-report <BUILD_REPORT> --smoke-report <SMOKE_REPORT> [--reason <REASON> --confirm-no-dependencies --apply]
.\scripts\package\run.ps1 artifact-pin --path <EXACT_DIRECTORY> --reason <REASON>
.\scripts\package\run.ps1 artifact-unpin --path <EXACT_DIRECTORY>
.\scripts\package\run.ps1 artifact-gc [--apply]
.\scripts\package\run.ps1 artifact-retry --path <EXACT_DIRECTORY> [--apply]
.\scripts\package\run.ps1 plan [--purpose <STEP>] [--state-dir <PATH>] [--releases-dir <PATH>] [--reuse-build-id <ID>] [--smoke-baseline-build-id <ID>]
.\scripts\package\run.ps1 version-set <semver>
.\scripts\package\run.ps1 trusted-beta-configure <next-stable-semver>
.\scripts\package\run.ps1 installer-contract
.\scripts\package\run.ps1 installer-smoke-build --guide-repo <PATH> --guide-commit <SHA>
.\scripts\package\run.ps1 installer-smoke --guide-repo <PATH> --guide-commit <SHA> --smoke-build-report <PATH>
.\scripts\package\run.ps1 installer-smoke-verify --guide-repo <PATH> --guide-commit <SHA> --smoke-report <PATH> --candidate-build-id <ID> --candidate-installer <PATH>
.\scripts\package\run.ps1 all --release --release-notes <USER_MARKDOWN> --guide-repo <PATH> --guide-commit <SHA> --smoke-report <PATH>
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

本节由 `runtime-only` 与安装包工作流共同使用，在第一次执行任何实际构建（包括 `installer-smoke-build`）前完成。仅查询、配置或管理工作区不触发。

所有打包 smoke 使用 fake/missing credential，不调用真实 LLM 或 provider API，凭据值或 hash 不进入验证指纹。若另行执行真实对话或语音验收，遵守 `llm-api-confirm`。

源码验证由 `dev-workflow` 负责：核对精确构建提交及其相对已刷新、可信 `origin/main` 的变化，复用主干和本次任务已通过且输入、平台、环境与配置未变的结果。仅因开始打包、切换到隔离构建工作树或进入正式包阶段，不重跑前端、后端、Rust 全量检查。新增变化只补受影响验证；Guide baseline 纯内容同步执行 `frozen-runtime-packaging` 的内容专项。基线失败、来源不明或验证条件变化时不沿用旧结果。此复用不替代新制品的内置检查与安装矩阵证据。

自动显式调用 `maintain-agent-friend-guide` 的 `package-baseline` 模式，完成只读知识检查并解析最新兼容、已发布且 immutable 的 Guide checkout、commit 与 snapshot；不要再询问用户是否进入该流程。把返回的 checkout 和 commit 作为 `--guide-repo`、`--guide-commit` 传给每次 `runtime-verify`、`runtime`、`installer`、`all`、`installer-smoke-build`、`installer-smoke` 和 `installer-smoke-verify`；内部 candidate 子构建通过受校验 receipt 继承，不自行重新选择版本。自动入口不授权修改公开知识、创建 release 或提交产品仓库；发现公开内容需要更新时只报告。

- `local-test` 与 installer smoke 的 baseline 是临时打包输入。标准 package 入口从调用者的源码（含未提交内容）创建独立工作树和 Python 环境，临时 Guide 仅在该工作树内应用；无关 dirty 必须原样保留，Guide 管理路径预先 dirty 时 fail closed。Agent 不直接运行持久化 `sync`，也不在收尾时留下 baseline overlay。
- stable release 与可分发 trusted-beta 只接受已经提交的精确 baseline。package runner 发现不匹配时在构建前返回 `baseline-update-required` 且不修改工作树；随后只有在当前 Git 授权覆盖时，才在任务自有分支用 maintainer `sync` 生成独立 baseline changeset。trusted-beta 完成提交后从 clean commit 重新构建；stable release 还须完成合入与推送，再按“公开稳定版的源码来源”重新固定远端主干。

同一任务内按 `product_state_summary + package:<channel>` 去重 Guide 检查与 baseline 刷新：相同产品 HEAD、tracked diff、untracked 文件集合/内容和相同渠道已经检查或维护后，不重复执行；产品状态实质变化后重新检查。用户直接要求检查或更新知识时直接进入 maintainer Skill。

## 仅验证冻结 runtime（runtime-only）

仅补 [冻结专项](../../rules/frozen-runtime-packaging.mdc) 或用户只要求 runtime 时使用本路径。不修改版本、不构建 installer、不安装或发布。

1. 确认 Windows x64 环境和 Rule 要求的受影响源码检查结果；运行 `version-status`、`installer-contract` 核对源码状态、打包目录与验证等级，不降低脚本给出的 floor。
2. 完成“首次实际构建的共同前置”，取得本次验证的精确 Guide 输入，再执行：

   ```powershell
   .\scripts\package\run.ps1 runtime-verify --local-test --verification-level package-sensitive --guide-repo <PATH> --guide-commit <SHA>
   ```

3. 以 staging 后 doctor 和 frozen capability smoke 为结果，回报 build ID、持久验证报告、精确版本与验证状态，然后返回原任务。纯验证成功后中间 runtime 会回收。明确需要保留 runtime 时用 `runtime` 替换 `runtime-verify`，不串行执行两者。若用户仅要求 runtime 且仍需安装矩阵，明确标记矩阵待验。

## 安装包工作流

1. 先运行 `version-status` 和 `installer-contract`，向用户展示项目稳定版本、源码 dirty 状态、本机最新正式版本、trusted-beta 目标与下一自动候选版本、正式制品可构建状态、脚本解析出的目录、`impact.packageRequired`、`impact.minimumVerificationLevel` 和 `verificationInputs` 中的构建与验证协议指纹。正式复用以脚本绑定实际 Guide 输入后的校验为准。若当前目标包含安装到本机 production，必须在任何实际构建前按同一渠道参数运行 `production-install-plan`；它读取真实安装注册表、active receipt 与 build identity，确定 `absent / upgrade / repair / downgrade-blocked`。不得用 `version-status` 的制品库版本代替真实安装身份。
2. 产品稳定版本只接受用户明确给出的 SemVer，需要修改时用 `version-set` 同步。可信内测每个开发周期通过 `trusted-beta-configure <next-stable-semver>` 配置一次用户明确给出的下一稳定版本。脚本随后自动生成单调递增的 `<target>-beta.<UTC YYYYMMDD>.<sequence>`。仅在需要可信内测渠道且目标缺失或过期时询问用户，不自行选择 major/minor/patch，也不联网查远端版本。
3. 仅需隔离验收时用 `installer-smoke` profile，完成第 4 步所需验证即返回，不追加 production 构建。需要交付安装包时按用户意图选择渠道。
   - 正式公开发布仅在用户明确要求 release 时使用。先满足“公开稳定版的源码来源”。`all --release` 和 `installer --release` 还需按[产品发布说明](#产品-github-release-与变更说明)准备 `--release-notes <USER_MARKDOWN>` 和签名环境。脚本核实项目版本、干净工作树与不可变制品。裸 `all` 不是有效构建意图。
   - 可信内测分发：用户明确要求给可信测试者使用时使用 `all --trusted-beta`，不得加 `--local-test`；脚本从已配置目标自动分配预发布版本。提醒安装包可被提取长期凭据、不得公开发布。
   - 本机测试包使用 `all --local-test`，可包含未提交代码。不得把 dirty 的 release/trusted-beta 静默降级为 local-test。只有验证凭据封装本身时才组合 `--local-test --trusted-beta`，该产物仍不可分发。
4. 先核对当前工作流已记录的候选、报告与 Guide 输入，按 [复用范围](../../rules/windows-installer-integrity.mdc#复用候选与矩阵报告) 从缺失的步骤继续。新构建先完成“首次实际构建的共同前置”。同一候选的所有 smoke 步骤使用同一组 `--guide-repo` 和 `--guide-commit`。
   - 已有匹配的完整报告时，用 `installer-smoke-verify` 核验，或交给第 5 步的生产构建门禁核验。无需重跑矩阵。只需安装态专项时，在已核实身份的候选上补测，不扩大为完整矩阵。
   - 当前确需隔离候选且无可用构建时，执行一次 `installer-smoke-build`，保留构建报告。默认由同一候选提供受校验 fixture，只有显式给出已验证 baseline build ID 时才复用历史 baseline。提前取证时，做完所需专项就返回原任务，保留候选供后续复验。
   - 到达[矩阵验证时机](../../rules/dev-workflow.mdc#打包验证时机需求与修复)、需要 `full-matrix` 且无匹配报告时，用该候选执行 `installer-smoke --smoke-build-report <PATH>`，再用报告、精确 build ID 与安装器运行 `installer-smoke-verify`。验证协议单独变化时，从仍可用的原构建报告开始重验。隔离验证完成后回报候选身份、报告路径、结果和未验项。
   - 构建或验收中断时，先核实进程、回执和已完成步骤。失败后按[失败回查](../../rules/windows-installer-integrity.mdc#失败后先回查再决定是否重建)判断要继续排查、用原包复测还是重建，不默认从构建开始重跑。
   - 安装器语言发生变化时，`installer-contract` 必须报告交互式 selector 为 `always`。可见 UI 验收同时覆盖无历史语言与已保存 English 的身份；仅在全新隔离身份看到一次 selector，不能证明真实产品升级仍允许选语言。
5. 调用脚本完成目标构建。准备安装到当前机器时，production `installer|all` 必须附带 `--for-current-install`，让脚本在创建 build workspace 和冻结 runtime 前重新执行同一安装计划并 fail closed。`--trusted-beta --local-test` 使用受治理的下一 beta 版本，`--local-test` 只改变可发布性，不得把候选版本降回项目稳定版本。脚本计算 `effective_verification_level=max(代码 floor, release floor, 用户升档)`，用户传入较低等级不会降档。`full-matrix` production `installer|all` 必须传入已验证的 `--smoke-report <PATH>`。
6. 构建开始时核对脚本输出的 `package_version`、`release_channel` 和可选 `target_release_version`；回报绝对安装包路径、build ID、精确版本、模式、敏感标识和 SHA/manifest 核验结果。不得把同版本包描述为升级包，不得用 build ID 判断版本先后。失败时原样保留脚本的 fail-closed 原因，不绕过门禁。

## 产品 GitHub Release 与变更说明

每次创建或更新产品 Release，都要向用户解释**从上一交付的正式安装包升级后有什么变化**。只整理说明时交付草稿就结束。发布或修改远端正文需已有授权。Guide 的发布另走其维护流程。

### 确认版本和变化

- 按同渠道、同平台、已交付选择前版，排除本机测试、敏感内测、未交付的构建和 Guide。修订历史正文时取目标版本之前的基线，不能拿目标自身或今天的 latest 代替。查询发布记录不授权改产品版本。首次发布注明无前版，基线无法确认时说明缺口，不能猜测。
- 核对前后两端 `release.json`、版本、build ID、`source.commit` 和安装包 SHA。本地按脚本校验。回顾历史只剩远端资料时按官方记录和制品身份核对，tag 与构建提交不同要检查源码树等价性。无法核实就不声称精确对比。正式打包前先用已固定的目标源码写说明，打包后再与实际制品对账。
- 对照完整区间的源码差异、需求和验证记录，列全最终进入安装包的用户可见变化。排除已撤销、未交付或仅影响内部实现的改动。未验证的效果不能写成实测结论。

### 写用户版 Markdown

把最值得知道的一件事写在首段。按使用场景分组，说明以前遇到的具体问题、现在能做什么或需要怎样操作。只修复问题就只写修复。重要限制、已知问题和升级前后需要做的事留在用户正文。不要复制提交记录、内部模块名或测试报告。逐条复读，确保用户只看摘要就知道是否值得升级，只看正文就知道怎么用。像“优化坐标转换”这样的句子应改成“在 Windows 上放大显示比例后，截取的画面能对准选中的窗口了”。

将 UTF-8 草稿保存在工作树外。按[格式校验器](../../../scripts/package/release_notes.py)写版本标题、比较起点、单行纯文本摘要（最多 500 字）和至少一条具体变化。示意中的版本和提交必须换成本次核实值。

```markdown
## 从 0.4.7 升级到 0.4.8
<!-- compare-from: 上一交付版源码的40位小写提交号 -->

现在可以从设置里直接更新 AF，也可以在聊天时说“帮我更新”。

- 在“设置 → 通用”开启自动更新后，AF 会提前下载新版，等电脑锁屏且可以安全重启时安装，也可以在下次启动时安装。
- 更新需要重启，会暂时断开 QQ 连接。
```

首次发布只写 `## 首次发布 X.Y.Z` 并省略比较标记。若上一公开版早于上一交付版，按从新到旧补齐连续区间。例如在 0.4.5 → 0.4.6 后另写 0.4.4 → 0.4.5，每段使用自己的起点提交、摘要和变化。各段只描述本段变化，便于不同起点的用户查看。

### 签名、发布和回读

1. 公开稳定安装包需要 `AGENT_FRIEND_UPDATE_PUBLIC_KEY` 中的 Tauri 公钥和 `AGENT_FRIEND_UPDATE_PRIVATE_KEY_PATH` 指向的私钥。需要口令时用 `AGENT_FRIEND_UPDATE_PASSWORD_PATH` 指向 UTF-8 单行口令文件。私钥与口令文件保存在仓库外，禁止在聊天、日志、发布说明或制品中暴露。只校验制品时用公钥。
2. 新发或替换安装包前必须通过 `release-verify --path <精确制品目录>`，核对 tag 指向打包提交。缺少来源、矩阵或签名证据就停止，不能根据当前主干或 tag 补造。检查生成的 `release-notes.md`，首段与 `latest.json` 的 `notes` 一致。用户区块标记保留，折叠附录必须含精确源码差异、版本、构建、校验信息和实际验证边界。结构通过后仍须复核可读性。
3. 在授权范围内按 `release-verify` 报告的 `app_update.body` 和 `app_update.assets` 准备草稿。正文使用 `release-notes.md`，附件仅含安装器、其 `.sha256` 与 `.sig`、`latest.json` 和 `latest.json.sig`。不得公开 `release.json`、本机路径、私有凭据或原生符号。
4. 每次上传前核对仓库、草稿 ID、tag 和目标提交，回读附件列表。只补传确认缺失且没有其他进程正在上传的文件。同名附件已是 `uploaded` 且大小和 SHA-256 与本地一致就跳过。大小或摘要冲突、状态不明、上传结束后仍为 `starter` 时暂停并报告，不自动删除或用 `--clobber` 覆盖。
5. 单独用 `gh release upload` 上传安装器。网络策略允许时优先直连，仅在该子进程生效的 `NO_PROXY` / `no_proxy` 列表中追加 `uploads.github.com`，保留原有例外。要求使用代理时遵从该要求。其余附件和 API 请求沿用原网络，不改系统或 Git 代理。
   - **直连因网络错误退出**时，直接进入下方换线流程。遇到权限、签名或制品冲突则停止并报告。
   - **仍在上传**时，按该连接的发送字节增量估算速度。持续无进展，或连续两个采样区间（建议各一分钟）都明显慢于近期同类安装包时，立即检查草稿和上传进程。结合剩余量和可用的历史上传记录比较继续等待与换线重传的耗时，不能用 API 延迟、下载速度或读盘量代替上传速度。决定换线时只停止本次可确认归属的安装器上传。
   - **换线重试**仅适用于原网络与直连路径不同的情况。确认原进程已退出，重新执行第 4 步，安装器仍缺失才用原网络重试一次。
6. 确认草稿正文和全部附件与已校验制品一致后再发布。发布后回读仓库、tag、正文区间、附件身份、发布状态和最新版下载入口，核对同一版本并验证签名。
7. **仅补说明**时保留已有下载链接、区块标记、校验信息和有效附录。旧版无标记正文也可修订，无需重建、改 tag 或替换附件。签名清单中的摘要保留为当时的发布快照，告知用户正文与快照之间的差异。历史查询以本机可信升级区间和官方说明为准。

## 打包工作区治理

- 发布前必须成功生成私有 native symbols 归档（桌面 EXE、匹配 GUID/age 的 PDB、代码段身份及构建元数据），release manifest 绑定归档 SHA。入口自动校验；失败不可绕过。归档位于 releases 根的 `_symbols/windows-x64/<profile>/<build-id>/`，独立于 workspace GC，不能随缓存删除或公开。trusted-beta 归档含敏感 EXE；诊断包永不附带符号。离线定位使用 `scripts/crash-diagnostics/run.* symbolize --dump <PATH> --symbols <ARCHIVE_DIR> --output <NEW_JSON>`，不自动下载符号。

- 先用 `package run.* plan --purpose <STEP>` 核对 `paths`、`storage.locations`、预算、并发预留与顶层 `allowed`。续跑或复用基线时传入本次精确 ID。仅查询时到此为止，预览不释放空间，也不代替 Guide、smoke 或发布门禁。
- 已授权构建且满足其它前置条件时，首选盘空间不足或预览因容量返回 `allowed=false`，仍交给标准构建入口处理。脚本会先安全回收并实测，再按本机授权的备选根顺序检查和回收，条件满足即继续。无须为常规回收或已授权的切换询问用户。不要为绕过预检手动改盘、放宽预算或解除保护。
- 尊重用户限定的位置。只有所有允许的安排都无法满足本次空间需求时才因容量请用户介入，一次报告各卷缺口、固定写入、回收结果和保护原因。仅未达到维护目标时按脚本结果提示压力。权限、锁或身份冲突按原错误处理。
- 通过 [`scripts/build-storage/run.*`](../../../scripts/README.md#构建存储管理) 管理开发、编译、回归和打包的构建存储。新增备选根或更改持久策略须有对应授权。`configure --automatic` 只控制额外的建后维护，不控制任务触发的容量回收与切换。
- `workspace-status` 默认只读。`--scan` 会更新体积记录，需结合统计时间与完整性判断。验收结束时用 `build-storage run.* status` 的 `pinReview` 复核遗留固定项，按对象说明是否仍需保留。未经授权不解除人工固定。
- `workspace-gc` 默认只预览打包缓存及中间目录，明确要求清理时才加 `--apply`。保留源码、安装包（含 local-test）、manifest、native symbols、下载缓存和用户资产。
- 旧目录只能先盘点和识别；`workspace-adopt --path <精确目录>` 默认预览，显式 `--apply` 后登记并保护。缺少原工作区凭据的纯 Cargo 缓存，可显式加 `--cargo-evidence`：脚本核验编译记录与仓库/源码路径身份并归档证据，不补造原凭据；损坏或冲突的已有凭据不走此回退。确认旧消费者已停止后才按对象 ID 解除保护，不凭目录年龄推断空闲。
- 仅清理明确选定对象时，使用 `build-storage run.* gc --only-object-id <ID>`（可重复）；默认预览，`--apply` 才执行。它只收窄候选，仍遵守既有保护与容量策略，不手写删除循环或临时修改预算强迫回收。
- `runtime-verify` 用于纯冻结验证，成功后保留报告并回收本次中间目录；`runtime` 用于等待 `installer --reuse-build-id`，按脚本给出的期限保留。失败现场和显式 pin 也遵循同一可查询记录。
- 构建与清理采用稳定控制目录中的互斥保护；更换 state root 不能绕过。锁冲突只报告，不删除 lock 或强杀未知进程。
- 中断操作按 `build-storage status` 的对象和 reservation 记录定位；只有核实整棵子进程树停止后，才使用显式 reconcile 入口解除保护。不得把 PID 消失当作所有后代已经退出。

## 本地测试制品保留

`artifact-*` 是轻量制品管理路径，不构建、不发布、不刷新 Guide；与 workspace GC 分开。默认关闭自动淘汰，具体保留参数和候选以脚本输出为准。

- 先 `artifact-status` 查看登记、未管、固定保留、验证保护和删除残留；`artifact-configure` 默认预览变更后的影响，明确授权后才加 `--apply`。构建请求不隐含启用持久策略。
- 旧测试包先 `artifact-adopt --path <精确制品目录>` 预览，授权后 `--apply` 纳入；启用策略不追溯接管旧包。新生成 local-test 自动登记，只有已启用策略才在成功构建后维护。
- 正在人工验收、需要跨会话保留或用作验证依赖的 production-profile 测试包，先按精确目录 `artifact-pin`。不再依赖时按授权显式 unpin。
- `installer-smoke` 通过后仍可能用于复验或发布。确认所有验收、基线、续跑和发布复用均已结束，才能对已登记且未固定的候选使用 `artifact-close-validation`。先以精确制品目录、构建报告和通过的矩阵报告预览，获准后带 `--reason`、`--confirm-no-dependencies` 和 `--apply` 收尾。收尾保存证据并让该包接受独立保留策略，不直接删除。依赖或身份不明时继续保护。
- 用户要求清理测试包时查看 `artifact-gc`，核对具体候选后按授权执行 `--apply`；保留正式包、native symbols 和未登记/身份不明制品。读取失败或缺少可靠身份时停止，不手工删目录绕过。
- 部分删除失败查看删除记录，`artifact-retry --path <精确目录> --apply` 仅重试记录中已授权且身份仍匹配的残留。必要证据先持久化，再删大文件；实际回收以卷空间变化为准。

## 模式边界

- `local-test` 使用 release 优化编译，但属于不可分发的本机测试制品；它不是 Tauri/Cargo debug profile。
- `local-test` 的 Guide baseline 只进入制品，不成为产品工作树的持久修改；release manifest 记录精确 Guide commit、snapshot digest 与 lifecycle。构建返回后 Git 状态必须与进入 baseline 事务前一致。
- `trusted-beta` 是可分发给明确可信对象的敏感预发布渠道，不是 local-test，也不是稳定 release；正式制品一旦生成不可覆盖。
- stable release 版本来自同步的项目版本；trusted-beta 精确包版本由脚本从一次性配置的下一稳定版本派生。build ID 只负责构建追溯和完整性，不参与安装器新旧比较。
- `version-status` 的“最新版本”只来自本机有效正式 manifest；local-test、损坏目录和远端 GitHub Release 不参与。真实安装兼容性只以 `production-install-plan` 为准。
- 从保留的 runtime 继续生成 installer 时，用该次构建返回的 build ID 和 `--reuse-build-id`。隔离矩阵重试使用原构建报告，独立核验使用实际返回的矩阵报告。即使首选盘恢复，也按原身份定位候选与基线。定位缺失或冲突时报告原因，不猜测最近产物或自行重建。
- `installer-smoke` 只允许受治理的 `installer-smoke` profile，并在同一账户使用完全隔离的安装、注册表、快捷方式、启动项、数据、设置、日志、keyring 和端口 namespace；它不授权修改 production。
- 打包或 smoke 产生的旧 build 只能按精确 build ID 在受治理 work/release 根内清理或迁出；不得把低磁盘导致的文件截断当作安装器回归，也不得为了腾空间删除当前 baseline、candidate、源码或真实用户状态。
- 真实 production 覆盖升级不是普通 build 的隐含步骤。只有匹配候选的隔离 smoke report 和项目检查通过后，展示脚本 preflight、当前安装与候选身份，并为该候选的一次升级取得用户明确授权；未授权时保持停止。

