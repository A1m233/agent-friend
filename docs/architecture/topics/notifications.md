# 桌面通知、气泡回执与提示音

桌宠已有四条气泡时，第五条通知可能先响，等一条关闭后才显示。**到达、实际呈现、关闭和写入记忆各有自己的证据。** 判断用户端发生了什么，先核对业务记录，再按通知 ID 查文案、渠道和回执。声音不能证明气泡出现，呈现回执也不能证明用户读过。

## 一条消息涉及哪些记录？

[Bridge 装配][assembly]把执行终态、恢复和审批事件接到通知服务。[通知事实][py:NotificationFact]以用户和事件键确定通知 ID。[账本受理][py:NotificationStore.accept]在同一事务保存事实与桌宠渠道记录，重复受理沿用原记录。通知管理器只负责桌面提示，不会为此重新发起业务执行。

| 触发来源 | 通知如何识别 | 业务结果在哪里查 |
| --- | --- | --- |
| [对话终态][py:NotificationService.on_terminal]和[中断恢复][py:NotificationService.on_recovered] | 同一会话和执行共用一个事件键。成功时需按[通知取文规则][reply-display]取得完整答复。执行失败提示失败。因断连、消费方离开或宿主丢失而取消时提示中断。主动停止不产生普通中断通知。 | 查[任务归属和实际采纳][meaning]。仅写记忆、无呈现及待办提醒的执行不产生普通结果提示。[主动气泡][py:ListenerRegistry.manage_ambient_notifications]（`ambient`）复用已有正文。 |
| [审批][py:NotificationService.on_approval] | 每个审批请求独立。处理后复核尚未呈现的通知。 | 查审批请求当前状态。关闭气泡不会作出审批决定。 |
| [旧工作区计量提醒][py:NotificationService._retire_workspace_notices] | 不再生成计量恢复提示。旧账本中已展示的提示关闭，尚未投递的提示取消。 | 根据原通知类型、事件键和归属识别，保留普通审批和结果通知。历史提醒不触发命令重放。 |
| [待办到期][py:NotificationService.on_todo] | 按单次提醒 ID 受理，用待办标题和说明。 | [提醒编排][scheduling]负责会话卡片、固定 IM 提醒及后续 Agent 回复。定时任务的 IM 结果也由任务侧单独投递。 |
| [跨会话主动分享][py:NotificationService.on_prepared_message] | 按[跨会话投递][py:SessionDeliveryService.submit]的 ID 复用已写入的正文，沿用新回复显示策略。 | `session_delivery` 负责[目标会话写入][py:SessionManager.append_delivered_message]和[可选 IM、失败反馈][im]。桌宠气泡被抑制不撤销目标消息，IM 回执也不代替桌面呈现。自主发起条件见[陪伴流程][companionship]。 |

## 为什么有执行结果，却没看到气泡？

1. **核对是否允许显示。** [服务][py:NotificationService.accept]在受理、生成和呈现过程复核有效性。新回复默认仅在没有查看该会话时提示。最近 15 秒内的桌面信号指向同一会话，且系统活跃、窗口可见、聚焦且未最小化时，视为正在查看。也可以设置为始终或从不提醒。需要处理的事项与执行失败或中断分别受独立开关控制。
2. **核对是否仍然有效。** 默认有效期为创建后 24 小时。到期、会话不存在、审批已处理或提醒记录已失效时，尚未呈现的项可以变为 `invalidated`。恢复焦点或改回设置不会重新激活已失效项。普通有效性复核保留已呈现的回执。锁屏或睡眠时暂缓领取生成任务及展示确认。
3. **核对文案。** 已有正文可直接就绪，执行失败用[本地文案][py:fallback_text]。其余待生成项由[后台处理][py:NotificationService.run_once]领取。[生成器][py:NotificationGenerator.generate]使用[本次生成时读取的默认对话模型][configuration]、正式人格及本次事实，不开放工具。召回失败可以继续，注入前[过滤既往通知记忆][py:memory_block]。生成有时限，模型请求不自动重试。异常、空结果、输出不完整或超过文案长度上限时，对仍有效的通知使用本地文案。[重启恢复][py:NotificationStore.recover_generation]将遗留的 `generating` 转为本地文案，避免重复调用。
4. **核对是否轮到这一条。** [桌面队列][desktop-store]只为文案就绪的通知分配位置。需要处理的事项优先，其次是失败或意外中断、待办到期、新回复、主动气泡，同级按创建时间和 ID 排列。[气泡窗口][bubble]最多同时显示[四条][stack-size]，旧式气泡只能使用余下位置。

## 推送遗漏或多个窗口先后接管怎么办？

Bridge [发布通知变化][py:ListenerRegistry.publish_notification_change]后，[原生订阅][push]按[主管确认的就绪实例][runtime]核对连接和事件来源，再处理提示音和分发推送。重连只触发核对，不能指定由哪个实例接管。[气泡窗口的订阅者][desktop-store]先取得快照，再领取和确认。失去就绪或同步失败时暂缓确认。

**服务换代和账本更换分开处理。** 服务离开就绪状态或实例变化时，窗口撤销旧展示尝试，忽略迟到的快照、可见性回调和关闭结果。已有游标仍可用于[增量同步][py:NotificationService.snapshot_since]。重连、设置变化和定时复查也会触发同步，旧服务不提供游标时使用完整快照。

| 身份 | 用途 | 遇到乱序或失败 |
| --- | --- | --- |
| Bridge 实例 | 窗口[读取、领取、确认和关闭][delivery-api]均携带 `expectedRuntimeInstanceId`。 | [通知接口][routes]发现实例不符时返回 409，不操作新实例。旧调用可省略此字段，缺少这层保护。 |
| [账本游标][py:NotificationStore.snapshot_since] `cursor` | 由账本身份和最新变更序号组成，和返回记录来自同一读快照。只有成功拉取才推进，推送遗漏的关闭或失效仍能补回。 | 跨账本、格式无效或超前的游标触发完整快照。账本更换或序号回退时，窗口清除旧记录，合并快照和读取期间收到的当前实例推送。 |
| 单条通知 `version` | 推送、快照和请求响应都按同一通知 ID 合并。 | 客户端只接受更高版本，保留关闭和失效版本，避免旧消息重新打开气泡。 |
| [展示尝试][py:NotificationStore.prepare] `attempt` | 气泡窗口为进入可见队列的通知按最新版本和 `windowId` 领取。相同窗口重复领取沿用本次尝试。 | 新窗口可按最新版本重新领取未确认项，旧尝试随即失效。准备或回执请求失败时先同步，再核实本窗口是否持有尝试。 |

[实际可见性检查][visibility]要求[桌宠和气泡窗口][pet]完成布局交接。原生窗口须可见，已应用布局的测量版本仍有效，动画已稳定。正文必须落在窗口与滚动视口内，带来源标题时标题也须可见。窗口把实际显示的正文和截断标记随本次尝试提交。[呈现回执][py:NotificationStore.presented]核对原文或截断前缀，首次确认后内容固定，重复相同回执幂等。展开不能改写首次呈现。

[关闭][py:NotificationStore.dismiss]按版本提交。关闭时若另一个请求已推进版本，前端同步后可针对仍活跃的新版本有限重试。关闭先落盘时，同一次尝试的迟到回执可以补记呈现事实，仍保持关闭。只关闭、未收到展示确认时，没有可写入记忆的呈现事实。

## 为什么会先响后显示，记忆里又会留下什么？

**提示音跟随实时到达。** Bridge 在发布就绪通知时[领取一次声音信号][py:NotificationStore.consume_sound]，不推进公开版本。静音、锁屏或休眠时也消耗该机会。[原生播放器入口][sound]在分发给窗口前处理实时信号，按通知 ID 去重并核对当前声音设置。关闭或失效推送先到时可拦住迟来的声音。丢失的实时信号不会在重连、进入可见队列或确认呈现时补播。音频失败独立于视觉投递。

**记忆取自首次呈现。** [展示确认服务][py:NotificationService.presented]保存呈现事实，调试与工作区维护通知不进入记忆。后台将首次呈现时间和根据所见文字、截断情况得到的摘要交给 [Memory.record_host_episode][py:Memory.record_host_episode]。记忆未启用时保留待处理项。暂时失败单独退避重试，不阻塞其他回执，也不会重新生成、播放或展示。按通知 ID 核对[情节记忆的幂等、冲突与删除][memory]。常规同步和后台成本见[读取成本边界][cost]。

**导入替换数据时有例外。** [迁移][migration]保留本机通知账本。提交替换时，[旧通知处理][py:_retire_notifications]让待展示或已领取但未确认的气泡失效。已呈现的回执保留，尚未写入的摘要不再补到新记忆库。

## 改动后怎样验证？

- 从[事实、策略与生成回归][service-tests]选取正在查看、锁屏、审批失效、生成中断和待办委托场景。[历史并发变化][history-tests]只能重试读取，不能重复发布。
- 对照[漏推、失效和换账本][py:test_incremental_snapshot_preserves_missed_changes_tombstones_and_expiry]、[窗口接管与并发确认][py:test_presentation_claim_reload_and_receipt_race]及[先关闭后确认][py:test_dismiss_before_receipt_preserves_closed_state_but_records_fact]。
- 用[跨实例请求][py:test_notification_requests_cannot_cross_bridge_instances]和[桌面订阅回归][desktop-tests]分别核对旧实例请求被拒、换代后复用游标、账本回退时保留并发推送。另查[导入后旧通知失效][py:test_local_schedule_and_unselected_delivery_cannot_follow_import]。
- [可见性测试][visibility-tests]核对何时可提交回执。[超出队列仍可响铃][py:test_arrivals_outside_four_row_stack_sound_without_presentation]与[原生声音测试][sound]核对声音独立性。[重开后补写记忆][py:test_projection_batch_failure_yields_to_other_receipts_and_reopens]核对已写入记忆但通知账本尚未确认的情况。

[assembly]: ../../../agent_bridge/src/agent_bridge/assembly.py
[py:ListenerRegistry.manage_ambient_notifications]: ../../../agent/src/agent/runtime/listeners.py
[py:ListenerRegistry.publish_notification_change]: ../../../agent/src/agent/runtime/listeners.py
[py:SessionDeliveryService.submit]: ../../../agent_bridge/src/agent_bridge/session_delivery/service.py
[py:NotificationFact]: ../../../agent/src/agent/notifications/models.py
[py:NotificationStore.accept]: ../../../agent/src/agent/notifications/store.py
[py:NotificationService.on_terminal]: ../../../agent_bridge/src/agent_bridge/notifications/service.py
[py:NotificationService.on_recovered]: ../../../agent_bridge/src/agent_bridge/notifications/service.py
[meaning]: session-semantics.md
[py:NotificationService.on_approval]: ../../../agent_bridge/src/agent_bridge/notifications/service.py
[py:NotificationService._retire_workspace_notices]: ../../../agent_bridge/src/agent_bridge/notifications/service.py
[py:NotificationService.on_todo]: ../../../agent_bridge/src/agent_bridge/notifications/service.py
[scheduling]: scheduling.md
[py:NotificationService.on_prepared_message]: ../../../agent_bridge/src/agent_bridge/notifications/service.py
[py:SessionManager.append_delivered_message]: ../../../agent/src/agent/sessions/manager.py
[im]: im.md
[companionship]: companionship.md
[py:NotificationService.accept]: ../../../agent_bridge/src/agent_bridge/notifications/service.py
[py:fallback_text]: ../../../agent/src/agent/notifications/models.py
[py:NotificationService.run_once]: ../../../agent_bridge/src/agent_bridge/notifications/service.py
[py:NotificationGenerator.generate]: ../../../agent_bridge/src/agent_bridge/notifications/generation.py
[py:memory_block]: ../../../agent_bridge/src/agent_bridge/notifications/generation.py
[py:NotificationStore.recover_generation]: ../../../agent/src/agent/notifications/store.py
[desktop-store]: ../../../frontend/src/stores/notifications.ts
[bubble]: ../../../frontend/src/components/pet/PetBubble.tsx
[stack-size]: ../../../frontend/src/components/pet/bubbleWindowSize.ts
[push]: ../../../frontend/src-tauri/src/push_subscriber.rs
[runtime]: desktop-runtime.md
[delivery-api]: ../../../frontend/src/services/api/notifications.ts
[routes]: ../../../agent_bridge/src/agent_bridge/routes/notifications.py
[py:NotificationStore.snapshot_since]: ../../../agent/src/agent/notifications/store.py
[py:NotificationService.snapshot_since]: ../../../agent_bridge/src/agent_bridge/notifications/service.py
[py:NotificationStore.prepare]: ../../../agent/src/agent/notifications/store.py
[visibility]: ../../../frontend/src/components/pet/useBubblePresentation.ts
[py:NotificationStore.presented]: ../../../agent/src/agent/notifications/store.py
[py:NotificationStore.dismiss]: ../../../agent/src/agent/notifications/store.py
[py:NotificationStore.consume_sound]: ../../../agent/src/agent/notifications/store.py
[sound]: ../../../frontend/src-tauri/src/notification_sound/mod.rs
[py:NotificationService.presented]: ../../../agent_bridge/src/agent_bridge/notifications/service.py
[py:Memory.record_host_episode]: ../../../memory/src/memory/facade.py
[cost]: data-access-performance.md
[migration]: migration.md
[py:_retire_notifications]: ../../../agent_bridge/src/agent_bridge/migration_local/ledgers.py
[py:test_local_schedule_and_unselected_delivery_cannot_follow_import]: ../../../agent_bridge/tests/test_migration_local_work.py
[service-tests]: ../../../agent_bridge/tests/test_notifications.py
[history-tests]: ../../../agent_bridge/tests/test_notification_history_contention.py
[py:test_incremental_snapshot_preserves_missed_changes_tombstones_and_expiry]: ../../../agent_bridge/tests/test_notifications.py
[py:test_presentation_claim_reload_and_receipt_race]: ../../../agent/tests/test_notifications.py
[py:test_dismiss_before_receipt_preserves_closed_state_but_records_fact]: ../../../agent/tests/test_notifications.py
[desktop-tests]: ../../../frontend/src/stores/notifications.test.ts
[py:test_notification_requests_cannot_cross_bridge_instances]: ../../../agent_bridge/tests/test_notifications.py
[visibility-tests]: ../../../frontend/src/components/pet/useBubblePresentation.test.ts
[py:test_arrivals_outside_four_row_stack_sound_without_presentation]: ../../../agent_bridge/tests/test_notifications.py
[py:test_projection_batch_failure_yields_to_other_receipts_and_reopens]: ../../../agent_bridge/tests/test_notifications.py
[reply-display]: reply-display.md
[configuration]: configuration.md
[pet]: pet.md
[memory]: memory.md
