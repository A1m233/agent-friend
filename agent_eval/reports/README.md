# agent_eval / reports

[行为评测入口](../README.md)默认把整批用例的报告写到这里。复核时先看 `run.selection` 和工具配置，再检查逐例输入、调用轨迹、答复与判分。`working_tree_dirty=true` 表示提交号不能完整代表当时的代码。限量运行只能说明实际覆盖的样本。

保留原始 JSON，判分有误时另记人工结论，按[评测治理规则](../../.cursor/rules/agent-eval-governance.mdc)核对归因与复验范围。真实重跑仍须先取得授权。报告可能包含会话原文与工具参数，归档前核对脱敏范围。

要建立[长期对照](../baselines/README.md)，在运行前明确选择 `--baseline`。
