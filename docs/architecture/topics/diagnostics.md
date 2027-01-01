# 问题反馈与诊断证据

用户说「发了附件，窗口卡住，重开以后又正常了」。这里有三个时间点。收件记录回答当时保存了什么，进程与窗口记录描述故障前后的变化，导出时的服务快照只描述重开后的状态。**先把每份证据归到对应的会话、进程和构建，再判断哪一步出了问题。**

## 从哪里找当时的记录？

| 要核对的现象 | 事实来源与适用范围 |
| --- | --- |
| 输入是否已处理，工具有没有返回 | 按[会话和执行归属][meaning]核对收件、采纳、回复段和工具调用 ID。用 [Bridge 日志][bridge]补充调用过程。记忆模块另写 `memory.log`，关闭向根日志传播。[语音服务][voice]独立配置文件日志，文件不可写时可降级。 |
| 启动慢、后台服务消失 | [桌面运行日志][runtime]以进程会话区分多次启动。[启动时间线][py:summarize_startup_timeline]保留失败和中断。并行校验的累计工作量可能大于实际经过的时间。服务退出与桌面进程退出各有记录。 |
| 桌宠无响应、黑屏、窗口层级异常 | [Windows Shell 记录][shell]保留窗口状态和事件，[WebView2 观察器][webview]记录进程异常与取证结果。桌宠输入和渲染历史各有保留范围与丢样记录。渲染调用完成仍需其他证据确认屏幕实际呈现。多个窗口也可能记录同一次共享进程故障。 |
| 应用退出、升级后异常 | [原生崩溃采集][capture]仅支持 Windows，其他平台的[采集状态][crash]为 `unsupported-platform`。按事故发生时的构建与进程创建身份核对记录。单次 panic 还需核对退出记录。安装尝试、当前磁盘文件校验和最近观察到的服务就绪身份分别回答不同时间的问题。 |

Python 的[日志目录][py:log_dir]与[桌面路径][paths]按平台约定定位。开发、隔离安装与生产环境可能使用不同的[日志和数据根][config]。轮转、写入失败、进程突然退出都可能留下缺口。导出桌宠历史时只读保留记录并附可用的当前状态，无需等待页面响应或强制刷新日志。故障前最后一条记录只给出最后一次已知状态。

Bridge、Memory 和 Voice 的普通文件日志在各自进程中分批写入。看到 `file_log_gap` 时，`dropped` 表示未进入写入批次的条数，`unconfirmed` 表示此前写入失败后无法确认的条数。崩溃或持续写入失败时，尾部可能连这条提示也没有。会话收件、命令修复和崩溃现场各用原有的持久化路径。

桌宠输入历史与覆盖摘要分开更新，摘要中的进度可能滞后。渲染健康状态无变化时不重复替换，不能用状态文件修改时间推断动画是否停顿。Windows Shell 在本地分段内复用相同快照，导出时按记录校验并还原完整的历史。引用无法确认时，导出报告缺口，从下一份可信的完整快照恢复。不要把 `current.json` 当作缺失时段的窗口状态。

## 用户选择了哪些内容？

[聊天页反馈入口][chat]可预选当前会话。[帮助与反馈][panel]合并普通和归档会话，允许多选或只导出基础信息。用户可补充说明。生成操作只把 ZIP 保存到本机下载目录，分享由用户另行决定。

- **日志和会话独立选择。** [近期日志][selection]从允许的文件尾部取样，同族轮转文件共享读取预算，还受总字节数限制。选择全部日志也只能取回本机仍保留的文件。所选会话共用一项范围设置，按最近若干轮或全部历史导出。扩大日志或会话的范围都不会开启安装文件校验。
- **附件和安装校验独立选择。** [归档器][bundle]只从 `user_message` 收集附件候选，按资源 ID 合并引用。仅在 `user_input_received` 中出现的附件可见于会话事件，却可能缺席附件清单，即使勾选原件也一样。判断原件是否仍存在，还要查[会话引用与附件库][attachments]。默认核对候选元数据、文件存在性和大小，选择原件后才对暂存内容计算散列。附件 `not_requested` 与安装文件 `not_checked` 都表示本次未校验相应内容。
- **原始材料仍可能含隐私。** 文字过滤已知凭据和可识别的敏感字段，无法保证清除聊天、工具参数与结果、日志或问题描述里的私人内容。包中排除记忆库、人格资源、原始设置、完整环境和未选会话文件。手动渲染截图需要勾选，保留的自动恢复事故截图会随导出附带，可能拍到其他应用，可在导出前清除。Windows 上采集的[原始崩溃转储][dump]要求本次单独选入，内存内容未经脱敏。

## 选了最近一轮，为什么缺少最初的问题？

[存储读取][py:JsonlSessionStore.diagnostic_stream]在读锁内固定文件句柄和长度，释放锁后读取该前缀。[范围投影][py:stream_prefix]保留会话元数据，从尾部逆向查找边界。每条有效的 `user_message`、`user_input_received` 或 `system_trigger` 都占一个名额。一次桌面对话中的两次插话可以占两个名额。编辑后失活的事件不参与计数，落在所选区间内的旧内容仍可随改写记录一起导出。

新收件只保留正文、附件、引用和部分执行关联字段。内部快照、模型上下文、技能目录状态和提供方推理续接正文只留标记，外部引用不展开。由此可以核对事件顺序，单凭导出内容无法还原提供方收到的完整请求。若要判断回答偏差，需要另核对当次模型可见输入与工具反馈，缺失时保留未知。

范围投影借助临时文件恢复时间顺序。[Bridge 流][py:stream_session_records]用有界队列交接，断连可中止扫描。[桌面接收端][stream]逐条处理，每收到一块数据就重置空闲超时。最近范围通常只读头部和相关尾部，跨越大记录仍需读取对应字节。全量选择、单条大事件、原件和全文件校验都会增加读写或暂存成本。轮数无法限定 ZIP 大小。

## 怎样判断导出是否完整？

[桌面后台任务][job]在同一实例中一次只允许一个导出。离开页面后任务仍可继续。[页面同步][sync]按任务序号和版本拒绝旧快照。取消请求先进入取消中，清理后再给终态。归档器写完临时 ZIP 并同步后发布，避免覆盖已有文件，发布后取消无法撤回。包内计时截至写入清单前，总耗时看任务结果。

1. 先核对 [生产契约][contract]和[实际校验][validate]。写包前检查清单字段、能力、必需条目与允许的路径。[离线检查][py:inspect_bundle]拒绝重名和不安全路径，可校验 CRC，并报告无法解释的能力。旧包未声明新能力时只说明没有这项采集依据。
2. 比对请求与实际纳入的会话 ID。流缺少终末 `coverage`、身份不符或中途失败时，该会话采集失败。能返回范围但有损坏记录时，包可保留已读内容并标记 `partial`。按 `gaps` 和 `completeWithinRequestedRange` 判断缺口。范围以外的早期历史和超出近期日志预算的部分属于主动省略。
3. `complete` 仍可能附历史退出记录不全的警告，任务结果还可能报告临时文件清理失败。先查各项覆盖范围和事故身份，只取能区分原因的最小相关片段。日志缺行、转储过期或平台不支持时，缺失本身无法排除故障。

交叉验证见[选项及隐私提示][panel-tests]、[范围与大记录][range-tests]、[断连和错误][stream-tests]、[任务乱序][sync-tests]及[新旧包、隐私与缺口][consumer-tests]。

[meaning]: session-semantics.md
[bridge]: ../../../agent_bridge/src/agent_bridge/app.py
[voice]: ../../../voice_bridge/src/voice_bridge/app.py
[runtime]: ../../../frontend/src-tauri/src/runtime_observability.rs
[py:summarize_startup_timeline]: ../../../.cursor/skills/inspect-agent-friend-diagnostics/scripts/inspect_bundle.py
[shell]: ../../../frontend/src-tauri/src/shell_diagnostics/manager.rs
[webview]: ../../../frontend/src-tauri/src/webview_diagnostics/mod.rs
[capture]: ../../../frontend/src-tauri/src/native_crash/mod.rs
[crash]: ../../../frontend/src-tauri/src/native_crash/store.rs
[py:log_dir]: ../../../agent/src/agent/paths.py
[paths]: ../../../frontend/src-tauri/src/paths.rs
[chat]: ../../../frontend/src/pages/chat/components/ChatContentSurface.tsx
[panel]: ../../../frontend/src/pages/settings/components/FeedbackDiagnosticsPanel.tsx
[selection]: ../../../frontend/src-tauri/src/diagnostics/selection.rs
[bundle]: ../../../frontend/src-tauri/src/diagnostics/mod.rs
[dump]: ../../../frontend/src-tauri/src/diagnostics/native_crash_export.rs
[py:JsonlSessionStore.diagnostic_stream]: ../../../agent/src/agent/sessions/store.py
[py:stream_prefix]: ../../../agent/src/agent/sessions/diagnostic_export.py
[py:stream_session_records]: ../../../agent_bridge/src/agent_bridge/routes/session_reads.py
[stream]: ../../../frontend/src-tauri/src/diagnostics/session_stream.rs
[job]: ../../../frontend/src-tauri/src/diagnostics/job.rs
[sync]: ../../../frontend/src/stores/diagnosticExport.ts
[contract]: ../../../frontend/src-tauri/src/diagnostics/bundle-contract-v1.json
[validate]: ../../../frontend/src-tauri/src/diagnostics/contract.rs
[py:inspect_bundle]: ../../../.cursor/skills/inspect-agent-friend-diagnostics/scripts/inspect_bundle.py
[panel-tests]: ../../../frontend/src/pages/settings/components/FeedbackDiagnosticsPanel.test.ts
[range-tests]: ../../../agent/tests/test_diagnostic_session_export.py
[stream-tests]: ../../../agent_bridge/tests/test_diagnostic_stream.py
[sync-tests]: ../../../frontend/src/stores/diagnosticExport.test.ts
[consumer-tests]: ../../../scripts/check/test_diagnostic_bundle_contract.py
[config]: configuration.md
[attachments]: attachments.md
