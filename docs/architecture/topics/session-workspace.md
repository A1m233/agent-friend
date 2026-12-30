# 会话工作区、本地文件与桌面应用

用户说「把上次上传的报告另存到文档目录，再打开编辑器」。**会话里的文件引用**决定能取哪份原件，**本次文件授权**决定能写到哪里，**桌面启动回执**说明系统是否接受了打开请求。重开对话可以找回报告，不能沿用上次写入文档目录的权限。

## 文件放在哪里，谁决定工作目录？

普通聊天无需预选文件夹。[Bridge 装配][py:_assemble_runtime]让命令、会话文件和删除流程共用同一配置下的工作区管理器。[工作目录根][py:command_workspaces_dir]存放各会话的工作文件，[独立状态目录][py:workspace_state_dir]保存目录身份、占用、维护和清理记录。

| 用户意图 | 路径与有效范围 |
| --- | --- |
| 在当前对话继续处理文件 | [普通命令][py:ExecCommandTool.invoke]省略 `workdir` 时使用按会话 ID 确定的受管目录，可跨轮复用。[规划][py:WorkspaceManager.plan]只检查路径和已有目录身份。命令得到授权后，[创建或复核目录][py:WorkspaceManager.ensure]时还要核对原父目录和根目录。 |
| 到指定目录执行一次命令 | 显式 `workdir` 必须指向已存在的绝对目录，只影响这一条命令。可写目录或额外可写根落在受管目录内时，[按实际路径找到所属工作区][py:WorkspaceManager.scope_for_path]，子目录沿用所属工作区的维护与占用约束。 |
| 用 Skill 处理报告 | [已激活的 Skill][skills]用包内相对目录 `skill.workdir`，省略时从包根运行。需要读取工作副本时，按[命令授权][commands]核对额外只读根。 |
| 直接查看或修改用户文件 | 文件工具使用当前授权根和相对路径。命令的工作目录、上传文件所在的原目录都不会自动成为文件工具的授权范围。 |

## 怎样找回上次上传的同名附件？

[会话文件工具][py:SessionFilesTool.invoke]从宿主取得当前会话。`list` 分页列出[活动附件][py:SessionRead.attachments]，用来源消息和附件位置区分同名文件。跨会话或经编辑失活的 `file_ref` 无效。输入准备时机、原件保存和媒体交付见[附件与媒体][attachments]。

[准备副本][py:SessionFileService.prepare]先查本会话引用，再核对原件大小和 SHA-256。原件缺失或损坏时停止。工具成功复用或写出副本后返回工作区和相对路径。只读副本按引用分开放在 `inputs` 下，修改另存。

已有副本可在[原目录身份仍匹配时][py:WorkspaceManager.verified_read_scope]复核后复用。创建或替换时在[同一工作区的发布保护内][py:WorkspaceManager.materialization]再检查是否已有另一请求完成发布。副本按附件自身上限和原件摘要核实，保留独立的临时文件、失败清理与原子替换。见[拒读历史目录不影响新副本][py:test_new_copy_does_not_enumerate_unrelated_history]和[并发准备的副本复查][py:test_two_services_recheck_copy_after_concurrent_publication]。

## 已允许访问，为什么还不能改？

[文件访问请求][py:RequestFilesystemAccessTool.invoke]将标准位置或明确路径解析成具体文件或目录，经[工具审批][approvals]后只把获准的权限和动作交给当前 [ToolRunContext][py:ToolRunContext]。部分批准看实际返回的 `scopes` 和 `actions`。同一上下文可复用有效范围，新执行不能从历史卡片恢复权限。

[路径解析][py:FilesystemService.resolve]逐次检查 `filesystem_scope_id`、权限和目标。单文件范围只指向该文件，目录范围拒绝越界和链接跳转。[受保护路径策略][py:ProtectedPathPolicy]隔离产品内部状态和内置资源。父目录授权不覆盖受保护的指令文件。受保护的配置目录只允许目录级元数据搜索，读写正文需指明文件。

| 操作 | 必须核对的事实 |
| --- | --- |
| 查找与读取 | 列目录、查属性或按名称搜索用 `search_metadata`，正文搜索和文本读取用 `read_text`，图片读取用 `read_image`。查看[搜索截断标记][py:FilesystemService.search]和[文本续读位置][py:FilesystemService.read_text]。部分结果不能证明其余内容不存在。 |
| 新建、覆盖或修改 | [写文本][py:FilesystemService.write_text]新建须有 `create`。覆盖已有文本须有 `edit`、当前文件的 `expected_sha256` 和准确的覆盖动作。[单文件补丁][py:FilesystemService.apply_patch]要求 `edit` 和当前摘要，片段匹配失败或有歧义时拒绝。两者先写临时文件，替换前复核父目录及目标版本或缺失状态。 |
| 复制、移动或删除 | [复制][py:FilesystemService.copy]需要源端 `read_text` 和目的端 `create`，已有目标还需明确批准覆盖。[移动][py:FilesystemService.move]需要源端 `edit`、移动动作和目的端 `create`，目的已存在时停止。[删除][py:FilesystemService.delete]需要 `edit` 和匹配递归范围的删除动作。 |

[动作核对][py:FilesystemAuthorizationLedger.consume_action_status]绑定操作、目标及批准时已记录的对象身份，每个动作只能消费一次。若读取后用户又改了文件内容，补丁沿用旧摘要会触发 `target_changed`。此时应重读并核对新内容。创建用户要保留的备份也需要 `create`。复制覆盖时暂存的旧目标用于失败时尝试恢复，成功后清理，不能据此承诺撤销。

[桌面工具卡][cards]分别展示授权和操作结果。核对变更时看实际路径、返回状态、写后摘要和补丁增删行数。[批量结果][py:FilesystemOperationTool.invoke]按项报告。即使整批标记为 `partial`，已复制成功的文件仍在目的目录。移动无法直接完成时，服务会尝试先复制再删除。若已复制但删除源文件失败，会返回 `partial_failure`，此时先核对两处文件。

## 打开应用后，能确认窗口已就绪吗？

桌面聊天和已绑定本人的 QQ 私聊都可申请[打开桌面应用][py:LaunchDesktopApplicationTool.invoke]，按[本次运行的授权策略][approvals]审批。执行机器须有[当前 Windows 用户的交互桌面][launcher]。审批针对已有本地 `.exe` 文件、独立参数和工作目录。省略工作目录时使用程序所在目录。分派前保存执行证据，复核授权和目标。[原生启动器][py:NativeApplicationLauncher.launch]不可用时停止。应用交给用户桌面管理，任务取消或结束不会关闭它。

[启动卡][launch-card]将 `accepted` 显示为已提交打开请求，窗口和业务就绪仍需另查。同一会话、执行和工具调用已有启动证据时复用原记录。只留下准备或分派记录、启动器回执丢失等情况保留 `unknown`，先检查现有实例，不能自动重复启动。`launch_id` 仅关联证据，不能用于命令输入或终止。

## 工作区无法写入，从哪里恢复？

管理库打开或启动核对遇到临时锁时，[工作区管理器][py:WorkspaceManager._retry_busy]会在后续访问时复核原文件身份。[恢复服务][py:WorkspaceRecoveryService._prepare_store]先核对遗留占用和未决维护，再接回后台工作。确认是同一份数据且锁已解除后可在当前实例继续。版本不兼容、损坏、权限问题或文件身份变化时保留原数据。设置中的[维护目录][panel]按已知的失败原因提示下一步。见[短锁与数据替换对照][state-tests]。

[写入前核对][py:WorkspaceManager.preflight]检查原父目录、工作区身份和维护状态。已登记的根目录丢失或被替换时不能按空目录重建。命令和附件不统计历史文件的数量、单文件大小或总量，启动和退出也不补扫。独立的附件、图片、工具输出和受管环境限制仍然适用。

- **访问范围。** 无关的旧依赖子目录拒读时，原会话仍可核实旧命令并处理获准的其他对象。宿主发布附件、授权截图和读取图片时检查具体对象，拒绝路径跳转和身份替换。沙箱命令使用实际授权的根和执行环境。宿主命令按宿主用户权限获批，不能把工作目录当成完整权限边界。
- **仍有占用。** Windows 下先核对[命令占用登记][commands]，特别是可能阻止其他目录[独占维护][py:WorkspaceStore.begin_maintenance]的全局占用。主进程退出不代表资源已释放。[确认关闭后][py:test_closed_jobs_release_only_their_resources_without_artifact_inspection]只结清所属占用，不因历史产物自动修改权限。
- **历史计量故障。** [旧聊天接口][py:register_workspace_routes]和[维护入口][py:register_maintenance_routes]保留历史核对，停止新建计量恢复和提权。已结失败不要求用户先清空文件或恢复计量。对[旧管理员请求][py:AdminCountRecovery.get]仍核实原操作及资源证据，未知不能算成功。见[旧次数耗尽后继续工作][exhausted-tests]。
- **实际拒读。** 读取受管图片所需的权限恢复仅针对原授权内的指定对象。清理可核实原范围的枚举、属性和删除权限。Windows 专有的受限维护不能作为其他平台的执行证据。

## 删除对话后，还有工作文件怎么办？

[永久删除][persistence]先由[工作区管理器][py:WorkspaceManager.deleting_session]阻止新的受管写入，登记原目录身份，再由会话服务删除会话，随后清理受管目录。用户另存到外部的文件不在清理范围。[查清理状态][py:SessionManager.workspace_cleanup_status]可以核对遗留记录，重启或刷新不会重放删除。

Windows 的[会话目录清理][py:remove_workspace]固定父目录和对象身份，按批处理子项并核实移除结果。一次确认可连续处理多批。遇到真实拒读、替换、中断或预算耗尽，记录部分进度和待核实项。重开核对原对象时，若查找同目录改名对象尚未完成，仍保留保护。临时命令资源有独立的清理边界。

[处理未完成清理][py:SessionManager.resolve_workspace_cleanup]要求会话空闲且清理记录仍匹配。[可选操作][py:resolve_cleanup]取决于核实结果。原对话仍在、逻辑删除未确认且尚未移除文件时可选择保留。已确认对话消失且原目标可核实时，用户可确认清理剩余文件。目录身份变化、资源尚未释放或旧记录缺乏删除依据时，停止清理。

## 如何验证这些边界？

- [跨轮复用和审批期间替换目录][command-tests]、[部分授权和批量部分成功][approval-tests]、[旧摘要、备份权限及链接拒绝][file-tests]。
- [同名附件、失效引用与副本复用][session-file-tests]、[应用启动结果未知时不重放][launch-tests]、[重开后保留打开请求的受理状态][py:test_application_recovery_preserves_acceptance_without_process_ownership]。
- [工作区写入边界][admission-tests]、[增长与并发写入][growth-tests]、[旧恢复请求][recovery-tests]、[后台工作区维护][maintenance-tests]、[旧管理员操作结算][admin-tests]、[大目录清理][large-tests]、[中断后保留原会话或清理余留文件][cleanup-tests]。

[py:_assemble_runtime]: ../../../agent_bridge/src/agent_bridge/assembly.py
[py:command_workspaces_dir]: ../../../agent/src/agent/paths.py
[py:workspace_state_dir]: ../../../agent/src/agent/paths.py
[py:ExecCommandTool.invoke]: ../../../agent/src/agent/command_runtime/tools.py
[py:WorkspaceManager.plan]: ../../../agent/src/agent/session_workspaces/manager.py
[py:WorkspaceManager.ensure]: ../../../agent/src/agent/session_workspaces/manager.py
[py:WorkspaceManager.scope_for_path]: ../../../agent/src/agent/session_workspaces/manager.py
[skills]: skills.md
[commands]: command-runtime.md
[py:SessionFilesTool.invoke]: ../../../agent/src/agent/tools/builtin/session_files/tool.py
[py:SessionRead.attachments]: ../../../agent/src/agent/sessions/reading/snapshot.py
[attachments]: attachments.md
[py:SessionFileService.prepare]: ../../../agent/src/agent/session_files/service.py
[py:WorkspaceManager.verified_read_scope]: ../../../agent/src/agent/session_workspaces/manager.py
[py:test_new_copy_does_not_enumerate_unrelated_history]: ../../../agent/tests/test_session_files.py
[py:test_two_services_recheck_copy_after_concurrent_publication]: ../../../agent/tests/test_session_files.py
[py:RequestFilesystemAccessTool.invoke]: ../../../agent/src/agent/filesystem/tools.py
[approvals]: tools-approvals.md
[py:ToolRunContext]: ../../../agent/src/agent/tool_runtime/context.py
[py:FilesystemService.resolve]: ../../../agent/src/agent/filesystem/service.py
[py:ProtectedPathPolicy]: ../../../agent/src/agent/filesystem/policy.py
[py:FilesystemService.search]: ../../../agent/src/agent/filesystem/service.py
[py:FilesystemService.read_text]: ../../../agent/src/agent/filesystem/service.py
[py:FilesystemService.write_text]: ../../../agent/src/agent/filesystem/service.py
[py:FilesystemService.apply_patch]: ../../../agent/src/agent/filesystem/service.py
[py:FilesystemService.copy]: ../../../agent/src/agent/filesystem/service.py
[py:FilesystemService.move]: ../../../agent/src/agent/filesystem/service.py
[py:FilesystemService.delete]: ../../../agent/src/agent/filesystem/service.py
[py:FilesystemAuthorizationLedger.consume_action_status]: ../../../agent/src/agent/filesystem/models.py
[cards]: ../../../frontend/src/pages/chat/components/ToolCard.tsx
[py:FilesystemOperationTool.invoke]: ../../../agent/src/agent/filesystem/tools.py
[py:LaunchDesktopApplicationTool.invoke]: ../../../agent/src/agent/desktop_applications/tool.py
[py:NativeApplicationLauncher.launch]: ../../../agent/src/agent/desktop_applications/launcher.py
[launcher]: ../../../frontend/src-tauri/src/desktop_applications/windows.rs
[launch-card]: ../../../frontend/src/pages/chat/components/ApplicationLaunchCard.tsx
[py:WorkspaceManager.preflight]: ../../../agent/src/agent/session_workspaces/manager.py
[py:remove_workspace]: ../../../agent/src/agent/session_workspaces/safe_cleanup.py
[py:WorkspaceManager.materialization]: ../../../agent/src/agent/session_workspaces/manager.py
[py:test_closed_jobs_release_only_their_resources_without_artifact_inspection]: ../../../agent/tests/test_session_workspace_recovery.py
[py:WorkspaceStore.begin_maintenance]: ../../../agent/src/agent/session_workspaces/coordination.py
[py:register_workspace_routes]: ../../../agent_bridge/src/agent_bridge/routes/workspace_recovery.py
[panel]: ../../../frontend/src/pages/settings/permissions/WorkspaceMaintenancePanel.tsx
[py:register_maintenance_routes]: ../../../agent_bridge/src/agent_bridge/routes/workspace_maintenance.py
[py:AdminCountRecovery.get]: ../../../agent/src/agent/session_workspaces/admin_recovery.py
[persistence]: session-persistence.md
[py:WorkspaceManager.deleting_session]: ../../../agent/src/agent/session_workspaces/manager.py
[py:SessionManager.workspace_cleanup_status]: ../../../agent/src/agent/sessions/manager.py
[py:SessionManager.resolve_workspace_cleanup]: ../../../agent/src/agent/sessions/manager.py
[py:resolve_cleanup]: ../../../agent/src/agent/session_workspaces/cleanup_resolution.py
[command-tests]: ../../../agent/tests/test_workspace_command_integration.py
[approval-tests]: ../../../agent/tests/test_filesystem_approvals.py
[file-tests]: ../../../agent/tests/test_filesystem_service.py
[session-file-tests]: ../../../agent/tests/test_session_files.py
[launch-tests]: ../../../agent/tests/test_desktop_applications.py
[py:test_application_recovery_preserves_acceptance_without_process_ownership]: ../../../agent/tests/test_session_recovery.py
[admission-tests]: ../../../agent/tests/test_session_workspace_admission.py
[growth-tests]: ../../../agent/tests/workspace_scan_stress.py
[large-tests]: ../../../agent/tests/test_session_workspace_cleanup.py
[recovery-tests]: ../../../agent_bridge/tests/test_workspace_recovery_routes.py
[maintenance-tests]: ../../../agent_bridge/tests/test_workspace_maintenance_routes.py
[admin-tests]: ../../../agent/tests/test_workspace_admin_recovery.py
[cleanup-tests]: ../../../agent/tests/test_workspace_explicit_reconciliation.py
[py:WorkspaceManager._retry_busy]: ../../../agent/src/agent/session_workspaces/manager.py
[py:WorkspaceRecoveryService._prepare_store]: ../../../agent/src/agent/session_workspaces/recovery.py
[state-tests]: ../../../agent/tests/test_workspace_state_reopen.py
[exhausted-tests]: ../../../agent/tests/test_workspace_exhausted_recheck.py
