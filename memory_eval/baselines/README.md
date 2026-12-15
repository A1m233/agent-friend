# memory_eval / baselines

本目录归档[普通记忆评测](../README.md)生成的基线。专项抽取实验的输出在各自工作区。普通运行即使使用 `--replay` 也会在成功结束后写入新基线，启动前核对输入和授权范围。

[写入器](../src/memory_eval/harness/baseline.py)按运行开始时间和 Git 短提交号命名，例如 `2026-06-11T07-36-01-c8735f0.json`。时间精度为秒，无法取得提交号时用 `nogit`。同一提交同秒启动的运行可能写入同一路径，对照实验要核实每次输出路径与内容。保留旧文件，避免手改机器输出。

## 先看 schema_version

| 版本 | 能从文件中核对什么 |
| --- | --- |
| 1 | [早期归档](2026-06-11T07-36-01-c8735f0.json)含题目、锚点、分数与召回数量，缺少完整召回内容，无法从计数还原正文。 |
| 2 | 引入 `question_id`、标准答案和完整召回条目。记录数据文件摘要、模型配置、工作树状态与注解。 |
| 3 | 在上述内容上增加 `run.retrieval` 与逐题 `trace`。部分轨迹和索引状态可以为空。 |

当前输出以[基线结构测试](../tests/test_baseline.py)和写入器为准。读取旧文件时保留缺失信息，不能用本机当前配置补推历史条件。

## 如何比较两份报告

1. **运行条件。** 对照 `run.dataset_files` 的摘要、`dataset`、`limit_samples`、`limit_questions` 和 `provider`。`working_tree_dirty=true` 时，`git_commit` 无法完整表示运行时代码。另看 `note` 确认比较目的。
2. **检索条件。** 对照 `run.retrieval` 的 `mode`、`workspace`、`code_fingerprint` 和 `case_index_states`。比较检索策略时，核实两次是否复用同一份抽取产物。工作区路径本身无法证明库内容相同。
3. **计分范围。** `macro.n_questions_total` 为总题数，`n_questions_scored` 只计有分数的题。`score_mean` 是后者的算术平均，没有可计分题目时为 `null`。`n_questions_zero` 只计确实得零分的题。
4. **逐题差异。** 样本和题序一致时，按 `per_question[].question_id`（`<sample_id>#q<从 0 开始的题序>`）对齐。核对问题、标准答案、锚点与 `recalled` 的层和来源。结合 `score`、`detail`、可用的 `trace` 和[判分器](../src/memory_eval/harness/judge.py)区分候选缺失、筛选损失和字面匹配偏差。

## 数据使用范围

基线随代码归档。报告可能包含题目、答案、锚点、召回原文和本机路径，归档前检查内容和数据使用范围。原始数据文件和工作区不随基线提交。

[PerLTQA](https://github.com/Elvin-Yiming-Du/PerLTQA) 的 `Dataset/zh/` 片段按 [CC BY-NC 4.0](https://creativecommons.org/licenses/by-nc/4.0/) 保留来源和许可说明。仓库仅将这些数据用于非商用研究，不将相关基线用于商用模型训练或商用产品评测。扩大样本或分发范围前重新核对许可和引用范围。
