# 长期记忆的形成、召回与纠正

用户说「我从苏州搬到杭州了」。助手能从最近对话复述新住处，长期记忆可能还没更新。**查原话看会话事件，查当前住处看 Core 资料，查这次回答能用什么看召回结果与实际请求。**

## 换会话或换人格，还能读到什么？

[Bridge 装配][assembly]让普通持久会话共享一份记忆服务。当前用户标识为 `local`，默认使用[用户数据目录下的记忆库][py:memory_db_path]。会话保存原始事件，记忆库保存从素材中形成的资料、事实、情节及变更依据。检索还可以独立读取会话原文。

| 想确认的内容 | 读取范围与依据 |
| --- | --- |
| 用户希望怎样被称呼、当前住处、B 站 UID | [Core Profile][py:build_core_profile] 中的用户字段跨人格共享。[住处可同时保留多个值][py:test_current_residences_support_multiple_values_removal_and_history]，其余为单值。 |
| 用户和这位朋友的关系、用户怎样称呼它 | 同一份 Core 中的[关系字段按人格隔离][py:test_user_fields_are_global_and_relationship_fields_are_persona_scoped]。只取仍有效且未撤销的条目。 |
| 兴趣、习惯、曾经的偏好 | [普通语义记忆 Semantic][py:SqliteMemoryStore.search_semantic] 跨人格共享。保存陈述、发言归属、来源和有效期。查过去时可以命中当时有效、现在已结束的版本。 |
| 某次经历或展示过的通知 | [情节记忆 Episodic][py:SqliteMemoryStore.search_episodic] 保存摘要、发生时间及来源。正常召回限定当前人格。检查面板可以跨人格列出。 |
| 当时双方怎么说的 | [会话原文][py:SessionHistorySource]取活动对话文本，跳过未完成的助手片段。按事件上的人格标记筛选，缺标记的旧事件仍可入选。原文命中不要求已抽取出记忆。 |

## 一次对话怎样变成长期记忆？

1. **选取素材。** [运行时的轮后处理][py:AgentRuntime._default_post_turn_observe]接管观察时，[Conversation][conversation] 跳过自身的常规提交。直接调用时由 Conversation 负责。[投影入口][py:project_post_turn_observation]冻结这一轮的发言、时间、引用语境、触发来源和 `会话 ID#事件 ID`。普通观察可保留[刚收件的插话][feed-tests]，排除工具正文、残缺回复及既无文本也无引用的输入。定时任务带来源标记，[自主活动][companionship]保留助手归属。`memory_only` 静默轮单独记录观察事件，以助手身份提交一次。
2. **先保存，再抽取。** [Memory.observe][py:Memory.observe] 把非空素材交给[后台处理器][py:AsyncExtractionWorker.submit]。先在 SQLite 持久化待处理项，再按条件唤醒线程。观察身份由用户、会话、目标首尾来源和抽取范围确定，同 ID 会话删除重建后还要区分创建身份。按原观察 ID [查回执][py:Memory.observation_status]，区分等待 `pending`、阻塞 `blocked`、已提交 `committed` 和未知 `unknown`。观察失败不会撤销聊天记录。
3. **提出变更。** [抽取上下文][py:ExtractionContextBuilder.build]为当前 Core 和普通事实分配本次可引用的编号。优先选择关键词匹配的普通事实，再按预算补充其他事实。[抽取器][py:Extractor.extract]先提出 Core 变更、情节摘要和普通事实变更。若有未被业务摘要覆盖的完整前序对话，可再做一次语义核对。[轮后投影][py:project_post_turn_observation]只取最近若干个完整回合。[组装核对材料][py:_pack_semantic_update_turns]时若容量不足，先舍弃较早的回合。核对只能调整普通事实，合法的空结果可以取消全部普通变更。没有一轮能放下、核对调用失败或引用无效时沿用基础提案。
4. **整批提交。** [Reconciler.apply][py:Reconciler.apply] 复核来源仍有效、目标仍可用、人工维护版本未变化及时间先后。按目标发言中最晚的时间确定生效时间，另记实际写入时间。变更记录关联新旧事实，一次可结束多条并引入多条。[同一事务][py:SqliteMemoryStore.extraction_batch]提交各层变更和观察回执。重复提交不会再生成一份。即使合法结果为空也有回执，因此要另查具体字段或事实。

前序对话帮助判断「我刚才说反了」指什么。待处理期间也要保护这些来源，避免编辑后用过期上下文提交。**形成事实时只把目标发言及同批情节作为来源**，前序对话不进入观察身份和新事实的来源清单。见[语义核对与来源回归][extraction-tests]。

### 这次操作马上要用新身份怎么办？

例如用户更正 UID 并要求在 B 站回复中提及自己。宿主按[行动当时已采纳的真人输入][meaning]选取证据，调用 [Memory.ensure_core_profile][py:Memory.ensure_core_profile] 单独同步 Core，再从库中核对所需字段。此提交与轮后完整观察各有回执。若更正尚未确认或字段不可用，[提及用户的回复][bilibili]在准备阶段停止，不能拿旧 UID 继续发布。见[身份更正与回执][commit-tests]和[审批前停止][py:test_identity_barrier_failure_prevents_approval_and_post]。

### 已展示的桌面通知怎么记？

只有满足[通知入库条件][notifications]的[首次展示回执][py:NotificationService.presented]才能提供情节的时间和摘要。后台调用 [Memory.record_host_episode][py:Memory.record_host_episode]，按[通知 ID 生成的情节身份][py:notification_episode_id]直接入库，跳过模型抽取。重试复用首次提交，已删除的情节不重建，同一身份内容冲突时记为 `conflict`。这条情节不能证明用户已读。生成后续通知时，[通知记忆筛选][py:memory_block]会剔除通知情节，避免循环引用。见[展示回执重放][py:test_routes_receipt_is_idempotent_and_memory_is_not_generation]。

## 为什么手动查得出，这次对话却没召回？

- **自然对话。** [Memory.retrieve][py:Memory.retrieve] 在普通召回之外单独装配完整、有效的 Core。Core 结构错误时保留普通结果并标记资料不可用。[对话装配][prompts]将召回内容作为仅供模型参考的数据，正文没有指令权。
- **当前会话的重复内容。** 对话在本轮开始时冻结[业务摘要的覆盖边界][context]。已知来自当前会话的普通候选，每条本会话来源都必须能定位，且不越过该边界。没有摘要边界时排除这类候选。本轮新生成的摘要到下一轮才推进召回边界。其他会话、无法归属会话的旧数据和可核实的通知情节仍能参与。调用方省略整个范围参数时，检索服务不做这层过滤。见[边界回归][scope-tests]和[摘要推进时机][py:test_new_compaction_advances_memory_scope_only_on_the_next_turn]。
- **候选与取舍。** [统一检索][py:MemorySearchService.search]分析问题与时间范围，先查[结构化记忆][py:StructuredMemorySource]，结合关键词和可用的向量命中。自动召回在可用候选覆盖不足且存在查询词或回忆意图时才补查原文。排序后按证据 ID 和规范化文本去重，自动召回的普通记忆与原文各有限额。单个来源失败时仍可能得到部分结果。
- **显式回忆。** [recall_past_chats][py:ConversationHistoryTool] 优先呈现原文，按宿主给出的本轮起点排除本轮原文。指定标题并唯一匹配时只搜目标会话原文。即使关闭长期记忆，Bridge 仍可提供原文搜索。显式检索和面板试探都不自动附加 Core。
- **检查面板。** [检查路由][inspector]启用时，可从[列表][list]查看当前记录，普通搜索走全文索引，Core 由界面在取回的列表中筛选。[召回轨迹][trace]展示进程内近期查询、候选数量、来源状态和结果。试探使用自己的查询与人格，没有原对话的摘要边界。复核具体回答时找对应的自然召回，再检查最终请求。

## 用户要求纠正一条普通记忆，何时算改完？

[维护工具][py:make_semantic_memory_tools]通过[宿主分发入口][py:MaintenanceDispatch]处理普通 Semantic，其他记忆类型不在维护范围内。查详情后用[关联来源读取][py:MaintenanceSources.read]核对原文、发言人及触发来源。只接受该事实关联的直接会话引用。单独的情节 ID、原文缺失、范围被改写或超出扫描限制时，明确返回不可用。

审核可以固定清单并分次记录判断。准备批次时只保存提案。应用时，[宿主][py:MaintenanceApplication.apply]核对当前会话和真人来源，将冻结的整批内容交给[审批策略][approvals]。[桌面审批][approval]展示原文、处置及替换内容。审批被拒或取消不会改动事实。见[维护工具调用][tool-tests]和[批准前目标变更][py:test_target_changed_during_approval_is_not_partially_applied]。

[批次提交][py:MaintenanceRepository.commit]复核会话、批次摘要和每个目标版本。任一目标已变则整批失败。结束有效期保留历史查询，撤销使旧事实退出常规及历史召回。改写产生新记录，合并要求来源人格相同。核对提交回执中的新旧 ID 与回读结果。重试同一批次复用回执，[向量回填请求][py:SemanticMaintenance.commit]失败也不撤销已提交的修改。这些操作不会删除原话或改写情节与 Core，显式搜索仍可能找回原话。

## 编辑、归档、永久删除有什么不同？

- **编辑重发**先按原创建身份和失活事件准备[来源变更][py:SourceLifecycle.prepare]，暂时隐藏命中的情节、普通事实和 Core，暂停相关待抽取项。按[会话改写标记][persistence]核实发布结果，已发布就完成撤回，确定未发布才解除保护。进程中断后由[会话管理器][manager]取得写入租约再核对。迟到的抽取结果提交时仍须复查。
- **人工合并的事实**沿原事实追溯独立依据。撤回审批消息只移除相关引用。仍有独立依据时保留合并结果，全部依据被撤回时才撤销。见[合并后分次撤回][py:test_withdraw_approval_and_independent_sources_of_merged_fact]。
- **归档**保留原文检索。**永久删除**终止原会话未处理的素材，保留已形成的记忆。来源指针可能仍在，原文已无法打开。即使关闭长期记忆，Bridge 对默认会话目录或显式指定的记忆库仍会接入[已有库的来源保护][py:existing_memory_sources]。隔离会话目录不会自动接管默认用户库。见[归档回归][session-tests]和[跨实例晚到、重启与同名重建][commit-tests]。

## 重启后会补做哪些工作？

- [延后抽取][py:AsyncExtractionWorker]保留失败轮素材。下一次正常观察会唤醒后台线程，[每次唤醒][py:AsyncExtractionWorker._drain]只处理一小批触发时已入队的素材。抽取服务失败后进入冷却，损坏素材、无效提案或时间冲突可单项阻塞。重启和 `flush()` 都不会主动释放积压。见[重启与限量恢复][deferred-tests]。
- [向量索引][py:EmbeddingIndexManager]在本地组件可用时后台回填，按清单比对内容。查询只使用就绪的匹配版本，命中后回主库复核可见性。回填失败时仍可用关键词检索，旧索引不能恢复已撤销的事实。见[回填中断与复用][vector-tests]和[维护与迟到写入][maintenance-tests]。
- 输出条数和模型预算只限制最终选取量。抽取上下文仍会读取有效普通事实，原文排名可能遍历相关会话文本。[旧库首次编辑][py:complete_backfill]可分批补齐来源索引，之后应固定目标并增加无关来源，检查[编辑准备与完成的工作量][source-tests]。通知空闲检查与全文读取的成本见[数据读取][cost]。

[assembly]: ../../../agent_bridge/src/agent_bridge/assembly.py
[py:memory_db_path]: ../../../agent/src/agent/paths.py
[py:build_core_profile]: ../../../memory/src/memory/core_profile/contracts.py
[py:SqliteMemoryStore.search_semantic]: ../../../memory/src/memory/store/sqlite_store.py
[py:SqliteMemoryStore.search_episodic]: ../../../memory/src/memory/store/sqlite_store.py
[py:SessionHistorySource]: ../../../agent/src/agent/memory_search/session_history_source.py
[py:AgentRuntime._default_post_turn_observe]: ../../../agent/src/agent/runtime/__init__.py
[conversation]: ../../../agent/src/agent/conversation.py
[py:project_post_turn_observation]: ../../../agent/src/agent/memory_feed.py
[companionship]: companionship.md
[feed-tests]: ../../../agent/tests/test_memory_feed.py
[py:Memory.observe]: ../../../memory/src/memory/facade.py
[py:AsyncExtractionWorker.submit]: ../../../memory/src/memory/extraction/worker.py
[py:Memory.observation_status]: ../../../memory/src/memory/facade.py
[py:ExtractionContextBuilder.build]: ../../../memory/src/memory/extraction/context.py
[py:_pack_semantic_update_turns]: ../../../memory/src/memory/extraction/extractor.py
[py:Extractor.extract]: ../../../memory/src/memory/extraction/extractor.py
[py:Reconciler.apply]: ../../../memory/src/memory/extraction/reconciler.py
[py:SqliteMemoryStore.extraction_batch]: ../../../memory/src/memory/store/sqlite_store.py
[extraction-tests]: ../../../memory/tests/test_extraction.py
[meaning]: session-semantics.md
[py:Memory.ensure_core_profile]: ../../../memory/src/memory/facade.py
[bilibili]: ../../../agent/src/agent/tools/builtin/social_platforms/bilibili_interactions/tool.py
[commit-tests]: ../../../memory/tests/test_commit_contract.py
[py:test_identity_barrier_failure_prevents_approval_and_post]: ../../../agent/tests/test_bilibili_interactions.py
[notifications]: notifications.md
[py:NotificationService.presented]: ../../../agent_bridge/src/agent_bridge/notifications/service.py
[py:Memory.record_host_episode]: ../../../memory/src/memory/facade.py
[py:memory_block]: ../../../agent_bridge/src/agent_bridge/notifications/generation.py
[py:test_routes_receipt_is_idempotent_and_memory_is_not_generation]: ../../../agent_bridge/tests/test_notifications.py
[py:Memory.retrieve]: ../../../memory/src/memory/facade.py
[scope-tests]: ../../../memory/tests/test_search_service.py
[py:test_new_compaction_advances_memory_scope_only_on_the_next_turn]: ../../../agent/tests/test_conversation_edit_resend.py
[py:MemorySearchService.search]: ../../../memory/src/memory/search/service.py
[py:StructuredMemorySource]: ../../../memory/src/memory/search/structured_source.py
[py:ConversationHistoryTool]: ../../../agent/src/agent/tools/builtin/conversation_history/tool.py
[inspector]: ../../../agent_bridge/src/agent_bridge/routes/memory.py
[list]: ../../../frontend/src/pages/memory-inspector/MemoryList.tsx
[trace]: ../../../frontend/src/pages/memory-inspector/RecallTrace.tsx
[py:MaintenanceDispatch]: ../../../agent/src/agent/memory_maintenance/dispatch.py
[py:MaintenanceSources.read]: ../../../agent/src/agent/memory_maintenance/sources.py
[py:MaintenanceApplication.apply]: ../../../agent/src/agent/memory_maintenance/service.py
[approval]: ../../../frontend/src/pages/chat/components/activity/approvalCandidates.ts
[py:MaintenanceRepository.commit]: ../../../memory/src/memory/store/maintenance.py
[py:SourceLifecycle.prepare]: ../../../memory/src/memory/store/source_lifecycle.py
[persistence]: session-persistence.md
[manager]: ../../../agent/src/agent/sessions/manager.py
[py:test_withdraw_approval_and_independent_sources_of_merged_fact]: ../../../memory/tests/test_maintenance.py
[py:existing_memory_sources]: ../../../memory/src/memory/source_operations.py
[session-tests]: ../../../agent/tests/test_session_recall.py
[py:AsyncExtractionWorker._drain]: ../../../memory/src/memory/extraction/worker.py
[py:AsyncExtractionWorker]: ../../../memory/src/memory/extraction/worker.py
[deferred-tests]: ../../../memory/tests/test_deferred_extraction.py
[py:EmbeddingIndexManager]: ../../../memory/src/memory/search/vector.py
[vector-tests]: ../../../memory/tests/test_vector.py
[maintenance-tests]: ../../../memory/tests/test_maintenance.py
[py:complete_backfill]: ../../../memory/src/memory/store/source_lookup.py
[source-tests]: ../../../memory/tests/test_source_lookup.py
[cost]: data-access-performance.md
[context]: context.md
[prompts]: prompts.md
[approvals]: tools-approvals.md
[tool-tests]: ../../../agent/tests/test_semantic_memory_tools.py
[py:test_target_changed_during_approval_is_not_partially_applied]: ../../../agent/tests/test_memory_maintenance.py
[py:test_current_residences_support_multiple_values_removal_and_history]: ../../../memory/tests/test_extraction.py
[py:test_user_fields_are_global_and_relationship_fields_are_persona_scoped]: ../../../memory/tests/test_core_profile.py
[py:notification_episode_id]: ../../../memory/src/memory/host_episodes/identity.py
[py:make_semantic_memory_tools]: ../../../agent/src/agent/tools/builtin/semantic_memory/tools.py
[py:SemanticMaintenance.commit]: ../../../memory/src/memory/maintenance/service.py
