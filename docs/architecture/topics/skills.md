# 产品 Skill 的发现、激活与更新

用户说「刚更新了 Skill，为什么还在跑旧脚本？」时，先按执行和工具调用依次核对四件事。**目录里有哪些候选、这条输入选了谁、本次执行绑定了哪份包、命令启动时用了哪份副本**。同一个 Skill ID 可以对应多个内容版本。

| 要回答的问题 | 查哪份事实 | 容易误判的地方 |
| --- | --- | --- |
| 当前发现了什么？ | [Bridge 只读目录][routes] `GET /v1/skills` 返回元数据、别名、问题、监听状态及可用的第一方更新诊断 | 目录无正文。服务不可用返回 503。单次目录不能证明某个包何时出现 |
| 用户选了什么？ | [输入选择][py:decode_skill_selections]中的 `id` 和可选的 `expected_version` | `version` 只对 `SKILL.md` 原始字节做 SHA-256，单改脚本可保持不变 |
| 实际加载了什么？ | [激活结果][py:render_activated_skill]中的来源、入口版本和 `package_version`，以及[当前执行的绑定][py:ToolRunContext.bind_skill] | 整包摘要覆盖资源和脚本。用户点名、收件成功或助手声称已加载，都不足以证明激活成功 |
| 实际运行了什么？ | [命令绑定][py:ExecCommandTool.invoke]中的 Skill ID、入口、工作目录和执行副本清单指纹，再核对进程结果 | 执行指纹与包摘要算法不同。激活成功也不能证明获得审批、进程已启动或执行成功 |

## 同名包和链接会遮住哪个版本？

[Bridge 装配][py:build_runtime]先初始化目录，再由[应用生命周期][py:create_app_with_runtime]启动监听与第一方更新。进程内由 [SkillCatalogService.refresh][py:SkillCatalogService.refresh] 依次扫描内置、个人和共享来源，串行重建并一次性发布目录快照。

1. **内置**。由[内置安装器][py:BuiltinSkillInstaller.install]按随包文件路径与内容生成整套摘要，持锁把资源放在个人根的 `.system/<摘要>` 下。已有目录须核对文件集合与字节，异常会阻止安装。旧目录可共存。每个内置包只选一个有效根，Guide 可独立切换。ID 为 `builtin/<name>`。
2. **个人**。Bridge 在会话目录的同级 `skills` 下发现个人包，通常对应[用户数据中的 Skill 目录][py:skills_dir]。
3. **共享**。默认在[用户主目录下的 .agents/skills][py:default_shared_skills_dir]发现。个人与共享扫描均跳过点号开头的条目，避免把内置版本库、更新暂存和备份再当个人包加载。

[加载器][py:SkillLoader.load]按解析后的 `SKILL.md` 规范路径去重。发现同一入口的多个路径时，保留首次记录并登记别名。个人与共享包用规范路径派生 ID，原地更新保留身份，移动后要重新查 ID。两个不同目录都叫 `daily` 时，两条记录都保留并报告 `duplicate_name`，仅凭名称无法选定。个人同名副本也不会覆盖内置包。

入口要通过 UTF-8、YAML 元数据、名称与实际目录一致性、描述及大小校验。单包错误记入 `issues`。达到扫描总量限制时后续目录可能未处理。[监听器][py:SkillWatcher]关注个人、共享及发现的外部链接目标，在订阅后补查、变更时刷新并定期复查。监听异常时保留已发布快照，报告 `degraded` 并退避重试。检查缺失条目时也要核对刷新时间和扫描诊断。

仓库的 `.cursor/skills` 供 Coding Agent 使用，不在上述默认扫描根中。项目的 `maintain-af-memory` 是共享源包的例子。[同步程序][builtin-sync]将其生成到内置资源并更新[来源清单][manifest]，产品加载随包副本。仅调整开发工具的发现链接不会更新产品副本。

## 什么时候算选中，什么时候开始生效？

- **宿主预选**。AG-UI 的 `forwarded_props.skills` 和 OpenAI 兼容请求的 `agent_friend.skills` 共用结构化解码。同 ID 取首项，版本须为完整的小写 SHA-256。协议解码只处理结构化字段。[普通对话][py:Conversation.stream]再合并[可确定的显式请求][py:resolve_explicit_skill_selections]，例如唯一的 `$daily`、明确的调用动词加名称，或「用第 2 个」对应最近一条完整助手发言的编号清单。结构化选择优先。询问「daily 是什么」不会据此预选。
- **首个模型请求前**。[开始本轮][py:SkillCatalogService.begin_turn]取已发布目录，逐个校验预选项并捕获包。读取失败或入口与目录不符时可刷新再试一次。ID 缺失、预期版本不符或快照校验失败时返回对应加载错误，不能改选同名项。成功项注入完整入口指引。AG-UI 可通过[激活事件][encoder]报告预选结果。
- **模型按需读取**。[目录投影][py:render_catalog]仅列允许隐式调用的条目，预算不足会截短描述或省略条目。包内 `agents/openai.yaml` 的 `policy.allow_implicit_invocation` 默认允许，明确关闭或策略解析失败时只允许宿主显式选择。能使用 [skill_read][py:SkillReadTool.invoke] 时，模型提交精确 ID 和理由。[再次激活][py:SkillCatalogService.activate_from_snapshot]先核对本次候选身份，再刷新目录、复查当前策略和内容。宿主保留已绑定的调用来源，模型不能自行声明显式调用。

目录刷新不会自动把新 ID 加入已取得的候选快照。已知 ID 可以重读当前包，同版本复用。重读时若包已失效，宿主会阻止沿用旧绑定。若包改为禁止隐式调用，原先隐式激活的绑定也会被阻止。本轮由宿主显式选择的包仍可按[原调用来源重新校验和加载][update-tests]。已采纳的[同轮插话][py:TurnInputs.adopt]若带来显式选择，会按当时目录再取快照，将成功项并入当前工具执行上下文。仅收到插话时还不能推断已加载，见[收件与采纳][meaning]。

| 入口或时机 | 对选择和旧绑定的处理 |
| --- | --- |
| 预先绑定 Skill 的定时任务 | [调度器][py:ScheduledTaskRunOrchestrator.dispatch_batch]按任务快照的 ID 在本次提交前激活，记录实际来源和入口版本，携带冻结快照提交。缺服务或激活失败则在提交前结束本次任务。排队期间目录刷新不替换该副本 |
| 自主陪伴和其他系统触发 | [会话入口][py:Execution._execute]为陪伴触发准备目录，不从系统简报推断用户点名。其他系统触发默认不走普通目录准备 |
| 压缩与新一轮 | [绑定清单][py:render_current_bindings]列出当前执行的有效版本及被阻止项。激活或更新成功时工具返回回执，宿主按当前绑定[提供完整指引][py:current_skill_instructions]，只补齐本轮缺失的正文。新一轮旧激活与文件范围过期。会话事件 `skill_catalog_state` 和 `skill_context` 只存元数据，不作为普通用户发言或可恢复的授权 |
| 继续、编辑与重复请求 | [继续原任务][py:Conversation.continue_after_tool_error]从原收件的结构化字段或旧消息关联的选择记录恢复意图，重新校验，不用旧原话匹配新安装的包。编辑重发按新输入处理。已完成请求的幂等重放跳过重新激活 |

## 加载正文后能访问什么？

[捕获包][py:capture_package]复制有界的普通文件，复核文件清单和整包摘要，并将副本文件设为只读。激活还要在副本上复核入口和调用策略。发现时可以经链接抵达包，包内链接、特殊文件、超限或捕获期间变化仍可能令激活失败。复制资源不会自动把资源正文放入模型，也不会执行脚本。

[文件工具][workspace]按宿主授予的 `filesystem_scope_id` 和相对路径读取包内文件。包的权限只包含元数据搜索和文本读取。运行脚本用 `exec_command` 的 `skill` 绑定及包内相对 `entry`、`workdir`。只有一个已激活包时可省去 `skill_id`。不能混用顶层工作目录、文件范围 ID 或 `host_user` 执行模式。要访问包外路径，仍须按本次[工具与审批策略][approvals]核对授权。

[执行副本][py:prepare_skill_snapshot]从激活副本生成，在同一次运行中按 Skill ID 和整包版本复用。换版或[阻止旧绑定][py:ToolRunContext.block_skill]时撤销旧包派生的范围，保留独立用户授权。已启动的命令仍用原副本。运行结束时，[工具上下文][py:ToolRunContext.close_commands]请求终止命令并清理绑定。是否已释放资源要看[命令运行记录][commands]。

## 个人包更新后，能在同一轮接着用吗？

先核对磁盘提交，再核对本轮回执。两步可能得到不同结果。

**安装与撤销。** 产品命令环境向[内置安装脚本][installer]提供个人根。`.agent-friend-skill-lock.json` 按包名记录仓库、仓库内路径、跟踪来源、已安装提交、固定提交和内容摘要。已有受管包只能沿原仓库和路径更新。无来源的目录要显式指定替换，受管包有本地改动也须明确选择覆盖。来源记录损坏时停止处理。

- `--branch` 设定后续跟踪分支，`--revision` 只改变这一次取用的版本。`--pin` 固定到解析出的提交，`--unpin` 恢复已知分支。首次安装就固定版本时可能没有可恢复的分支。旧记录的模糊引用不能直接当作分支。`--expect-commit` 仅用于核对。
- [提交候选][py:commit_candidate]以单包为单位，在锁内复核原记录、目录和本地摘要。内容相同时可只更新来源记录，完全相同时跳过写入。替换时先备份旧目录，再移入候选并写来源记录。提交异常时尝试撤出候选、恢复旧目录。出现 `rollback_failed` 要保留现场核对。成功后清理备份失败只报告警告。多包安装可有部分已成功，不能据后一个包失败推断整批撤销。

**本轮切换。** [宿主准备回执][py:prepare_update_receipt]只识别绑定了原版内置安装器、直接使用受管 Python 执行且目标在当前候选中的个人包更新。进程到终态后[一次性消费回执][py:PendingSkillUpdate.consume]，核对本次随机值、目标根、包名、状态及磁盘整包摘要。命令输出的成功字样不能替代回执。磁盘已变却缺回执，或回执校验失败，会阻止继续使用旧绑定。

[应用更新结果][py:apply_skill_update]发生在同批下一个串行工具之前。已加载或曾被阻止的目标按原调用来源重读，核对新包摘要。换版成功后后续工具使用新指引和资源。同版本不重复注入。若磁盘已提交但加载失败，先阻止旧绑定，待问题修正后可在本轮重新读取。尚未加载的目标只刷新目录，返回 `not_loaded`，原候选可按需激活。首次安装的新 ID 仍要等新的候选快照。

## 公开 Guide 发布了，为什么这台机器还在用旧版？

| 核对层次 | 事实来源 |
| --- | --- |
| 公开发布与离线基线 | [公开发布][py:publish_release]产生独立的不可变 Release。随产品分发的离线包由[已提交基线][py:require_committed_baseline]核对 Guide 提交和内容摘要，本地测试包可使用[临时基线][py:transient_baseline]并在结束时恢复。公开发布不会直接改写这些副本 |
| 本机见过什么 | `GET /v1/skills` 的 `firstPartyUpdates` 返回检查时间、结果和 `highestSeenSequence`。最高已观察序号可能对应不兼容的发布 |
| 本机当前可选什么 | [有效包解析][py:FirstPartySkillStore.resolve_effective]依次验证已提交的 `active`、`previous`，都不可用时选随包基线。诊断的 `source` 分别为 `managed`、`previous`、`baseline`。前两者报告对应的 `activeSequence` 和 ZIP 摘要，基线这两项为空。状态文件损坏时不从孤立缓存推选新版本 |
| 当前目录和本轮用了什么 | 目录按 `builtin/agent-friend-guide` 显示选定入口，来源仍为 `builtin`。另查本轮加载的入口与整包版本。切换过程中诊断读取的状态、进程已发布的目录和较早的激活快照可以不同 |

[后台检查][py:FirstPartySkillUpdateService.check_once]以运行时构建身份的产品版本选版。缺失或无效时不启动在线检查，本地有效包仍按上面的顺序解析。[检查间隔][py:FirstPartySkillConfig]从上次尝试时间计算。同产品版本重启时[复用剩余等待时间][py:FirstPartySkillUpdateService._background_delay]。检查前先记录尝试并清除旧 ETag，避免下载中断后被未变化响应挡住。网络问题不会成为普通会话必须等待的同步步骤。

1. 从[固定来源][py:FirstPartySkillConfig]的一页发布记录中筛选正式、不可变、标签与资产匹配的候选，按序号降序核验清单、摘要和大小。兼容范围含下界、不含上界。清单缺失或无效可继续向下查找，限流或服务中断则停止本次检查。若最高有效序号为 12，只有 11 兼容，本机可能记录见过 12 而使用 11。
2. 低于已见最高序号的旧响应或同序号身份冲突不会触发替换。选中的兼容版本也须高于已提交的活动序号。发布方可以用更高序号恢复旧内容。这个检查约束在线选版，本地回退按已提交指针和包完整性判断。
3. [安装归档][py:FirstPartySkillStore.install_archive]校验 ZIP、解压路径、大小、内容快照、来源元数据和加载结果，不执行包内脚本。缓存按 ZIP 摘要保存。更新器持锁提交活动与前一版本指针。包摘要改变时刷新目录并核对实际根目录。切换失败且状态仍是本次写入值时，恢复原状态并重新刷新。

后台切换只改变后续发现和加载的来源。已经绑定的 Guide 保留原副本，直到本轮成功重读或新一轮重新激活。排查时不要把第一方 ZIP 摘要直接与 `package_version` 比较。

## 如何复核这些边界？

| 场景 | 验证入口 |
| --- | --- |
| 同名共存、别名去重、策略异常、监听遗漏 | [加载器测试][loader-tests]、[目录服务测试][service-tests]、[只读诊断][route-tests] |
| 协议预选、普通提及、激活事件、编辑重发、继续和调度 | [协议测试][protocol-tests]、[对话测试][conversation-tests]、[正文去重与前缀连续性][dedup-tests]、[续跑测试][resume-tests]、[定时任务测试][schedule-tests] |
| 只改脚本、同批切换、旧进程继续、旧范围撤销、回执缺失 | [更新生命周期][update-tests]、[命令绑定][command-tests]、[执行副本发布与清理][snapshot-tests] |
| 来源冲突、本地修改、并发换版、提交回滚和解除固定 | [安装事务][installer-tests]、[版本策略][version-tests] |
| 最高兼容版本、无效清单、回退、重放、重启冷却和离线基线 | [第一方更新测试][first-party-tests]、[打包基线测试][baseline-tests] |

[workspace]: session-workspace.md
[approvals]: tools-approvals.md
[commands]: command-runtime.md
[meaning]: session-semantics.md
[routes]: ../../../agent_bridge/src/agent_bridge/routes/skills.py
[encoder]: ../../../agent_bridge/src/agent_bridge/protocols/ag_ui/encoders.py
[builtin-sync]: ../../../scripts/codex-adapters/builtin_skill.py
[manifest]: ../../../agent/src/agent/skills/builtin_assets/manifest.json
[installer]: ../../../agent/src/agent/skills/builtin_assets/skill-installer/scripts/install-skill-from-github.py
[py:build_runtime]: ../../../agent_bridge/src/agent_bridge/assembly.py
[py:create_app_with_runtime]: ../../../agent_bridge/src/agent_bridge/app.py
[py:skills_dir]: ../../../agent/src/agent/paths.py
[py:default_shared_skills_dir]: ../../../agent/src/agent/skills/service.py
[py:BuiltinSkillInstaller.install]: ../../../agent/src/agent/skills/builtin.py
[py:SkillLoader.load]: ../../../agent/src/agent/skills/loader.py
[py:SkillWatcher]: ../../../agent/src/agent/skills/watcher.py
[py:SkillCatalogService.refresh]: ../../../agent/src/agent/skills/service.py
[py:SkillCatalogService.begin_turn]: ../../../agent/src/agent/skills/service.py
[py:SkillCatalogService.activate_from_snapshot]: ../../../agent/src/agent/skills/service.py
[py:decode_skill_selections]: ../../../agent/src/agent/skills/selection.py
[py:resolve_explicit_skill_selections]: ../../../agent/src/agent/skills/selection.py
[py:render_catalog]: ../../../agent/src/agent/skills/catalog.py
[py:render_activated_skill]: ../../../agent/src/agent/skills/rendering.py
[py:SkillReadTool.invoke]: ../../../agent/src/agent/tools/builtin/skills/tool.py
[py:Conversation.stream]: ../../../agent/src/agent/conversation.py
[py:Execution._execute]: ../../../agent/src/agent/conversation_engine/execution.py
[py:TurnInputs.adopt]: ../../../agent/src/agent/conversation_engine/inputs.py
[py:Conversation.continue_after_tool_error]: ../../../agent/src/agent/conversation.py
[py:ScheduledTaskRunOrchestrator.dispatch_batch]: ../../../agent_bridge/src/agent_bridge/scheduled_tasks/runner.py
[py:render_current_bindings]: ../../../agent/src/agent/skills/lifecycle.py
[py:current_skill_instructions]: ../../../agent/src/agent/skills/lifecycle.py
[py:capture_package]: ../../../agent/src/agent/skills/package_snapshot.py
[py:ToolRunContext.bind_skill]: ../../../agent/src/agent/tool_runtime/context.py
[py:ToolRunContext.block_skill]: ../../../agent/src/agent/tool_runtime/context.py
[py:ToolRunContext.close_commands]: ../../../agent/src/agent/tool_runtime/context.py
[py:ExecCommandTool.invoke]: ../../../agent/src/agent/command_runtime/tools.py
[py:prepare_skill_snapshot]: ../../../agent/src/agent/command_runtime/skill_snapshot.py
[py:commit_candidate]: ../../../agent/src/agent/skills/builtin_assets/skill-installer/scripts/managed_install.py
[py:prepare_update_receipt]: ../../../agent/src/agent/skills/update_receipts.py
[py:PendingSkillUpdate.consume]: ../../../agent/src/agent/skills/update_receipts.py
[py:apply_skill_update]: ../../../agent/src/agent/skills/lifecycle.py
[py:publish_release]: ../../../scripts/agent-friend-guide/run.py
[py:require_committed_baseline]: ../../../scripts/package/guide_baseline.py
[py:transient_baseline]: ../../../scripts/package/guide_baseline.py
[py:FirstPartySkillUpdateService._background_delay]: ../../../agent/src/agent/skills/first_party_updates/service.py
[py:FirstPartySkillConfig]: ../../../agent/src/agent/skills/first_party_updates/models.py
[py:FirstPartySkillStore.resolve_effective]: ../../../agent/src/agent/skills/first_party_updates/store.py
[py:FirstPartySkillStore.install_archive]: ../../../agent/src/agent/skills/first_party_updates/store.py
[py:FirstPartySkillUpdateService.check_once]: ../../../agent/src/agent/skills/first_party_updates/service.py
[loader-tests]: ../../../agent/tests/test_skill_loader.py
[service-tests]: ../../../agent/tests/test_skill_service.py
[route-tests]: ../../../agent_bridge/tests/test_skills_routes.py
[protocol-tests]: ../../../agent_bridge/tests/test_skills_protocols.py
[conversation-tests]: ../../../agent/tests/test_skill_conversation.py
[dedup-tests]: ../../../agent/tests/test_skill_activation_deduplication.py
[resume-tests]: ../../../agent/tests/test_skill_continuation.py
[schedule-tests]: ../../../agent_bridge/tests/test_scheduled_task_runner.py
[update-tests]: ../../../agent/tests/test_skill_update_lifecycle.py
[command-tests]: ../../../agent/tests/test_command_runtime.py
[snapshot-tests]: ../../../agent/tests/test_skill_snapshot_publication.py
[installer-tests]: ../../../agent/tests/test_builtin_skill_installer_script.py
[version-tests]: ../../../agent/tests/test_skill_version_policy.py
[first-party-tests]: ../../../agent/tests/test_first_party_skill_updates.py
[baseline-tests]: ../../../scripts/package/test_guide_baseline.py
