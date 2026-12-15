# 行为评测、记忆评测与开发回放

用户说「我已经纠正过，回答里还是旧信息」。要分别核对**纠正有没有写入、检索交给模型的材料里有什么、模型怎样使用这些材料**。可在 `memory_eval` 中分开观察[记忆写入和检索][memory]，再用 `agent_eval` 固定历史和工具结果，观察模型如何作答。要认定用户当时遇到了哪种情况，仍需比对[当次运行证据][diagnostics]。

## 行为评测怎样还原一轮对话？

1. [用例加载器][py:load_contracts]读取 YAML 契约并校验用例身份。[用例集摘要][py:build_case_set_meta]覆盖全部契约文件、引用的附件和技能包文件。[实际选择][py:select_contracts]另行记录，指定单条用例时优先取该条，否则按契约筛选，每个契约可分别限量。同一摘要下的两次报告仍可能跑了不同样本。
2. [单条执行][py:run_case]为每个样本创建临时会话和附件库。`fixture_session` 提供另一条过去会话，当前会话可以预置消息、已完成的工具事务或压缩检查点。只有本次提问进入被测的 `Conversation.stream`。测试可固定时钟、交互入口、定时来源和技能目录。手工选取的历史只覆盖写进样本的条件。
3. 工具来自正式注册表，匹配的夹具可沿用工具定义并替换执行结果。例如[多步检索用例][progress-case]给出固定搜索和读取结果，仍由被测模型决定调用顺序和最终说法。[记忆维护夹具][py:build_fixture]使用隔离库、正式维护工具和模拟审批。由此可以观察维护操作和回执，生产审批策略与外部副作用要另取证。
4. 运行器将当轮请求和结果按调用 ID 对应，历史工具记录另存。报告中的 `final_text` 拼接所有可见文本，`assistant_segments` 保留工具前后的非空片段。复核「最后只说要去查」时要单看最后一段。异常路径保留已有片段和工具记录，另记错误与停止原因。

### 自动通过说明了什么？

[判分器][py:judge_case]先处理运行错误，再采用用例自己的规则，缺省时按契约判定。读报告时，要把每个自动结论还原成它实际检查的条件。

| 报告中的结论 | 还需要核对什么 |
| --- | --- |
| 调用了指定工具 | `tool_must_be_called` 只比对工具名。[未收到结果的请求][py:_append_pending_tool_calls]也会进入轨迹，此时 `executed` 未知、结果为空且 `is_error` 为假。 |
| 工具调用符合成功条件 | `required_successful_tool_calls` 按名称、错误标志、参数子集、可选的结果片段和次数筛选。若未要求结果片段，待确认的调用也可能匹配。核对[实际派发与回执][tools]，确认操作目标和最终状态。 |
| 答复符合预期 | 文本包含、正则和措辞规则可能漏掉同义表达，也可能把否定或转述当成肯定。对照用户问题、当时可用的证据和完整答复，分清断言、引用与不确定表达。见[来源归属的正反例][py:test_case_level_rejects_assertive_source_attribution_but_allows_uncertainty]。 |

[评测入口][agent-main]逐项运行并在整批结束后[写入 JSON][py:write_report]，普通报告与基线分目录保存。退出码为零时仍可有失败用例。报告记录代码版本、工作树状态、模型配置、工具可用性、选择范围和逐例轨迹。复核时把自动结论与原话、分段、工具反馈逐项对照，分清行为偏差、判分误差、夹具失真和运行环境异常。

该入口没有逐条续跑或自动重复采样。中断后按事先固定的清单与已落盘报告确认完成项，只有控制台进度的批次可能已经消耗调用。单次命中只支持本次观察。若答案或样本特征已经写进被测提示词，能验证的范围限于该样本，还需独立保留样本来判断泛化。模型来源、重复次数和结果复核遵循[行为评测规则][governance]。

## 记忆评测如何分开抽取和检索？

[数据集入口][memory-main]把对话、问题和预期依据组织为样本。[写入适配器][py:ingest_case]按会话分片，保留说话人、时间和来源，逐片交给记忆系统并等待队列处理。[抽取阶段][py:ingest_case_database]为每个样本独立建库，记录每次抽取的状态、响应和数量。样本完成标记只表示写入流程结束，仍需查摘要中的空结果和错误。

[检索阶段][py:evaluate_case_database]读取已有库，禁止调用抽取模型。关键词、旧关键词和混合检索可以共用抽取结果。统一检索额外接入[样本会话历史][py:case_history_source]，命中证据可能来自原话。需要确认结构化记忆是否写对时，应核对来源与记忆层。混合检索依赖本地向量模型和分词资产，实际重建后检查索引就绪、活动代次和覆盖数，条件不满足时停止。

| 问题 | 评分依据与局限 |
| --- | --- |
| 召回材料包含几个目标事实？ | PerLTQA 的[锚点判分][py:AnchorRecallJudge.judge]按渲染文本中命中的子串比例计分。同义改写可能漏判，否定句也可能命中。无锚点时跳过，LoCoMo 只展示召回。 |
| 新事实出现后，旧事实是否还在？ | Core Profile 和 Semantic change 使用[分层判分][py:LayerConstrainedAnchorJudge.judge]。按题目指定的记忆层和字段查找，命中禁用层中的目标或禁用旧事实时该题得零。 |
| 原因在候选、筛选还是输出？ | [基线报告][memory-report]保留逐题召回条目、判分和可用的检索轨迹。[工作区结果][py:EvalWorkspace.save_outcome]还保留渲染文本。结合来源、候选、预算和索引状态核对。均分只统计有分数的问题，比较时同时看计分题数。 |

### 中断后哪些工作会重做？

- **普通续跑**用[工作区清单][py:EvalWorkspace.assert_compatible]核对数据文件、样本顺序、模型与抽取配置、相关源码指纹。[已完成样本][py:EvalWorkspace.is_ingested]要求数据库和匹配的完成标记同时存在。逐片写出的尝试记录用于诊断。[未完成样本][py:EvalWorkspace.reset_incomplete_case]会清理旧库和尝试记录，从该样本开头重新抽取。
- **只重放检索**沿用原抽取模型和抽取指纹，重新核对数据和选项，遇到未完成样本即停止。结果检查点按样本、检索模式、问题上限和检索评测源码指纹复用。命中检查点可直接返回旧结果。结果键未包含本地向量模型文件的内容，单独更换资产时要核实是否发生了实际重算。
- **专项抽取实验**另有更细的检查点。[稳定性实验][py:run_stability_probe]按固定片段和重复序号记录，不建记忆库。[配对实验][py:run_paired_extraction_probe]交替两种抽取版本的先后顺序。[交叉实验][py:build_factorial_corpora]按片段和版本保存输出，可重建两组库，再各自重放旧关键词与统一混合检索。抽取一致性、召回质量和生成质量分别解释。

## 哪些入口会产生额外成本？

真实行为评测和首次记忆抽取会调用模型。工具续接可能让一条用例产生多次请求，未替换的联网工具还依赖实际配置。抽取成本随片段、版本和重复次数增长，缩减检索问题数不会减少已经处理的片段。真实调用前需确认授权、模型来源、范围和预计调用量。报告、原始响应和工作区可能保存私人正文与工具参数。

- [检索基准][benchmark]可用合成语料比较排名与耗时，模型资产准备和建索引仍有本地成本。历史来源默认合成，选择本机历史会读取实际会话。基准数据只解释给定规模和环境的检索表现。
- [自主研究回放][research]可用本地模型替身和平台夹具检查单次输入的工具顺序与实体归属。审阅已有会话读取活动事件，真实执行另需模型和平台网络许可。
- [开发对话入口][cli]可直接装配本地会话和记忆，也可通过 [Bridge 客户端][py:BridgeClient.run]提交一轮。交互发送可能持久化并触发真实调用，历史展示只反映已有记录。

可复查的确定性用例包括[工具替身与历史注入][agent-tests]、[判分正反例][judge-tests]、[工作区兼容和无模型检索][replay-tests]、[旧事实误召回][py:test_layer_judge_rejects_recalled_forbidden_old_fact]、[交叉实验断点重建][factorial-tests]和[单次输入回放][research-tests]。

[memory]: memory.md
[tools]: tools-approvals.md
[diagnostics]: diagnostics.md
[py:load_contracts]: ../../../agent_eval/src/agent_eval/loader.py
[py:build_case_set_meta]: ../../../agent_eval/src/agent_eval/loader.py
[py:select_contracts]: ../../../agent_eval/src/agent_eval/selection.py
[py:run_case]: ../../../agent_eval/src/agent_eval/runner.py
[progress-case]: ../../../agent_eval/cases/c12-multi-step-progress-continuity.yaml
[py:build_fixture]: ../../../agent_eval/src/agent_eval/maintenance_fixture.py
[py:_append_pending_tool_calls]: ../../../agent_eval/src/agent_eval/runner.py
[py:judge_case]: ../../../agent_eval/src/agent_eval/judge.py
[agent-main]: ../../../agent_eval/src/agent_eval/__main__.py
[py:write_report]: ../../../agent_eval/src/agent_eval/baseline.py
[governance]: ../../../.cursor/rules/agent-eval-governance.mdc
[memory-main]: ../../../memory_eval/src/memory_eval/__main__.py
[py:ingest_case]: ../../../memory_eval/src/memory_eval/adapters/memory_adapter.py
[py:ingest_case_database]: ../../../memory_eval/src/memory_eval/harness/runner.py
[py:evaluate_case_database]: ../../../memory_eval/src/memory_eval/harness/runner.py
[py:case_history_source]: ../../../memory_eval/src/memory_eval/adapters/session_history_adapter.py
[py:AnchorRecallJudge.judge]: ../../../memory_eval/src/memory_eval/harness/judge.py
[py:LayerConstrainedAnchorJudge.judge]: ../../../memory_eval/src/memory_eval/harness/judge.py
[memory-report]: ../../../memory_eval/src/memory_eval/harness/baseline.py
[py:EvalWorkspace.save_outcome]: ../../../memory_eval/src/memory_eval/harness/workspace.py
[py:EvalWorkspace.assert_compatible]: ../../../memory_eval/src/memory_eval/harness/workspace.py
[py:EvalWorkspace.is_ingested]: ../../../memory_eval/src/memory_eval/harness/workspace.py
[py:EvalWorkspace.reset_incomplete_case]: ../../../memory_eval/src/memory_eval/harness/workspace.py
[py:run_stability_probe]: ../../../memory_eval/src/memory_eval/harness/stability.py
[py:run_paired_extraction_probe]: ../../../memory_eval/src/memory_eval/harness/paired_extraction.py
[py:build_factorial_corpora]: ../../../memory_eval/src/memory_eval/harness/factorial.py
[benchmark]: ../../../memory_eval/src/memory_eval/retrieval_benchmark/__main__.py
[research]: ../../../scripts/agentic-research-replay/run.py
[cli]: ../../../tools/src/tools/cli/__main__.py
[py:BridgeClient.run]: ../../../tools/src/tools/cli/bridge_client.py
[agent-tests]: ../../../agent_eval/tests/test_runner.py
[py:test_case_level_rejects_assertive_source_attribution_but_allows_uncertainty]: ../../../agent_eval/tests/test_judge.py
[judge-tests]: ../../../agent_eval/tests/test_judge.py
[replay-tests]: ../../../memory_eval/tests/test_replay_workspace.py
[py:test_layer_judge_rejects_recalled_forbidden_old_fact]: ../../../memory_eval/tests/test_anchor_judge.py
[factorial-tests]: ../../../memory_eval/tests/test_factorial.py
[research-tests]: ../../../scripts/agentic-research-replay/test_replay.py
