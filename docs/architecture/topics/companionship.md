# 人格、内心活动与主动分享

用户问“你上次说准备了一张画，发到哪儿了”，先从内心活动找到那次执行，再按投递 ID 核对目标会话和 QQ。**完成探索、把消息写入会话、向平台发送、在桌面展示**各有自己的记录。只在活动里提到“准备好了”，还不能断言用户收到过。

## 改了人格，哪些会话会跟着变？

| 操作 | 谁决定生效 | 影响范围 |
| --- | --- | --- |
| 新建或重开会话 | [Bridge 创建入口][sessions]按指定名称或 `default` 查[人格目录][py:PersonaCatalog.find_by_name]，同名时用户条目优先。会话记下初始名称和 ID | 重开取[最后一次有效切换的 ID][py:Session.current_persona_id]，没有切换才取初始 ID。旧记录只有名称时，[启动对话][py:SessionManager.start_conversation]按该名称查找，查不到才回退到内置默认 ID |
| 调整默认人格正文 | [Bridge 装配][assembly]将内置默认 ID 的[正文读取][py:EffectivePersonaCatalog.read_content]交给正式人格存储，由它读取 `personas/default/persona.md`，其余 ID 仍走目录 | 使用该 ID 的新旧会话在[下一次回合快照][py:MarkdownPromptBuilder.snapshot]读到新正文。同一回合内多次模型调用沿用已冻结的人格，历史发言保持原样 |
| 切换单个会话的人格 | [会话路由][sessions]先取得运行时和回合变更权。[切换入口][py:Conversation.switch_persona]先验证提示词能否构建，再用 `persona_change` 记录切换前后的 ID 和名称，写入成功后替换构建器 | 只影响该会话。相同 ID 直接返回，忙碌或预检失败时不切换。此操作不改默认正文 |

[人格设置页][persona-ui]按当前展示的正式稿或候选稿[提取名称][py:extract_persona_display_name]，取代码块外首个有效一级标题，缺省为“你的朋友”。预览候选名不改变会话人格。文件缺失时，[正式人格存储][py:EffectivePersonaStore.load]尝试用内置正文创建，创建失败时带诊断使用内置正文。文件存在但不可读或内容非法时保留原文件，依次尝试最近有效副本和内置正文。排查外部编辑要同时看实际来源、文件状态和版本。

引导编辑使用[独立持久会话][py:make_persona_editor_session_manager]，只提供生成候选的工具，不接共享记忆。候选携带编辑开始时的版本。[应用][py:EffectivePersonaStore.apply]复核当前版本，冲突由[人格接口][persona-routes]返回 409。成功后保留一次撤销机会，恢复默认会写回内置正文并清除撤销点。

换了人格仍能提起用户住处时，先区分用户字段与关系字段，再核对本次请求的召回材料，见[记忆的共享范围][memory-scope]。

## 自主陪伴什么时候运行，什么时候停？

[自主陪伴设置][settings]将唤醒间隔写入桌面设置。开关、暂停期限、下次机会、当前运行及变化基线归 [CompanionshipStore][py:CompanionshipStore] 持久化。活动正文由会话日志保存。[取得内心会话][py:CompanionshipService.ensure_inner]优先沿用已登记会话，创建后登记中断时复用已有的 `inner_world`。首次创建使用默认人格，每次唤醒按当前聊天模型设置准备执行。

1. **等待机会。** 新状态默认开启，[唤醒配置][py:CompanionshipConfig.from_settings]从桌面设置解析间隔上下界，缺失或无效的值回退到默认值。[服务启动][py:CompanionshipService.start]为全新状态安排随机首次机会。若上次仍有活动运行，标为中断，沿用尚未过期的安排或另取间隔。服务停机期间无法唤醒，恢复时只处理当前到期的机会。
2. **决定是否执行。** [到期检查][py:CompanionshipService.tick]和[事务内登记][py:CompanionshipStore.begin]共同防止重复运行。关闭、活动暂停、已有运行或时间未到均跳过。活动作为 `companionship` 系统触发交给[运行时][py:AgentRuntime.submit]，调度优先级低于真人交互。桌面最近操作时间和其他会话忙碌状态供判断是否打扰，唤醒无需等待全部聊天空闲。
3. **探索或休息。** 工作在内心会话里完成。AF 可按[自主活动说明][activity]探索或创作，也可以只留下想法。工具和技能沿用运行时的执行边界。[审批模式][py:ApprovalBroker.mode_state]取自主活动的全局策略。执行受阻时按[自主陪伴审批边界][approvals]核对，不等待普通会话的人工操作。历史预览和用户以往的兴趣不能授予新的操作权限。
4. **安排下一次。** 只有当前内心执行能[指定带时区的唤醒时间][py:CompanionshipStore.schedule]，宿主将其限制在配置的上下界内。[运行结束][py:CompanionshipStore.finish]时如无有效安排，在间隔内重新随机取值。唤醒频率不决定发消息的频率。

[控制入口][py:CompanionshipService.control]接受设置操作。通过对话暂停或恢复时，宿主须确认本次运行最新采纳的输入是[本人请求][approvals]。内心活动即使拥有完全访问权限也不能自行解除暂停。

暂停联系允许继续探索，但会取消来自内心会话的待投递内容，阻止新分享。暂停活动或关闭还会请求取消当前运行和审批。已写入的消息保留，在途外发仍须核对回执。两类暂停可单独恢复或到期，恢复活动会把下次机会设为当前时间。删除内心会话后，[关联清理][py:CompanionshipStore.forget_session]清空活动状态并关闭自主陪伴。

## 如何判断相邻唤醒的前缀是否连续？

只有内心会话中的陪伴触发才进入[跨唤醒比较][py:PromptCacheTraceTracker.comparison_for]。首请求与同一会话上次唤醒最后有效的主请求比较，工具续轮优先比较本次运行内的请求。重启后复用通过完整性校验的请求指纹。缺少可信来源或指纹时报告无法比较，不借用普通用户轮、摘要或记忆抽取的请求。

查看 `cross_companionship_wake` 下的前缀关系和首个差异，再看[传输与缓存读数][providers]。重试的上一尝试留在 `raw_final_wire_relation`。完整重发仍可能是严格追加，连续两次缓存读取为零也可以核对前缀。比较结果只用于诊断。见[跨唤醒与重启回归][wake-cache-tests]。

## 内心活动能看到什么，哪些内容会被记住？

- **最近变化。** [会话变化快照][py:capture_changes]以已确认的上次概览为界，排除内心和定时任务会话。首次概览可展示旧消息预览，新增计数从零开始。索引重建后尽量按原消息定位，历史改写或边界无法核实时标记 `history_changed`，新增数量未知。[唤醒概览][py:prepare_wake_overview]只从有新增业务对话的预览提取召回线索，排除 AF 自己主动发出的预览。
- **看过概览与读过原文。** [模型流][py:GovernedModel.stream]在主对话首次返回文本、工具调用增量或结束事件时[确认概览][py:CompanionshipStore.acknowledge]，推进会话基线和展示记录游标。仅登记唤醒或计入调用量不会推进。关联分享来源还要核对[原消息读取记录][py:ConversationAccessService.has_read_message]中的调用方、会话、消息及内容版本。
- **用户回看。** 内心活动从普通会话列表隐藏。用户可从“查看活动”打开[只读历史][activity-ui]，无法在这里发消息或继续执行。模型可通过[内心活动读取工具][py:ReadInnerActivityTool.invoke]按原始引用或游标分页读取一轮的助手发言及投递记录。读取时排除未完成片段，引用失效时返回错误。
- **记忆。** 开启记忆时，[回合投影][py:project_turn]将完整的内心发言标作 AF 自己的观察，保留来源。它可以进入共享记忆，不必等用户再发言。读取工具带回的历史正文不会再次作为本轮原话提交。主动分享不提供真人授权，[Core 行动依据][semantics]仍独立核对已采纳的输入。

## 分享如何进入普通会话和 QQ？

[发送工具][py:SendConversationMessageTool.invoke]接收已准备好的正文。[投递服务][py:SessionDeliveryService.submit]核对来源运行、工具调用、目标及可选引用。[投递账本][py:SessionDeliveryStore.submit]按操作身份或请求指纹去重，同一操作改动正文会报冲突。收到 `queued` 后，用[回执接口][routes] `GET /v1/session-deliveries/{delivery_id}` 查两项状态。

| 核对项 | 成立条件与失败处理 |
| --- | --- |
| `conversation_state` | [目标会话写入方][py:SessionManager.append_delivered_message]核对同一投递 ID 的来源标记和助手消息。已有完整记录则复用，只有标记时补齐正文。内容或来源冲突时停止。目标归档或消失时停止，写入竞争时等待或交给在执行的写入方。确认落盘后记 `committed`，无需调用目标模型 |
| `im_state` | 新外发须先确认目标会话有效历史中的成对记录，再复核已选绑定。离线可在有效期内等待，绑定失效不改投。未请求记 `not_requested`，平台确认发送记 `delivered`。发送中断且结果不明时记 `unknown`，不自动重发 |

**首次招呼有专门的目标选择。** 首次概览且联系开放时，可以省略目标。投递时优先复用最近的未归档普通会话，仅有归档会话则跳过，完全没有普通会话才以投递 ID 创建含招呼的新会话。创建后中断可按原 ID 找回。首次概览在暂停联系期间已确认，恢复联系后不补发介绍。

**普通会话正忙时，显示和模型采纳可以分开。** 分享保留 `agent_initiated` 来源，桌面[单独标出主动发言][share-ui]。执行中或上次执行未正常结束时，写入方标记 `deferred_delivery`。模型历史按[采纳记录][py:iter_application_events]中的 `delivery_event_ids` 恢复顺序。内心活动自身不发普通完成通知。[目标会话的分享通知][py:NotificationService.on_prepared_message]按投递 ID 使用已有正文。

**QQ 去向。** 省略 `notify_im` 时，内心分享优先选择目标会话已绑定的一个本人 QQ，普通会话发起的跨会话投递默认只写会话。明确填 `false` 只写会话，填 `true` 须指定属于该会话的本人绑定。

**到期与恢复。** [提交投递时][py:SessionDeliveryStore.submit]将截止时间写入 `expires_at`。过期后停止新发送，可能已外发的旧记录仍可补齐会话副本。重启时遗留的 `sending` 记为 `unknown`。普通来源可收到失败反馈，内心会话从后续概览查结果。[桌面展示证据][py:MessageExposureService.evidence]绑定消息内容版本，无法据此判断本人已读，QQ 已读状态仍未知。

## 同一个版本会提醒几次？

[桌面宿主][packaging]通过 [Bridge][bridge] 同步仍有效的新版、已升级和需要用户处理的失败事件。[更新快照][py:SessionDeliveryService.sync_update_events]只刷新事实，不单独唤醒模型。正常唤醒时，更新告知和主动联系都开放才会带上[待分享事件][py:SessionDeliveryService.pending_update_events]。AF 自行选择时机、会话和措辞。暂停后恢复只考虑当前仍有效的事件。内心活动不能发起安装或改变更新偏好。

本机按事件类型与目标版本去重。例如同一版本可以提醒一次“有新版”，升级后再告知一次结果。分享时须指定目标会话，并用 `update_event_id` 关联[本次唤醒收到的事件][py:CompanionshipService.may_share_update]。[投递账本][py:SessionDeliveryStore.submit]在提交消息的同一事务内为事件登记唯一投递，排队期间不再分配给后续唤醒。[目标会话写入确认][py:SessionDeliveryStore.update]后才算已告知，删除会话也不会重发。同步到本人 QQ 属于同一次分享。用户主动查询和模型看到事件都不消耗提醒机会。

会话写入和 QQ 外发前再次核对联系偏好和事件有效性。关闭告知、已升级或候选被取代时撤销失效的待发消息。重启后先等宿主同步当前快照。若写入会话后中断，先按原投递核对日志，保留已写入的回执。

## 从哪些回归核对？

- 人格变化看[外部编辑、回退与撤销][persona-tests]、[候选版本冲突][py:test_editor_candidate_keeps_session_base_revision_after_external_edit]和[切换后下一轮提示词][py:test_strategy_segment_persists_after_persona_switch]。
- 唤醒看[暂停、重建与增量边界][wake-tests]、[首轮招呼和跨重启复用][runtime-tests]、[活动原文与引用][read-tests]及[未分享观察进入共享记忆][py:test_completed_inner_observation_enters_shared_memory_without_another_user_turn]。
- 投递看[离线、过期、重启与绑定失效][delivery-tests]、[QQ 立即回复时的原消息顺序][py:test_immediate_qq_reply_sees_persisted_share]和[桌面消息来源][ui-tests]。
- 更新告知看[正常唤醒与联系偏好][py:test_update_is_available_only_to_an_authorized_normal_wake]、[跨重启去重][py:test_update_notice_requires_current_wake_and_one_receipt_across_restarts]和[外发前撤销][py:test_update_notice_revoked_after_send_claim_blocks_qq_without_losing_receipt]。

[sessions]: ../../../agent_bridge/src/agent_bridge/routes/meta.py
[py:PersonaCatalog.find_by_name]: ../../../agent/src/agent/personas/catalog.py
[py:Session.current_persona_id]: ../../../agent/src/agent/sessions/session.py
[py:SessionManager.start_conversation]: ../../../agent/src/agent/sessions/manager.py
[assembly]: ../../../agent_bridge/src/agent_bridge/assembly.py
[py:EffectivePersonaCatalog.read_content]: ../../../agent/src/agent/personas/effective.py
[py:MarkdownPromptBuilder.snapshot]: ../../../agent/src/agent/prompts.py
[py:Conversation.switch_persona]: ../../../agent/src/agent/conversation.py
[persona-ui]: ../../../frontend/src/pages/settings/components/PersonaPanel.tsx
[py:extract_persona_display_name]: ../../../agent/src/agent/personas/effective.py
[py:EffectivePersonaStore.load]: ../../../agent/src/agent/personas/effective.py
[py:make_persona_editor_session_manager]: ../../../agent_bridge/src/agent_bridge/assembly.py
[py:EffectivePersonaStore.apply]: ../../../agent/src/agent/personas/effective.py
[persona-routes]: ../../../agent_bridge/src/agent_bridge/routes/persona.py
[settings]: ../../../frontend/src/pages/settings/components/CompanionshipSetting.tsx
[py:CompanionshipStore]: ../../../agent/src/agent/companionship/store.py
[py:CompanionshipService.ensure_inner]: ../../../agent_bridge/src/agent_bridge/companionship/service.py
[py:CompanionshipConfig.from_settings]: ../../../agent/src/agent/companionship/config.py
[activity]: ../../../agent/src/agent/companionship/activity.md
[py:CompanionshipService.start]: ../../../agent_bridge/src/agent_bridge/companionship/service.py
[py:CompanionshipService.tick]: ../../../agent_bridge/src/agent_bridge/companionship/service.py
[py:CompanionshipStore.begin]: ../../../agent/src/agent/companionship/store.py
[py:AgentRuntime.submit]: ../../../agent/src/agent/runtime/__init__.py
[approvals]: tools-approvals.md
[py:ApprovalBroker.mode_state]: ../../../agent/src/agent/approvals/broker.py
[py:CompanionshipStore.schedule]: ../../../agent/src/agent/companionship/store.py
[py:CompanionshipStore.finish]: ../../../agent/src/agent/companionship/store.py
[py:CompanionshipService.control]: ../../../agent_bridge/src/agent_bridge/companionship/service.py
[py:CompanionshipStore.forget_session]: ../../../agent/src/agent/companionship/store.py
[py:capture_changes]: ../../../agent/src/agent/companionship/snapshot.py
[py:prepare_wake_overview]: ../../../agent/src/agent/companionship/snapshot.py
[py:GovernedModel.stream]: ../../../agent/src/agent/companionship/model.py
[py:CompanionshipStore.acknowledge]: ../../../agent/src/agent/companionship/store.py
[py:ConversationAccessService.has_read_message]: ../../../agent/src/agent/sessions/access/service.py
[activity-ui]: ../../../frontend/src/pages/chat/components/ChatContentSurface.tsx
[py:ReadInnerActivityTool.invoke]: ../../../agent/src/agent/tools/builtin/conversation_access/inner_activity.py
[py:project_turn]: ../../../agent/src/agent/memory_feed.py
[semantics]: session-semantics.md
[py:SendConversationMessageTool.invoke]: ../../../agent/src/agent/tools/builtin/conversation_access/delivery.py
[py:SessionDeliveryService.submit]: ../../../agent_bridge/src/agent_bridge/session_delivery/service.py
[py:SessionDeliveryStore.submit]: ../../../agent/src/agent/session_delivery/store.py
[packaging]: packaging.md
[bridge]: bridge.md
[py:SessionDeliveryService.sync_update_events]: ../../../agent_bridge/src/agent_bridge/session_delivery/service.py
[py:SessionDeliveryService.pending_update_events]: ../../../agent_bridge/src/agent_bridge/session_delivery/service.py
[py:CompanionshipService.may_share_update]: ../../../agent_bridge/src/agent_bridge/companionship/service.py
[py:SessionDeliveryStore.update]: ../../../agent/src/agent/session_delivery/store.py
[py:test_update_is_available_only_to_an_authorized_normal_wake]: ../../../agent_bridge/tests/test_companionship_runtime.py
[py:test_update_notice_requires_current_wake_and_one_receipt_across_restarts]: ../../../agent_bridge/tests/test_session_delivery_service.py
[py:test_update_notice_revoked_after_send_claim_blocks_qq_without_losing_receipt]: ../../../agent_bridge/tests/test_session_delivery_service.py
[routes]: ../../../agent_bridge/src/agent_bridge/companionship/routes.py
[py:SessionManager.append_delivered_message]: ../../../agent/src/agent/sessions/manager.py
[share-ui]: ../../../frontend/src/pages/chat/components/RunExecutionDisclosure.tsx
[py:iter_application_events]: ../../../agent/src/agent/sessions/steering.py
[py:NotificationService.on_prepared_message]: ../../../agent_bridge/src/agent_bridge/notifications/service.py
[py:MessageExposureService.evidence]: ../../../agent_bridge/src/agent_bridge/message_exposure.py
[persona-tests]: ../../../agent/tests/test_effective_persona.py
[py:test_editor_candidate_keeps_session_base_revision_after_external_edit]: ../../../agent_bridge/tests/test_persona_routes.py
[py:test_strategy_segment_persists_after_persona_switch]: ../../../agent/tests/test_system_prompt_integration.py
[wake-tests]: ../../../agent/tests/test_companionship_state.py
[wake-cache-tests]: ../../../agent/tests/test_companionship_cache_trace.py
[py:PromptCacheTraceTracker.comparison_for]: ../../../agent/src/agent/prompt_cache_trace.py
[providers]: providers.md
[runtime-tests]: ../../../agent_bridge/tests/test_companionship_runtime.py
[read-tests]: ../../../agent/tests/test_conversation_access.py
[py:test_completed_inner_observation_enters_shared_memory_without_another_user_turn]: ../../../agent/tests/test_memory_feed.py
[delivery-tests]: ../../../agent_bridge/tests/test_session_delivery_service.py
[py:test_immediate_qq_reply_sees_persisted_share]: ../../../agent_bridge/tests/test_human_input.py
[ui-tests]: ../../../frontend/src/stores/sessionProjection.test.ts
[memory-scope]: memory.md
