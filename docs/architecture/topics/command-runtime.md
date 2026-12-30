# 命令运行与结果确认

一条命令已经返回，为什么工作区还不能清理？主进程可能已经退出，子进程仍可能占用目录。判断这项工作完成到哪一步，要分开看[工具回执][approval]、[进程快照][py:CommandProcessSnapshot]、[资源记录][py:LifecycleRecord]和实际产物。

## 谁负责启动

[Windows 开发入口][dev-win]与[跨平台开发入口][dev-sh]先准备项目管理的 Codex 运行时。Windows 安装版由[桌面服务管理器][packaged]定位随包分发的程序。[Bridge 装配][py:_assemble_runtime]核对[执行文件和配套资源身份][py:verify_codex_executable]，以本次 Bridge 实例身份创建命令运行时，连接工作区、托管执行环境和证据存储。校验失败时命令能力不可用。[状态查询][py:CommandRuntime.status]分别报告可执行程序可用性、Windows 沙箱就绪状态与恢复进度。

| 入口 | 执行范围与归属 |
| --- | --- |
| [沙箱命令][py:ExecCommandTool.invoke] | 工作目录默认只读，网络默认禁用。文件范围、联网、交互模式按本次请求审批。运行时需收到执行器对沙箱的确认才能报告启动成功。 |
| [宿主进程][py:HostProcessStartTool.invoke] | 在宿主用户权限下运行，审批展示文件和网络不受沙箱限制。运行时用独立执行器管理进程。沙箱请求失败不会自动转入此入口。 |
| [打开桌面应用][py:LaunchDesktopApplicationTool.invoke] | 应用归用户桌面。[桌面启动回执][workspace]不产生受管命令句柄，无法通过本次运行继续输入或终止该应用。 |

[部署校验回归][vendor-tests]覆盖版本与配套文件不匹配。[应用启动恢复回归][py:test_application_recovery_preserves_acceptance_without_process_ownership]验证重开后只保留接受事实。

## 批准之后仍可能没有启动

[命令准备][py:ExecCommandTool._parse]解析实际执行对象，区分跨轮复用的默认[会话工作区][workspace]、本次显式目录和[已激活 Skill 的执行快照][py:prepare_skill_snapshot]。同一轮内更新 Skill 时，按[实际绑定的包版本][skills]核对每条命令使用的脚本。托管 Python 命令由[环境管理器][py:ExecutionEnvironmentManager.resolve_command]解析。[审批明细][py:CommandApprovalDetails.to_dict]展示命令、工作目录、文件和网络权限、环境摘要，内部启动参数由宿主持有。托管依赖变更还要在命令成功后[提交环境版本][py:ExecutionEnvironmentManager.record_command_success]。

[启动流程][py:ExecCommandTool._invoke]以规范化明细申请一次授权。批准后复查风险指纹、路径身份和工作区条件，发现目标变化会在启动前中止。[登记准备状态][py:CommandRuntime.register_preparing_process]后已有 `process_id`，可响应取消。这个 ID 同时关联会话执行检查点和命令生命周期记录。此时可能还在准备目录或执行环境。

Windows 上，[工作区占用登记][py:WorkspaceRecoveryService.track_process]跟踪沙箱涉及的托管可写范围。宿主进程还登记全局占用，因为其写入范围可以超出当前目录。缺少 Windows Job 归属证据的平台不启用这套持久占用登记。见[授权期间目录被替换][py:test_replaced_directory_during_approval_never_starts_command]、[非 Windows Job 路径][py:test_without_owned_job_evidence_commands_leave_materialization_and_cleanup_available]和[托管环境保留期限][py:test_process_environment_is_kept_after_run_until_resources_are_closed]。

## 怎样解释一次命令的结果

[运行时][py:CommandRuntime.start_process]向执行器提交启动请求。[启动回执判定][py:CommandRuntime._record_start_failure]会同时核对已收到的响应和进程活动。确认请求未发出或启动前已拒绝时，才能据此判定未启动。若启动确认丢失，`process_start_outcome_unknown` 表示命令可能已经生效，保留原操作继续核对。见[丢失启动回执时只提交一次并保留占用][py:test_lost_start_response_never_releases_or_replays]。

- **等待完成的命令**使用 `buffered`。过程输出可先到界面，原调用等待终态，超时会请求终止。退出码为零仍要核对返回内容。例如图片收集失败时命令已执行，后续只需核对产物和读取权限。模型收到的是有长度上限的输出尾部，`dropped_bytes` 记录省略量。
- **交互式命令**使用 `streaming`。首次返回的是启动回执和本次运行的句柄。[继续交互][py:WriteStdinTool.invoke]与[请求终止][py:TerminateCommandTool.invoke]都核对当前运行持有的句柄。读取快照成功时仍需检查进程状态及退出码。运行收尾时[工具上下文][py:ToolRunContext.close_commands]请求终止遗留进程，后续运行不能沿用旧句柄。

[等待中的命令][py:CommandRuntime._command_wait]只在启动已确认、进程仍在运行且未到原截止时间时开放观察。交互式调用还要等输入写完，取得所等输出或结束等待后立即失效。命令准备、审批和启动结果未知时均不开放。插话不重置超时，也不重发输入。请求停止时再次核对会话、执行、进程和本次等待，最终状态由原调用确认。见[沙箱与宿主命令结束竞争][py:test_observing_buffered_wait_preserves_original_completion]和[交互输入只写一次][py:test_stdin_wait_only_observable_after_write_until_requested_output]。

| 问题 | 依据与局限 |
| --- | --- |
| 用户点停止后已经停了吗 | [终止处理][py:CommandRuntime.terminate]区分请求已受理、停止中和终态。等待到期可能返回 `process_termination_unconfirmed`，继续核对原进程。已确认的自然退出保留原结果。 |
| 程序执行到了哪一步 | [进程事件][py:CommandRuntime._handle_notification]分别记录退出码和输出关闭。`execution_result` 区分未启动、已退出、未知。`runtime_lost` 表示已失去可靠控制，无法由此推断副作用。 |
| 资源是否已释放 | [终态处理][py:CommandRuntime._finish]单列 `resource_state` 与证据。`exited` 可以和资源未核实同时出现。Windows 上取消或超时后，若仍需确认资源关闭，状态可停留在 `stopping`。 |
| 重连后卡片消失说明什么 | [桌面状态][desktop]按版本合并推送与快照。权威快照缺项或运行结束时会撤下剩余控制，将仍活动的本地进程标为失联。实际清理进度仍由运行时核对。 |

Windows 上，[执行器分配][py:ExecutorPool.acquire]分别限制宿主和沙箱并发。一个尚未结清的派发独占一条连接和所属 Job。另一条命令的常驻后代只影响它自己的资源确认，仍然可能阻止全局独占维护。域内名额用尽时新命令在派发前失败，老命令的输入、查询和终止仍沿原连接执行。连接复用须等上一操作结清且没有待回执的请求。

[资源核对][py:CommandRuntime._observe_executor_resources]按原操作和执行器身份检查主进程退出、输出关闭和作业内剩余进程。确认完成后才解除相应的工作区和托管环境占用。若终止时还没收到启动确认，[迟到回执][py:CommandRuntime._start_completed]只能用来核对原请求或继续停止该进程。[命令卡片][notice]区分记录时的未确认和同一进程后来确认的释放。两者都无法证明外部设备空闲。

回归覆盖[输出限制和句柄归属][process-tests]、[跨会话干扰及迟到回执][isolation]、[容量和控制][capacity]、[收尾与重试竞态][races]、[旧快照晚于推送返回][desktop-tests]和[定时中断后从 IM 续行][daily-recovery]。

## 重开后能恢复什么

**恢复工具记录时**，缓冲命令可以提供[有界输出证据][py:ToolExecutionEvidenceStore.observe_process_snapshot]。运行时先通知证据监听者，再向等待者发布终态。正常结果提交后可清理临时证据。旧实例中断时，[会话恢复][py:ToolTransactionReconciler._interrupted_result_from_evidence]按会话、运行、调用、操作及工具核对证据，匹配时可保留部分输出，业务结果仍未知。恢复历史不会重新启动命令。

**核对资源占用时**，以[生命周期存储][py:LifecycleStore]记录为准。它独立于会话结果和界面输出缓存，写入不可用时阻止派发。重开应用后，旧实例尚未核实的占用继续保留。可靠证据确认系统已重启时，可以解除旧资源阻塞，仍保留原执行结果。见[跨重启记录回归][journal-tests]。

**恢复 Windows 沙箱时**，[自动恢复][py:SandboxRecovery.run]让并发调用共享修复，每个调用至多使用一次恢复机会。[维护前检查][py:LifecycleStore.blockers]遇到活动沙箱任务或相关资源未核实时阻止修复。恢复成功后重新核对取消、授权和目标。已经尝试启动的命令，只有[确认未启动且关联准备工作已结束][py:LifecycleStore.reopen_unstarted]才可能在原调用中继续。独立修复请求有自己的身份和进度，修复成功只确认沙箱就绪。见[安全续行条件][py:test_runtime_only_retries_confirmed_unstarted_command]及[修复请求去重和取消][repair-tests]。

[approval]: tools-approvals.md
[py:CommandProcessSnapshot]: ../../../agent/src/agent/command_runtime/models.py
[py:CommandRuntime._command_wait]: ../../../agent/src/agent/command_runtime/runtime.py
[py:test_observing_buffered_wait_preserves_original_completion]: ../../../agent/tests/test_command_runtime.py
[py:test_stdin_wait_only_observable_after_write_until_requested_output]: ../../../agent/tests/test_command_runtime.py
[py:LifecycleRecord]: ../../../agent/src/agent/command_runtime/lifecycle/store.py
[dev-win]: ../../../scripts/dev/run.ps1
[dev-sh]: ../../../scripts/dev/run.sh
[packaged]: ../../../frontend/src-tauri/src/runtime_services/supervisor.rs
[py:_assemble_runtime]: ../../../agent_bridge/src/agent_bridge/assembly.py
[py:verify_codex_executable]: ../../../agent/src/agent/command_runtime/vendor.py
[py:CommandRuntime.status]: ../../../agent/src/agent/command_runtime/runtime.py
[py:ExecCommandTool.invoke]: ../../../agent/src/agent/command_runtime/tools.py
[py:HostProcessStartTool.invoke]: ../../../agent/src/agent/command_runtime/tools.py
[py:LaunchDesktopApplicationTool.invoke]: ../../../agent/src/agent/desktop_applications/tool.py
[vendor-tests]: ../../../agent/tests/test_command_runtime_vendor.py
[py:test_application_recovery_preserves_acceptance_without_process_ownership]: ../../../agent/tests/test_session_recovery.py
[py:ExecCommandTool._parse]: ../../../agent/src/agent/command_runtime/tools.py
[skills]: skills.md
[workspace]: session-workspace.md
[py:prepare_skill_snapshot]: ../../../agent/src/agent/command_runtime/skill_snapshot.py
[py:ExecutionEnvironmentManager.resolve_command]: ../../../agent/src/agent/execution_environment/manager.py
[py:CommandApprovalDetails.to_dict]: ../../../agent/src/agent/command_runtime/models.py
[py:ExecutionEnvironmentManager.record_command_success]: ../../../agent/src/agent/execution_environment/manager.py
[py:ExecCommandTool._invoke]: ../../../agent/src/agent/command_runtime/tools.py
[py:CommandRuntime.register_preparing_process]: ../../../agent/src/agent/command_runtime/runtime.py
[py:WorkspaceRecoveryService.track_process]: ../../../agent/src/agent/session_workspaces/recovery.py
[py:test_replaced_directory_during_approval_never_starts_command]: ../../../agent/tests/test_workspace_command_integration.py
[py:test_without_owned_job_evidence_commands_leave_materialization_and_cleanup_available]: ../../../agent/tests/test_workspace_command_integration.py
[py:test_process_environment_is_kept_after_run_until_resources_are_closed]: ../../../agent/tests/test_managed_command_environment.py
[py:CommandRuntime.start_process]: ../../../agent/src/agent/command_runtime/runtime.py
[py:CommandRuntime._record_start_failure]: ../../../agent/src/agent/command_runtime/runtime.py
[py:test_lost_start_response_never_releases_or_replays]: ../../../agent/tests/test_workspace_command_integration.py
[py:WriteStdinTool.invoke]: ../../../agent/src/agent/command_runtime/tools.py
[py:TerminateCommandTool.invoke]: ../../../agent/src/agent/command_runtime/tools.py
[py:ToolRunContext.close_commands]: ../../../agent/src/agent/tool_runtime/context.py
[py:CommandRuntime.terminate]: ../../../agent/src/agent/command_runtime/runtime.py
[py:CommandRuntime._handle_notification]: ../../../agent/src/agent/command_runtime/runtime.py
[py:CommandRuntime._finish]: ../../../agent/src/agent/command_runtime/runtime.py
[desktop]: ../../../frontend/src/stores/commandRuntime.ts
[process-tests]: ../../../agent/tests/test_command_runtime.py
[desktop-tests]: ../../../frontend/src/stores/commandRuntime.test.ts
[py:ToolExecutionEvidenceStore.observe_process_snapshot]: ../../../agent/src/agent/sessions/tool_execution_evidence.py
[py:ToolTransactionReconciler._interrupted_result_from_evidence]: ../../../agent/src/agent/sessions/recovery.py
[py:LifecycleStore]: ../../../agent/src/agent/command_runtime/lifecycle/store.py
[journal-tests]: ../../../agent/tests/test_command_lifecycle_store.py
[py:SandboxRecovery.run]: ../../../agent/src/agent/command_runtime/recovery.py
[py:LifecycleStore.blockers]: ../../../agent/src/agent/command_runtime/lifecycle/store.py
[py:LifecycleStore.reopen_unstarted]: ../../../agent/src/agent/command_runtime/lifecycle/store.py
[py:test_runtime_only_retries_confirmed_unstarted_command]: ../../../agent/tests/test_sandbox_recovery.py
[repair-tests]: ../../../agent/tests/test_sandbox_recovery_operations.py
[py:ExecutorPool.acquire]: ../../../agent/src/agent/command_runtime/executors.py
[py:CommandRuntime._observe_executor_resources]: ../../../agent/src/agent/command_runtime/runtime.py
[py:CommandRuntime._start_completed]: ../../../agent/src/agent/command_runtime/runtime.py
[notice]: ../../../frontend/src/pages/chat/components/commandRuntimePresentation.ts
[isolation]: ../../../agent/tests/test_command_executor_isolation.py
[capacity]: ../../../agent/tests/test_command_executor_capacity.py
[races]: ../../../agent/tests/test_command_executor_races.py
[daily-recovery]: ../../../agent_bridge/tests/test_scheduled_command_qq_recovery.py
