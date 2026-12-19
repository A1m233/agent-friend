# 202 · 模型历史与上下文管理重构 · 进度

## 总体状态

COMPLETED

[需求与验收条件](./requirement.md) · [已确认技术方案](./design.md) · Windows · 基线 `f448d57a`

## 任务列表

- [x] 固定合成历史、正式请求和增长基线，记录旧行为。
- [x] 统一模型历史增量与恢复判定，移除业务全量回退，保护编辑与旧历史。
- [x] 验证提交链、处理来源和中断恢复，隔离未生效的上下文候选。
- [x] 统一请求构造、重试和提交，保留已采纳输入、附件及执行事实。
- [x] 在当前窗口压缩，限定摘要输入超窗兜底，区分替换、归纳和记忆范围。
- [x] 验证日常追加、工具投影、提交、终态和恢复成本，核对现行架构说明。
- [x] 运行项目检查和专项验证，记录平台缺口。
- [x] 用户验收。

## AC 验证

以下勾选仅表示在 Windows 上通过对应的确定性验证。平台专项、真实模型观察和用户验收单列。

- [x] AC-01 [提醒来源与漏记恢复](../../../agent/tests/test_session_reminder_projection.py)、[投递后重开](../../../agent/tests/test_session_delivery.py)。
- [x] AC-02 [跨入口与重开](../../../agent/tests/test_model_history_surfaces.py)、[插话采纳](../../../agent/tests/test_conversation_steering.py)及[定时任务](../../../agent/tests/test_session_rollout.py)。入口覆盖到对话引擎参数，未连接外部渠道。
- [x] AC-03 [真实子进程中断](../../../agent/tests/test_model_history_interruption.py)、[未提交的摘要与精简记录](../../../agent/tests/test_context_publication.py)及[提交回执丢失](../../../agent/tests/test_session_rollout_v2.py)。
- [x] AC-04 [并行工具和审批期间退出](../../../agent/tests/test_model_history_interruption.py)、[输出写入故障](../../../agent/tests/test_output_history_publication.py)。
- [x] AC-05 [编辑与撤销](../../../agent/tests/test_conversation_edit_resend.py)、[编辑提交失败](../../../agent/tests/test_session_edit_publication.py)。
- [x] AC-06 [重试、附件降级和权限变更](../../../agent/tests/test_conversation_request_retries.py)、[草稿撤回](../../../agent/tests/test_conversation_retry_reset.py)。
- [x] AC-07 [连续压缩](../../../agent/tests/test_context_task_compaction.py)和[长任务重开](../../../agent/tests/test_long_session_recovery.py)。
- [x] AC-08 [明确超窗后成功](../../../agent/tests/test_context_summary_retry.py)、[覆盖缺口继承](../../../agent/tests/test_context_checkpoints_coverage.py)和[记忆边界](../../../agent/tests/test_memory_feed.py)。
- [x] AC-09 [提供方明确错误码与不充分证据](../../../llm_providers/tests/test_context_window_and_usage.py)、[非容量拒绝和未知错误](../../../agent/tests/test_context_summary_retry.py)。
- [x] AC-10 [次数耗尽与主请求拒绝](../../../agent/tests/test_context_summary_retry.py)、[过期请求](../../../agent/tests/test_context_publication.py)和[恢复操作提示](../../../agent_bridge/tests/test_model_failure_mapping.py)。
- [x] AC-11 [旧版迁移及混读](../../../agent/tests/test_session_rollout_v2.py)、[已展开历史的检测与隔离恢复](../../../agent/tests/test_delivery_expansion.py)。
- [x] AC-12 [模型来源与读取](../../../agent/tests/test_session_request_history.py)、[终态缓存与冷恢复](../../../agent/tests/test_execution_snapshot_suffix.py)、[用量索引](../../../agent/tests/test_session_usage_history.py)、[工具投影](../../../agent/tests/test_context_tool_projection.py)。

## 模型输入核对

下表取 SHA-256 前 16 位。样例使用固定时钟、合成事件和记录型假模型。保留由用户确认的输入差异，省略差异文件中空行的空格。未修改提示词模板或工具定义。

| 样例 | 基线 | 确认稿与正式入口实测 |
| --- | --- | --- |
| [提醒遗漏](assets/approved-inputs.md#补回已履约的提醒)、[原文展开](assets/approved-inputs.md#保留已验证摘要) | `6EDE2C6F3098053C`、`B81562AFF5DB1B4E` | 正常、追加、缺口及旧版游标已前移四种情形均为 `9CA897B627B98663` |
| [请求重试](assets/approved-inputs.md#请求重试) | `10DDAC1AB16E2E05` | 四个场景的九次请求合并为 `C1D22B6FF9E04D96` |
| [连续压缩及明确超窗后的重试](assets/approved-inputs.md#连续压缩与超窗重试) | `CD67C8397E09FF35` | 首次 `488B7F3E7DDD4DA1`，重试 `EACC71F7E7BEAAE4` |

## 实现日志

| 日期 | 完成内容 | 验证或备注 |
| --- | --- | --- |
| 2026-12-19 | 获准开始实现，核对需求与设计状态。 | 刷新主干后功能分支与 `origin/main` 一致。使用隔离数据和模拟模型。 |
| 2026-12-19 | 基线八个测试文件 172 项通过。另用合成事件触发提醒遗漏、历史重新展开、请求重试材料丢失和重复归纳原文。 | 从真实对话和摘要入口使用记录型假模型捕获现行输入。三组独立候选及逐字差异均获用户确认，接入后重渲染与确认版本一致。 |
| 2026-12-19 | 接入按来源恢复、提交验证、过期请求保护、旧展开检测和显式恢复。 | 先行集成发现无运行 ID 的工具来源误判、断尾和未决工具的处理顺序问题，已修正并安排复验。 |
| 2026-12-19 | 请求重试保留本轮来源，连续压缩复用有效窗口。摘要输入明确超窗后才允许省略安全整轮，记录实际来源、缺口和记忆边界。 | [重试测试](../../../agent/tests/test_conversation_request_retries.py)、[超窗恢复](../../../agent/tests/test_context_summary_retry.py)、[覆盖证明](../../../agent/tests/test_context_checkpoints_coverage.py)。 |
| 2026-12-19 | 测量低水位工具结果投影和执行快照保存。 | 128 组工具的估算消息次数从 32,134 降到 253。2,000 组固定随机输入的投影与统计一致。固定 8 KB 用户输入和一次追加，历史无关记录 0、1,000、100,000 条时，原终态缓存分别编码 3、1,003、100,003 条事件，优化后都不重新编码旧事件。增量证明分别写 491、492、493 字节。未计首次建库与合并。 |
| 2026-12-19 | 补齐业务索引与冷读对未提交上下文的处理。离线修复前核对原始日志，丢失写入回执时通过维护读取核实提交。 | 全量检查发现断链修复遗漏未提交行、写入回查越过读取职责边界。复测补充了未发布工具记录和缓存、导入一致性两个用例。 |
| 2026-12-19 | 完成 Windows 检查，更新会话写入、对话循环、上下文与读取性能说明。 | 全量分组与专项复验按用例身份去重，6,928 通过、15 跳过、0 遗留失败。最后一组 84 项全部通过。 |
| 2026-12-19 | 用户在查看实施和验证结果后要求合入主干并推送，验收完成。 | 已复核 Windows 验证记录及主干基线。下列平台和真实服务的验证范围保持不变。 |

## 验证范围

- `scripts/check/run.ps1 --plan --base origin/main` 选中后端，打包分类为标准源码验证。架构引用、导航、工作区、Mermaid、Ruff 和 mypy 均通过。未改前端、原生行为、依赖或资源装载，未出包。
- 通过 `scripts/check/run.ps1` 和 `scripts/test/run.ps1` 执行后端检查。使用 `-p no_external_http` 和本地模型成本表。测试子进程从 `NO_PROXY` 排除会令 HTTP 客户端初始化失败的 `::1` 与 `::1/128`，系统设置未改。
- 以默认收集结果核对 524 个文件，分五组执行 6,941 项。初次分组有两项失败，修复后复验受影响范围并新增两项。工具取消用例在并行验证中一次未能在一秒内启动，未放宽超时，单独连续三次及最终组合复验均通过。两组进程退出时第三方 `bilibili_api` 清理回调报告事件循环已关闭。
- 15 项跳过涉及平台或符号链接权限、隔离主干对照、ONNX 资产及安装包环境。未在 macOS 运行。可在对应主机用 `scripts/test/run.sh` 执行上述中断、编辑、维护及恢复用例，核对文件替换、写入租约和重开后的请求。
- 合成输入和假模型可验证发送内容、尝试次数、提交顺序与覆盖范围。未使用真实模型，未接入外部消息或语音通道，未操作真实会话。实际摘要质量、服务商容量和跨轮自然语言隐含依赖仍有观察空间。当前省略仅适用于具备独立完成证据的早期普通问答。
