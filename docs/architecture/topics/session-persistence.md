# 会话写入与恢复

## 一条普通真人输入如何交接

服务端在写入时已经知道这条输入归哪次执行。遇到“界面还在等，能否再发”，沿下图分别核对服务端已经记录的事实和客户端掌握的证据。

```mermaid
flowchart TD
    start[用户发送] --> display[桌面可先显示气泡]
    start --> submit[提交带身份的请求]
    submit --> replay{原请求已有匹配回执吗}
    replay -->|是| known[客户端确认收件]
    replay -->|否且允许提交| route{服务端仍接受本轮插话吗}
    route -->|是| current[归入当前执行]
    route -->|否| next[新建或排入后继执行]
    current --> receipt[持久化带归属的收件]
    next --> receipt
    submit -.响应丢失.-> lookup[按原请求核对]
    lookup -->|查到原回执| known
    lookup -->|结果仍不明| wait[保留未确认状态]
    receipt -->|回执到达| known
    receipt --> human[可供编辑与真人交互查询]
    receipt -->|执行采纳时| applied[记录采纳]
    applied --> result[生成后续回复段或执行工具]
    result -->|执行结束且策略允许| notice[按执行事实通知]
```

图中箭头表示可能的依赖。新消息的[接收截止与后继交接][lifecycle]由服务端判定。客户端拿到回执不决定执行进度，中断可以留下未采纳输入。显式继续、编辑重发和定时任务各有[执行边界][semantics]，审批也能[单独触发提醒][notice]。

## 发送后没拿到回执，能否再发

超时或 503 既可能发生在写入前，也可能发生在日志追加后。普通桌面发送和启动首发都通过[带目标的收件路由][routes]提交。响应丢失后，[桌面收件协调][delivery]保留原目标、消息 ID 和内容，携原请求查 `POST /ag-ui/input/targeted/receipt`。**重连校准和历史刷新只核对，不补交。** 发送时丢失确认、手动重试或同一会话准备提交下一条时，按下表处理先前的未确认输入。

| 核对结果 | 可以做什么 |
| --- | --- |
| 已找到匹配回执 | 恢复原消息与 `ownerRunId`。[执行归属与采纳][semantics]另有依据。 |
| 已有会话的创建时间仍匹配、允许写入，回查明确返回 `404 input_not_found` | 同次核对期间实例未变、原目标和发送条件仍有效，才可原样补交。 |
| 明确新建的请求查不到收件 | 保留未确认，不能再次创建。 |
| 未知路由的 404、回查冲突、同名重建或暂时读不到 | 保留未确认，不换 ID、不改投、不降级到无目标接口。回查失败不能据此认定原提交被拒。 |

[SessionRequestService.lookup_target_input][py:SessionRequestService.lookup_target_input] 限时等待在途写入。新建记录用提交时的请求指纹定位，包含有序的附件草稿 ID 和类型。核对已写入消息时，[verified_receipt][py:verified_receipt] 从原事件还原已发布附件和当时确定的引用来源角色，再比对落盘指纹。草稿过期或引用锚点后来失活都不需要重新上传或改写原消息。

新建请求已有匹配的[创建记录][py:SessionRequestStore.input_creation]，却查不到对应会话时，服务端无法区分创建中断和事后删除。此时返回 `503 input_unconfirmed`，客户端保留未确认状态，不自动补建。

Bridge 的 [SessionRequestService.receive_human][py:SessionRequestService.receive_human] 先查原消息，包括已失活的记录。重复提交匹配时返回原回执及其 `ownerRunId`，避免重复执行。[查到收件记录][py:confirmed_input_event]还须[确认对应日志版本已同步][py:JsonlSessionStore.confirm_journal_version]。遇到索引短锁，只对纯读做有限重试。持续争用或同步无法确认时可返回 503。即使执行绑定失败后找回回执，也不能据此补写采纳或重跑。

回归覆盖[丢回执与同步失败][py:test_recover_original_receipt_without_replaying_failed_execution]、[收件前后索引争用][py:test_targeted_input_can_claim_preload_after_index_contention]、[原目标被重建][py:test_conditional_first_input_and_replay]、[附件过期、引用变化和归档后回查][ordinary-receipts]，以及桌面的[换代回查与连续输入][ordinary-test]和[已有启动目标原样补交、新建禁止重复创建][startup-test]。

## 谁能继续写历史

会话正文以已提交的 JSONL 日志为准。[会话变更][py:SessionManager.mutation]按会话串行，核实版本与请求指定的创建身份，复用驻留或预热交接的写入租约，必要时临时取得租约。[执行者][writer]只能用自己的租约，旧对象不能接着写同 ID 的新会话。先写日志，再推进驻留视图。短期变更锁不跨模型调用或外部投递。

[收件写入][py:SessionManager.append_received_input]遇到未恢复的断尾时，冷会话在同一租约内校验已有提交、建立恢复段，再协调遗留工具事务、刷新读取快照并追加。普通写入不能跳过断尾。中段损坏、已提交历史无法校验或版本不兼容时保留现场，拒绝继续写入。见[断尾后的首次收件][py:test_first_http_input_after_a_torn_write_recovers_and_completes]和[中段损坏反例][py:test_new_torn_tail_cannot_hide_an_earlier_unrecovered_gap]。

### 业务记录和模型历史的提交时点

每个活动分支从最后可验证的模型提交继续。收件、采纳、模型接受和工具执行各有独立证据。新增事实按采纳顺序补入，允许一次提醒产生不同标识的历史状态。已有摘要仍有效时，保留它和未受影响的模型项。校验失败时保护原始记录，不能用全量聊天消息替换已建立的模型历史。

普通重开按[来源版本与边界][revision]核对文件，原文件的标识、长度、时间及采样范围都未改变的中部改写可能无法察觉。该结果只支持日常复用，不能充当整份文件的摘要。编辑恢复、可疑写入与原始正文定位分别核对相应字节。快照失效、未决工具或未确认的提交不会授权重新执行。参见[业务增量与强校验对照][revision-tests]。

[revision]: ../../../agent/src/agent/sessions/execution_cache/revision.py
[revision-tests]: ../../../agent/tests/test_execution_recovery_217.py

新会话不再生成独立的 `.execution` 文件。已确认的独立 v3 分段从段首重建模型历史，业务事实按同一来源版本重新协调。位置提示只保存边界及来源凭据。[旧会话过渡][checkpoint-migration]保留旧前缀，按需建立独立分段。只有绕开旧快照重读核对成功，并在写租约和维护保护下再次确认文件身份，才清理该会话的旧文件。竞争、校验失败和中断后允许重试。见[迁移和续聊回归][migration-tests]。

[checkpoint-migration]: ../../../agent/src/agent/sessions/checkpoint_migration.py
[migration-tests]: ../../../agent/tests/test_218_migration.py

新写入的 v3 段可以接续[已核验的 v1 父提交][py:test_read_v1_then_append_a_v3_segment_over_the_verified_parent]或[旧版 v2 提交][mixed-history]。模型条目只从直接父提交按顺序保留，追加和[局部替换][local-edits]校验位置、来源及完整结果。准备阶段保存的条目须在同一父版本下由提交确认，未采纳的请求不会进入模型窗口。摘要和工具精简行带有所属提交，业务读取和执行恢复都只展示[绑定成功的内容][py:committed_context_events]。进程在提交前退出时，即使每行都能解析，候选也不生效。物理维护仍保留原行。见[中断后的冷热读取对照][publication-tests]。

旧会话完全没有模型历史时可初始化一次。检测到[旧版主动投递使历史重新展开][py:is_expanded_delivery]时暂停执行。维护入口默认在隔离副本上核验，明确应用才备份并发布。证据不足时不改动原件。见[旧历史恢复与拒绝用例][expansion-tests]。

## 编辑重发中断后看哪段历史

[确定编辑目标][semantics]后，[Conversation.edit_resend_latest][py:Conversation.edit_resend_latest] 复核目标，发现冲突时拒绝覆盖。撤回标记、新输入与模型检查点一起增量提交。编辑意图发布前保留旧历史，发布后[按原意图补齐][py:recover_if_needed]，只有原前缀和已写部分都匹配才能续写。读取也须先处理未完成的编辑，不能把部分写入当普通断尾修复。后续生成失败保留已提交的新输入。

持有租约时按改写标记决定完成或撤销记忆来源变更，无法判断时继续保护来源。见[中断与冲突回归][edit-test]。

## 管理数据迁移或目录更新中断后，哪些能重建

[会话设置][py:SessionMetadataStore]保存展示标题、归档与审批模式及版本。[修订记录][py:SessionRevisionStore]保存每个会话的修订号和删除标记。两者分别按会话 ID 读写。旧的 `metadata.json`、`session-revisions.json` 由[管理库][py:ManagementDatabase]在互斥保护下各自迁入同名加 `.sqlite3` 的数据库。原路径改存与该库配套的标记。使用旧文件迁移时保留 `.v1.bak`，切换完成后不会自动用它覆盖新数据。切换期间应停止旧版本的写入进程。

中断后只允许接续能核实来源的未完成发布。已发布的库与标记不符时停止使用，不能借旧副本恢复[自动审批][approval]。见[中断、并发和旧数据回归][management-tests]。跨设备导入另有[只读核对][migration]。

用于[导航][directory]的 `.navigation` 可以从日志与管理数据重建。正文已提交而[目录更新][py:SessionDirectory.committed]失败时，补核对应会话，不重放收件、审批或执行。读取失败或校准中断不能当作删除凭据。见[断尾、外部改写与发布失败回归][directory-tests]。

## 永久删除中断后还要删什么

[Bridge][deletion]用 `operation_id` 追踪原操作。清空归档覆盖完整归档范围，与前端加载了几页无关。[会话层][py:SessionDeletions.run]冻结目标，整批预留后复核创建身份、文件身份及归档筛选条件。忙碌或范围变化时不开始硬删。开始后可能部分成功，按原 ID 查询进度并续做，排除后来归档或同名重建的会话。旧客户端丢失全部响应且无操作 ID 时，可能无法唯一识别原批次。

[自动恢复][py:SessionDeletions.recover]核实正文是否已删，补做已删项的关联清理，未删项留待原请求重试。删除终止待处理的记忆来源，保留已形成的记忆。编辑对来源的撤回另有条件，见[记忆来源与撤回][memory-links]。语音挂断清理还须在删除保护内复核原会话确实为空，且不取消排队任务。见[部分删除后重试][py:TestDeleteSessionEndpoint.test_partly_deleted_batch_retries_exact_selection_after_second_unlink_fails]和[语音挂断回归][py:test_voice_hangup_checks_saved_dialog]。

历史验收与局限见 [193 会话持久化][history-193]、[195 启动与收件][history-195]。

[delivery]: ../../../frontend/src/stores/chatInputDelivery.ts
[py:verified_receipt]: ../../../agent_bridge/src/agent_bridge/session_requests/human.py
[ordinary-receipts]: ../../../agent_bridge/tests/test_ordinary_input_target.py
[semantics]: session-semantics.md
[py:SessionRequestService.lookup_target_input]: ../../../agent_bridge/src/agent_bridge/session_requests/service.py
[py:SessionRequestStore.input_creation]: ../../../agent/src/agent/session_requests/store.py
[routes]: ../../../agent_bridge/src/agent_bridge/protocols/ag_ui/routes.py
[py:SessionRequestService.receive_human]: ../../../agent_bridge/src/agent_bridge/session_requests/service.py
[py:confirmed_input_event]: ../../../agent/src/agent/sessions/input_receipts.py
[py:JsonlSessionStore.confirm_journal_version]: ../../../agent/src/agent/sessions/store.py
[py:test_recover_original_receipt_without_replaying_failed_execution]: ../../../agent_bridge/tests/test_human_input.py
[py:test_targeted_input_can_claim_preload_after_index_contention]: ../../../agent_bridge/tests/test_startup_input_contention.py
[py:test_conditional_first_input_and_replay]: ../../../agent_bridge/tests/test_startup_input_target.py
[ordinary-test]: ../../../frontend/src/stores/conversation.acceptance.test.ts
[startup-test]: ../../../frontend/src/stores/startupText.test.ts
[py:SessionManager.mutation]: ../../../agent/src/agent/sessions/manager.py
[writer]: ../../../agent/src/agent/sessions/mutations.py
[py:SessionManager.append_received_input]: ../../../agent/src/agent/sessions/manager.py
[py:test_first_http_input_after_a_torn_write_recovers_and_completes]: ../../../agent_bridge/tests/test_human_input.py
[py:test_new_torn_tail_cannot_hide_an_earlier_unrecovered_gap]: ../../../agent/tests/test_session_rollout.py
[mixed-history]: ../../../agent/tests/test_session_write_compatibility.py
[local-edits]: ../../../agent/tests/test_rollout_changes.py
[py:test_read_v1_then_append_a_v3_segment_over_the_verified_parent]: ../../../agent/tests/test_session_rollout_v2.py
[py:committed_context_events]: ../../../agent/src/agent/sessions/context_publication.py
[publication-tests]: ../../../agent/tests/test_context_publication.py
[py:is_expanded_delivery]: ../../../agent/src/agent/sessions/delivery_expansion.py
[expansion-tests]: ../../../agent/tests/test_delivery_expansion.py
[py:Conversation.edit_resend_latest]: ../../../agent/src/agent/conversation.py
[py:recover_if_needed]: ../../../agent/src/agent/sessions/edit_journal.py
[edit-test]: ../../../agent/tests/test_session_edit_publication.py
[deletion]: ../../../agent_bridge/src/agent_bridge/session_deletion.py
[py:SessionMetadataStore]: ../../../agent/src/agent/sessions/metadata.py
[py:SessionRevisionStore]: ../../../agent/src/agent/sessions/changes.py
[py:ManagementDatabase]: ../../../agent/src/agent/sessions/management/database.py
[py:SessionDirectory.committed]: ../../../agent/src/agent/sessions/navigation/service.py
[directory]: history-access.md
[directory-tests]: ../../../agent/tests/test_219_directory_recovery.py
[approval]: tools-approvals.md
[management-tests]: ../../../agent/tests/test_219_management.py
[migration]: migration.md
[py:SessionDeletions.run]: ../../../agent/src/agent/sessions/deletion.py
[py:SessionDeletions.recover]: ../../../agent/src/agent/sessions/deletion.py
[py:TestDeleteSessionEndpoint.test_partly_deleted_batch_retries_exact_selection_after_second_unlink_fails]: ../../../agent_bridge/tests/test_meta_channel_routes.py
[py:test_voice_hangup_checks_saved_dialog]: ../../../agent_bridge/tests/test_meta_channel_routes.py
[history-193]: ../../requirements/193-unified-session-persistence-and-lifecycle/progress.md
[history-195]: ../../requirements/195-data-access-and-runtime-performance/progress.md
[memory-links]: memory.md
[lifecycle]: execution-lifecycle.md
[notice]: notifications.md
