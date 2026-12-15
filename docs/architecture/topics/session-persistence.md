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

超时或 503 既可能发生在写入前，也可能发生在日志追加后。保留原会话、消息 ID 和请求内容，按桌面的 [submitWithReceipt][transport] 核对。**先确认是提交报错，还是查询回执报错。下表的 404 只指后者。** 收件只证明这条输入已保存。[执行归属与采纳][semantics]另有依据。

| 发送路径 | 响应丢失后如何核对 | 核对返回 404 时 |
| --- | --- | --- |
| 普通 `POST /ag-ui/input` | `GET /v1/sessions/{session_id}/inputs/{message_id}` 按原 ID 查询 | 可补交原请求。此路径没有启动目标的创建身份校验 |
| 启动时向已有会话 `POST /ag-ui/input/targeted` | 用原请求 `POST /ag-ui/input/targeted/receipt`，核对原 `createdAt` 和请求指纹 | 已核实原会话且查无收件，才可补交原请求 |
| 启动时明确新建会话 | 同一核对接口，服务端按原请求查创建记录 | 查无收件也保留未确认，不能据此再建会话 |

启动核对接口通过 [SessionRequestService.lookup_target_input][py:SessionRequestService.lookup_target_input] 查证收件，不提交输入。若原消息正在提交，[路由][routes]会限时等待。目标或指纹冲突返回 409，停止补交。核对仍不可用时保持未确认，不换消息 ID、不降级到普通接口。

新建请求已有匹配的[创建记录][py:SessionRequestStore.input_creation]，却查不到对应会话时，服务端无法区分创建中断和事后删除。此时返回 `503 input_unconfirmed`，客户端保留未确认状态，不自动补建。

Bridge 的 [SessionRequestService.receive_human][py:SessionRequestService.receive_human] 先查原消息，包括已失活的记录。重复提交匹配时返回原回执及其 `ownerRunId`，避免重复执行。[查到收件记录][py:confirmed_input_event]还须[确认对应日志版本已同步][py:JsonlSessionStore.confirm_journal_version]。遇到索引短锁，只对纯读做有限重试。持续争用或同步无法确认时可返回 503。即使执行绑定失败后找回回执，也不能据此补写采纳或重跑。

回归覆盖[丢回执与同步失败][py:test_recover_original_receipt_without_replaying_failed_execution]、[收件前后索引争用][py:test_targeted_input_can_claim_preload_after_index_contention]、[原目标被重建][py:test_conditional_first_input_and_replay]及桌面的[普通请求补交][ordinary-test]与[已有启动目标原样补交、新建禁止重复创建][startup-test]。

## 谁能继续写历史

会话正文以已提交的 JSONL 日志为准。[会话变更][py:SessionManager.mutation]按会话串行，核实版本与请求指定的创建身份，复用驻留或预热交接的写入租约，必要时临时取得租约。[执行者][writer]只能用自己的租约，旧对象不能接着写同 ID 的新会话。先写日志，再推进驻留视图。短期变更锁不跨模型调用或外部投递。

[收件写入][py:SessionManager.append_received_input]遇到未恢复的断尾时，冷会话在同一租约内校验已有提交、建立恢复段，再协调遗留工具事务、刷新读取快照并追加。普通写入不能跳过断尾。中段损坏、已提交历史无法校验或版本不兼容时保留现场，拒绝继续写入。见[断尾后的首次收件][py:test_first_http_input_after_a_torn_write_recovers_and_completes]和[中段损坏反例][py:test_new_torn_tail_cannot_hide_an_earlier_unrecovered_gap]。

## 编辑重发中断后看哪段历史

[确定编辑目标][semantics]后，[Conversation.edit_resend_latest][py:Conversation.edit_resend_latest] 复核目标，发现冲突时拒绝覆盖。撤回标记、新输入与模型检查点一起增量提交。编辑意图发布前保留旧历史，发布后[按原意图补齐][py:recover_if_needed]，只有原前缀和已写部分都匹配才能续写。读取也须先处理未完成的编辑，不能把部分写入当普通断尾修复。后续生成失败保留已提交的新输入。

持有租约时按改写标记决定完成或撤销记忆来源变更，无法判断时继续保护来源。见[中断与冲突回归][edit-test]。

## 永久删除中断后还要删什么

[Bridge][deletion]用 `operation_id` 追踪原操作。[会话层][py:SessionDeletions.run]冻结目标，整批预留后复核创建身份、文件身份及归档筛选条件。忙碌或范围变化时不开始硬删。开始后可能部分成功，按原 ID 查询进度并续做，排除后来归档或同名重建的会话。旧客户端丢失全部响应且无操作 ID 时，可能无法唯一识别原批次。

[自动恢复][py:SessionDeletions.recover]核实正文是否已删，补做已删项的关联清理，未删项留待原请求重试。删除终止待处理的记忆来源，保留已形成的记忆。编辑对来源的撤回另有条件，见[记忆来源与撤回][memory-links]。语音挂断清理还须在删除保护内复核原会话确实为空，且不取消排队任务。见[部分删除后重试][py:TestDeleteSessionEndpoint.test_partly_deleted_batch_retries_exact_selection_after_second_unlink_fails]和[语音挂断回归][py:test_voice_hangup_checks_saved_dialog]。

历史验收与局限见 [193 会话持久化][history-193]、[195 启动与收件][history-195]。

[transport]: ../../../frontend/src/stores/chatInputTransport.ts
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
[py:Conversation.edit_resend_latest]: ../../../agent/src/agent/conversation.py
[py:recover_if_needed]: ../../../agent/src/agent/sessions/edit_journal.py
[edit-test]: ../../../agent/tests/test_session_edit_publication.py
[deletion]: ../../../agent_bridge/src/agent_bridge/session_deletion.py
[py:SessionDeletions.run]: ../../../agent/src/agent/sessions/deletion.py
[py:SessionDeletions.recover]: ../../../agent/src/agent/sessions/deletion.py
[py:TestDeleteSessionEndpoint.test_partly_deleted_batch_retries_exact_selection_after_second_unlink_fails]: ../../../agent_bridge/tests/test_meta_channel_routes.py
[py:test_voice_hangup_checks_saved_dialog]: ../../../agent_bridge/tests/test_meta_channel_routes.py
[history-193]: ../../requirements/193-unified-session-persistence-and-lifecycle/progress.md
[history-195]: ../../requirements/195-data-access-and-runtime-performance/progress.md
[memory-links]: memory.md
[lifecycle]: execution-lifecycle.md
[notice]: notifications.md
