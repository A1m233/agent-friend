# 启动与数据读取

## 已经看到气泡，首条消息还在等什么？

1. [桌面启动输入][startup-text]只在当前窗口为明确新建或已核实创建身份的原会话保留一条普通文字。目标未定时保留草稿。气泡和等待提示可以先出现。本地等待不会为这条消息创建服务端执行、启动计时或提供撤回操作，也不会跨重启自动补发。
2. [桌面壳][shell]可在服务准备期间展示窗口。安装态仍[逐文件验证][package]，[迁移恢复][migration]失败会阻止普通启动。提交要等连接、模型配置、运行校准和目标条件就绪。响应丢失按[原请求核对收件][persistence]，打开历史失败也要保留已确认的收件事实。
3. 回执可以早于执行者绑定。核对一次发送时，分别追踪提交、持久化收件、[调度开始与日志中的执行开始][lifecycle]、[具体输入的采纳][meaning]和首个主模型请求。测量各自的时间和次数，避免把客户端收到回执的时间当成服务端开始执行的时间。

**重连时会重复查几次？** 首页未选会话也要[校准全局运行][sync]。启动、上线和推送重连同时触发时，共用在途的运行列表查询。校准、历史刷新与手动回查也可共用[同一条消息的在途回执查询][delivery]。Bridge 换代后应重新查，不等待旧实例的响应。

### 同一会话正在预热或恢复

[收件路由][input-route]从入场校验起取得[前台优先权][py:SessionManager.foreground_execution]，[执行端][requests]接续保护恢复、绑定和重试。期间轮询不能重启预热。未完成的预读可以取消，仍有效的就绪结果连同写入租约交给前台。

[预热][preparation]只保留一个候选，60 秒过期。[驻留维护][residency]将候选、查询和搜索缓存计入空闲池预算，按对象与版本复核后再释放执行资源。活跃执行、语音、审批、进程和未决工具仍受保护。后台陪伴在本次调度结束后可以释放，下次从原会话唤醒。参见[回收与使用竞态][residency-tests]及[释放后续聊][reopen-tests]。

预热确需完整遍历且缺少收件索引时，沿途记录[物理行位置][admission]，包括未被业务历史采纳的候选。核对完整来源后再尝试发布。前台进场、锁冲突或版本变化时可放弃，不把收件位置当成可展示的消息。命中已确认模型窗口时无需为此重读历史。见[原始位置、抢占与失败回归][prepared-receipts]。

首次由前台收件读到原始历史且没有可用定位时，[执行读取][receipt-execution]可同时消费物理记录。前台核实来源和刚写入的收件后才允许执行读取结束并发布索引。每个存储实例最多一个消费者，队列受行数与字节预算限制。无法跟上、取消或来源变化时先保证收件，执行端可以重新读取。单独轮询回执不会启动该流程。见[接手、过期和回退][receipt-execution-tests]。

冷切模型核验过的历史可在同一个预热槽中保留。设置操作完成即释放临时写租约，后续写入重新取得租约并核对边界。直接执行和预热均可使启动核查让路。取消不能免除未决事务核查。见[设置交接][setting-handoff]和[启动恢复][startup-recovery]。

[后台工具事务恢复][py:ToolTransactionReconciler.reconcile_known_sessions]按[绑定状态][py:SessionManager.startup_recovery_status]让出只读工作，先查其他会话。只有同一恢复器、同一创建身份的驻留执行者才可接管。未成功绑定仍需补查，进入写入阶段后前台到来不能中断修复。

Bridge 启动时，[会话目录和工具事务核查][py:SessionDirectory.recovery_sources]可共用一次来源发现。已有可用目录时，导航先返回已有页，后台核对来源。目录读取失败时，工具事务仍可独立发现并核查，不能从目录里的一条摘要判断工具是否已执行。

核对[视图切换与回执乱序][startup-tests]、[前台抢占、绑定失败与退出][contention]。Windows 安装态分段测量见[脚本索引][scripts]的 `startup-profile first-chat` 和 [195 实测边界][measurements]。本机模型替身的请求到达时间不含真实推理耗时。首次缺索引与保留索引重开要分组。

## 要读哪一部分会话？

| 业务任务 | 入口与成本边界 |
| --- | --- |
| 查身份、配置或指定消息 | 从 [session_reader][py:session_reader] 选用 `identity`、`state` 或 `events_by_id`。能力缺失时明确失败，不能回退到整份会话。 |
| 浏览或更新[会话目录][directory] | 无筛选时从[时间与 ID 的排序位置][py:read_page]双向取页，深页不跳读前面所有行。已知目标按 ID 查。单个会话变化只核对相关来源，按[目录进度][py:NavigationIndex.changes]补读受影响的行。固定页大小和变化量，增加无关会话，检查[文件打开、枚举及数据库工作量][directory-cost]。 |
| 核对收件或运行是否已存在 | [收件快照][py:SessionReader.input_snapshot]可以只建立位置索引并核实来源，避免先生成完整展示数据。保留[失活记录、并发追加和来源替换的验证][input-tests]。 |
| 合并多项业务判断 | 在[同一版本快照][py:SessionReader.snapshot]内按[业务目的][meaning]选查询。版本变化时旧结论失效。短锁只允许有界重试纯读取，不能连带重放调用方的写入。 |
| 打开聊天历史 | [按轮分页][py:SessionManager.query_page]。在[历史路由][history-route]中仅指定 `view=active` 仍会读全部有效历史，还需要 `turn_limit`。见[分页与游标失效回归][pages]。 |

## 没有新通知，后台还在做什么？

[NotificationService.run_once][py:NotificationService.run_once]分别检查工作区、记忆投影与生成队列。通知已展示，写入记忆仍可能在重试。[记忆候选][py:NotificationStore.memory_candidates]按重试时间分批取待处理的展示回执，[领取生成任务][py:NotificationStore.claim_next]先查有无待办，空队列无需占用写事务。空闲线程等待本地变更，并保留到期重试和外部写入复查。

[桌面通知][notifications]的[增量同步][py:NotificationService.snapshot_since]还要复核未结束的投递。[账本游标][py:NotificationStore.snapshot_since]有效时只返回变化，包含失效记录。首次同步或游标失效允许取完整快照。

[空闲增长回归][py:test_idle_notification_cost_is_independent_of_completed_history]固定零待办、游标已追平，仅增加已处理通知。它合计检查一次后台处理与一次增量同步的 SELECT 次数、SQLite 虚拟机步数，并排除主动申请写事务。单条 SQL 也可能扫描整个账本。唤醒遗漏、外部提交和失败重试由同文件的并发与恢复用例另验。

## 每次模型请求和工具审批都要重读会话吗？

驻留会话按[采纳顺序增量更新][py:AppliedHistory.extend]压缩来源、目标与审批可见证据。审批取提案当时可见的范围。摘要可复用已核实的业务前缀，每次仍需核对当前模型历史。改写、失效和冷恢复按原始资料重新确认。见[对照全量重放及读取成本回归][projection-cost]，其中的事件访问次数只度量指定内存路径。

模型提交复用已核验的前缀，普通追加只编码新增项。局部修改只保存变化项，从首个变化位置重新计算历史摘要。请求校验证据按消息联合复用摘要、角色和来源域。首次重放逐条校验，超出内存预算的模型条目在最终采用对应窗口时才重新展开。[历史大字段][cold-history]按原始行位置和摘要取回。用户文本仍用于每轮来源和工具证据核对。见[提交编码回归][rollout-cost]。

[执行恢复][window-reader]从主日志中已确认的独立模型窗口起读，核对父提交和后续变化。业务索引提供[位置和冷正文引用][business-execution]。首个窗口、压缩生效、旧数据过渡和重放预算到达时允许重写当前有效窗口。位置证据缺失或无法核实时回到完整核验。业务变化可以复用旧提交，是否精确续接由当前请求另行判断。见[独立读取回归][window-tests]和[追加、替换与中断][revision-tests]。

启用自动召回时，完整执行或业务读取可沿用这次遍历准备[召回索引][recall-index]。版本不符或提前退出时不发布。仅位置变化的追加允许短暂合并，消息、编辑、终态或读取触发核实与推进。专用收件路径不为此建库。见[同源读取与失效回归][recall-tests]。

## 何时允许完整读取？

[py:AppliedHistory.extend]: ../../../agent/src/agent/sessions/active_history.py
[projection-cost]: ../../../agent/tests/test_session_request_history.py
[window-tests]: ../../../agent/tests/test_218_reader.py
[rollout-cost]: ../../../agent/tests/test_session_rollout_v2.py
[preparation]: ../../../agent/src/agent/sessions/preparation.py
[admission]: ../../../agent/src/agent/sessions/business_index/admission.py
[prepared-receipts]: ../../../agent/tests/test_prepared_receipts.py
[receipt-execution]: ../../../agent/src/agent/sessions/business_index/receipt_execution.py
[receipt-execution-tests]: ../../../agent/tests/test_218_receipt_execution.py
[setting-handoff]: ../../../agent/tests/test_218_edits.py
[startup-recovery]: ../../../agent/tests/test_startup_recovery_scan.py
[residency]: ../../../agent_bridge/src/agent_bridge/session_residency.py
[residency-tests]: ../../../agent_bridge/tests/test_session_residency.py
[reopen-tests]: ../../../agent/tests/test_recovery_after_eviction.py
[window-reader]: ../../../agent/src/agent/sessions/checkpoint_reader.py
[business-execution]: ../../../agent/src/agent/sessions/business_index/execution.py
[cold-history]: ../../../agent/src/agent/sessions/cold_history.py
[revision-tests]: ../../../agent/tests/test_execution_recovery_217.py
[recall-index]: ../../../agent/src/agent/sessions/recall/index.py
[recall-tests]: ../../../agent/tests/test_execution_recall_projection.py

- 首次建索引、来源变动无法证明前缀连续、损坏核验或执行恢复可能需要扫描日志。把这些成本与健康定点查询分开，取消或失败不能发布不完整结果。
- 初次迁移、启动校准、[外部监听][py:DirectoryWatcher]重建或管理变更记录断档可核对全部来源。普通外部写入按路径或会话 ID 核对，监听正常且空闲时无需轮询全部日志。规范化的完整标题可直接定位。别名、任意子串匹配及显式全量列举可能遍历目录。见[监听恢复和同大小替换回归][watch-tests]。
- 模型提交写入后丢失回执，且写入方能确认文件同步成功时，才用 `rollout_write_confirmation` 回读日志，核对本次完整追加、提交链与文件版本。同步结果仍未知时暂停，不能借重试再次追加。见[丢失回执回归][py:test_lost_write_reply_only_publishes_a_confirmed_identical_commit]。
- 完整导出、旧版未分页历史和[全文召回][py:SessionReader.recall_text]按各自契约覆盖所需范围。全文排名需要相关文本，内部模型记录无需随之装载。
- [维护读取][maintenance]声明具体用途。例如[附件回收][py:reconcile_attachments]要核对多处持有者，包含已失活记录。证明不足时重查，核对失败则放弃清理。完整范围见[原件回收条件][attachments]和[附件转交与回收回归][attachment-tests]。

沿 [183 读取审计][audit]追查历史消费者时，先看实施后的迁移对账，再核对当前调用链。[结构检查][structure]覆盖已知全读入口与回调。判断业务范围是否合适，还需固定结果量，增加无关历史，覆盖命中、未命中和空页。对照[冷热读取回归][read-tests]与[输入查询回归][input-tests]，同时检查 SQL 步数、[正文解码量][read-cost]、[文件读取量][file-cost]和内存遍历。有效上下文或实际输出本身增长时，单独记录这部分开销。

[startup-text]: ../../../frontend/src/stores/startupText.ts
[py:test_lost_write_reply_only_publishes_a_confirmed_identical_commit]: ../../../agent/tests/test_session_rollout_v2.py
[sync]: ../../../frontend/src/stores/sessionSync.ts
[delivery]: ../../../frontend/src/stores/chatInputDelivery.ts
[shell]: ../../../frontend/src-tauri/src/lib.rs
[persistence]: session-persistence.md
[meaning]: session-semantics.md
[input-route]: ../../../agent_bridge/src/agent_bridge/protocols/ag_ui/routes.py
[py:SessionManager.foreground_execution]: ../../../agent/src/agent/sessions/manager.py
[requests]: ../../../agent_bridge/src/agent_bridge/session_requests/service.py
[py:ToolTransactionReconciler.reconcile_known_sessions]: ../../../agent/src/agent/sessions/recovery.py
[py:SessionDirectory.recovery_sources]: ../../../agent/src/agent/sessions/navigation/service.py
[directory]: history-access.md
[py:read_page]: ../../../agent/src/agent/sessions/navigation/paging.py
[py:NavigationIndex.changes]: ../../../agent/src/agent/sessions/navigation/index.py
[py:DirectoryWatcher]: ../../../agent/src/agent/sessions/navigation/watcher.py
[directory-cost]: ../../../agent/tests/test_219_scale.py
[watch-tests]: ../../../agent/tests/test_219_watcher.py
[py:SessionManager.startup_recovery_status]: ../../../agent/src/agent/sessions/manager.py
[startup-tests]: ../../../frontend/src/stores/startupText.test.ts
[contention]: ../../../agent_bridge/tests/test_startup_input_contention.py
[scripts]: ../../../scripts/README.md
[measurements]: ../../requirements/195-data-access-and-runtime-performance/progress.md
[py:session_reader]: ../../../agent/src/agent/sessions/reading/reader.py
[py:SessionReader.input_snapshot]: ../../../agent/src/agent/sessions/reading/reader.py
[input-tests]: ../../../agent/tests/test_session_input_queries.py
[py:SessionReader.snapshot]: ../../../agent/src/agent/sessions/reading/reader.py
[py:SessionManager.query_page]: ../../../agent/src/agent/sessions/manager.py
[history-route]: ../../../agent_bridge/src/agent_bridge/routes/meta.py
[pages]: ../../../agent_bridge/tests/test_session_history_pages.py
[py:NotificationService.run_once]: ../../../agent_bridge/src/agent_bridge/notifications/service.py
[py:NotificationStore.memory_candidates]: ../../../agent/src/agent/notifications/store.py
[py:NotificationStore.claim_next]: ../../../agent/src/agent/notifications/store.py
[py:NotificationService.snapshot_since]: ../../../agent_bridge/src/agent_bridge/notifications/service.py
[py:NotificationStore.snapshot_since]: ../../../agent/src/agent/notifications/store.py
[py:test_idle_notification_cost_is_independent_of_completed_history]: ../../../agent_bridge/tests/test_notifications.py
[maintenance]: ../../../agent/src/agent/sessions/reading/maintenance.py
[py:SessionReader.recall_text]: ../../../agent/src/agent/sessions/reading/reader.py
[py:reconcile_attachments]: ../../../agent_bridge/src/agent_bridge/attachment_reconciliation.py
[attachment-tests]: ../../../agent/tests/test_attachment_reference_indexes.py
[audit]: ../../requirements/183-unified-session-reading/read-audit.md
[structure]: ../../../agent/tests/test_session_reading_architecture.py
[read-tests]: ../../../agent/tests/test_session_reading.py
[read-cost]: ../../../agent/src/agent/sessions/reading/observation.py
[file-cost]: ../../../agent/src/agent/sessions/file_observation.py
[package]: packaging.md
[migration]: migration.md
[lifecycle]: execution-lifecycle.md
[notifications]: notifications.md
[attachments]: attachments.md
