# 性能与资源约束

先固定用户实际需要的结果和环境，再增加无关历史、候选或并发量。区分可观察的等待、系统做了多少工作、哪些资源还被占用。单次耗时受缓存和主机负载影响，不能单独证明成本会随数据量怎样变化。

## 慢在哪里，先看哪段

| 现象 | 分段核对 | 容易漏掉的成本 |
| --- | --- | --- |
| 桌面已经显示，首条消息仍没响应 | 启动 → 窗口可用 → 点击 → 实际提交 → 持久化收件 → 首个模型请求 → 首段输出 | [安装文件验证和服务启动][desktop]、目标核实、[预热交接与冷回放][access]、模型推理分开记。模型替身只能说明本机处理到请求发出的时间 |
| 消息已收，首段回复慢 | 看[排队与绑定][execution]、会话恢复、[召回和上下文][context]、[提供方请求与重试][providers] | 一次执行可能有多次请求，审批、外部服务等待和工具运行时间不属于模型生成时间 |
| 打开会话快，翻页或搜索慢 | 对比目标页大小、游标是否失效、实际读取范围以及[渲染合并][frontend] | [原文检索][history]按文本范围检索，和按 ID 取一条记录的开销不同。返回一页也可能复制已有前端数组 |
| 窗口空闲仍有后台工作 | 分开看推送心跳、[通知增量与到期重试][notifications]、[任务唤醒][schedule]、[主动陪伴][companion]、[记忆维护][memory]和[能力更新][skills] | 没有新消息仍可能有未确认投递或到期工作。先核对待处理量，再检查是否重复遍历已完成历史 |

## 已有增长回归能证明什么

表中每一行都限定了适用场景。点击用例可以查看实际夹具、观测方式和容差。比较成本前先验证返回结果、身份和顺序一致。

| 固定的工作 | 改变的输入或条件 | 要守住的边界及回归 |
| --- | --- | --- |
| 读取同一会话的一条记录 | 分开测首次建索引和已建索引后的定点读取 | [首次扫描与热读][py:test_cold_bootstrap_streams_once_and_warm_points_deserialize_only_targets]区分两种路径，热读只反序列化所需目标。仅[查状态][py:test_state_does_not_bootstrap_business_index]无需建完整业务索引 |
| 查最近真人输入、编辑目标或指定运行 | 增加同类定时消息、同执行的干扰记录，覆盖命中与未命中 | [比较查询工作量][py:test_input_queries_skip_same_kind_and_same_run_interference]，同时保留新旧事件、已失活与来源过滤语义 |
| 已有会话的启动收件 | 缺展示索引、并发追加、前台抢占后台恢复 | [一次收件][py:test_missing_index_admits_once_without_building_display_history]无需先建完整展示历史。[恢复让出][py:test_blocked_startup_recovery_yields_to_input_and_exits_before_runtime_close]只适用于允许让出的阶段 |
| 更新已验证的会话前缀 | 在正常运行上追加，或编辑后模拟提交中断 | [热路径维护来源摘要][py:test_warm_turn_maintains_source_hash_without_reading_history]和[增量编辑发布][py:test_verified_incremental_commit_and_crash_after_sync]不能推导出所有冷启动都免扫描 |
| 编辑命中既定记忆来源 | 增加不相关的来源证据 | [来源查找][py:test_edit_vm_work_is_bounded_as_unrelated_provenance_grows]限定无关记录的影响。需要传播到更多关联事实时，[实际关联范围][py:test_completed_edit_cost_tracks_new_holds_and_lineage]也会增大 |
| 判断一个附件能否回收 | 增加无关载荷、保留失活引用或改变拥有者 | [避免读无关正文][py:test_fixed_candidate_avoids_unrelated_payloads]。收集证据不足时必须保留文件，详见[回收保护][attachments] |
| 没有待处理通知且游标已追平 | 增加已完成历史，合计一次后台处理与一次增量同步 | [空闲成本回归][py:test_idle_notification_cost_is_independent_of_completed_history]同时核对 SELECT 数、SQLite 指令增量和写事务。相同的查询次数也可能掩盖全表扫描 |
| 为同一模型请求搜索合适的上下文候选 | 重复材料、配置变化或再次读取图片 | [重复出现的组件][py:test_cost_cache_keeps_duplicate_occurrences_and_new_output_bounds]仍要计量，图片可在[同一次候选搜索][py:test_candidate_images_read_once_but_final_and_next_search_refresh]复用，不能把一次读取永久当作有效结果 |

## 哪些操作需要完整工作量

- **来源与完整性。** 首次索引、源文件被替换、历史改写后无法确认前缀、损坏检测、导出与安装校验可能需要完整读取。用[读取观察][read]和[文件观察][file]区分 SQL、反序列化与实际文件读取。另记首次、已预热、失效重建三组结果。
- **有效上下文。** 模型历史变长、工具结果增加、加入图片或更换模型都会改变请求预算。缓存输入仍占窗口，不能把计费折扣当成可用上下文。核对[模型可见材料][prompts]和[用量校准][context]。
- **持续占用。** [命令进程][command]的终态与工作区资源释放分别记录。不能只看主进程退出就清理目录。桌面[电源策略][desktop]、[桌宠渲染][pet]与[语音采集][voice]也有各自的启停条件。
- **跨端与外部成本。** 一次[外部查询][external]、一条 [QQ 回复][im]、一次[评测][evaluation]可能派生多次请求。固定一条待处理消息并增加已结算记录，分别验证入站、普通回复和定时通知的待处理查询成本。比较时区分本机处理、网络重试、实际模型调用和渠道发送次数。开发构建的磁盘开销与产品运行不同，见[构建存储][dev]。

## 如何验证一次操作的完整成本

按[编码设计规则][coding]识别增长维度，按[交付规则][delivery]选择回归和记录证据。以“在一个会话中追加一条消息”为例。

1. **分开改变规模。** 固定消息、当前页、显示行数及窗口数量，先增加其他会话，再单独增加同一会话早已结束的任务。另做一组确实改变更多会话的批量操作，检验成本能否用实际变化量解释。对照每组的身份、顺序和副作用次数。
2. **沿写入追到展示。** [单次追加回归][py:test_one_append_is_bounded_as_valid_and_unrelated_history_grow_independently]核对编码、复制、写入量和重开结果。继续检查版本记录改了多少行、是否整表重写、目录枚举及文件打开次数。跟踪[推送][bridge]到[各窗口][frontend]，统计派生请求、传输字节、复制、排序和渲染的行数。只画一屏仍可能先处理整个列表。
3. **验证例外能结束。** 用未命中、空页和失效游标检验提前退出，见[历史页工作量对照][py:test_older_page_cost_skips_unrelated_tail_and_validates_missing_cursor]。让写入与读取重叠，再中断并恢复。确认既不漏更新也不重复投递，单列首次建库和损坏修复的成本，随后再次运行正常操作，确认没有持续重建。
4. **测累计开销。** 固定时间分别观察空闲、连续活动和停止后收尾。合计各消费者的唤醒、读写、CPU 时间及峰值和稳定期内存。重复打开、关闭后核对订阅、定时器和文件句柄是否释放。用户等待时间和后台完成时间分别记录。

**反例。** [195 的导航测量][navigation-baseline]中，1,000 个会话只有 1 个可见。首行读取量降至 0 字节，仍打开了 1,000 个文件。仅限制解码次数会放过这种退化。对预期为零的额外工作直接断言次数，对允许增长的部分用相同条件下的多档规模对照，并结合实际查询与循环范围判断原因。

[coding]: ../../.cursor/rules/coding-design.mdc
[delivery]: ../../.cursor/rules/dev-workflow.mdc
[bridge]: topics/bridge.md
[navigation-baseline]: ../requirements/195-data-access-and-runtime-performance/progress.md
[py:test_one_append_is_bounded_as_valid_and_unrelated_history_grow_independently]: ../../agent/tests/test_rollout_write_growth.py
[py:test_older_page_cost_skips_unrelated_tail_and_validates_missing_cursor]: ../../agent/tests/test_session_page_costs.py
[desktop]: topics/desktop-runtime.md
[access]: topics/data-access-performance.md
[execution]: topics/execution-lifecycle.md
[context]: topics/context.md
[providers]: topics/providers.md
[frontend]: topics/frontend-state.md
[history]: topics/history-access.md
[notifications]: topics/notifications.md
[schedule]: topics/scheduling.md
[companion]: topics/companionship.md
[memory]: topics/memory.md
[skills]: topics/skills.md
[attachments]: topics/attachments.md
[prompts]: topics/prompts.md
[command]: topics/command-runtime.md
[pet]: topics/pet.md
[voice]: topics/voice.md
[external]: topics/external-services.md
[im]: topics/im.md
[evaluation]: topics/evaluation.md
[dev]: topics/development.md
[read]: ../../agent/src/agent/sessions/reading/observation.py
[file]: ../../agent/src/agent/sessions/file_observation.py
[py:test_cold_bootstrap_streams_once_and_warm_points_deserialize_only_targets]: ../../agent/tests/test_session_reading.py
[py:test_state_does_not_bootstrap_business_index]: ../../agent/tests/test_session_reading.py
[py:test_input_queries_skip_same_kind_and_same_run_interference]: ../../agent/tests/test_session_input_queries.py
[py:test_missing_index_admits_once_without_building_display_history]: ../../agent_bridge/tests/test_startup_input_contention.py
[py:test_blocked_startup_recovery_yields_to_input_and_exits_before_runtime_close]: ../../agent_bridge/tests/test_startup_input_contention.py
[py:test_warm_turn_maintains_source_hash_without_reading_history]: ../../agent/tests/test_session_rollout.py
[py:test_verified_incremental_commit_and_crash_after_sync]: ../../agent/tests/test_session_edit_publication.py
[py:test_edit_vm_work_is_bounded_as_unrelated_provenance_grows]: ../../memory/tests/test_source_lookup.py
[py:test_completed_edit_cost_tracks_new_holds_and_lineage]: ../../memory/tests/test_source_lookup.py
[py:test_fixed_candidate_avoids_unrelated_payloads]: ../../agent/tests/test_attachment_reference_indexes.py
[py:test_idle_notification_cost_is_independent_of_completed_history]: ../../agent_bridge/tests/test_notifications.py
[py:test_cost_cache_keeps_duplicate_occurrences_and_new_output_bounds]: ../../agent/tests/test_context_candidate_budget.py
[py:test_candidate_images_read_once_but_final_and_next_search_refresh]: ../../agent/tests/test_context_candidate_budget.py
