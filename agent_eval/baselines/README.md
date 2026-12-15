# agent_eval / baselines

值得长期对比的行为评测结果存放在这里。按[行为评测入口](../README.md)确认授权、模型来源、用例清单和成本后，在相应命令中加 `--baseline`。单独传此参数仍会默认选择全部契约。

与[普通报告](../reports/README.md)使用同一套 [JSON 结构](../src/agent_eval/baseline.py)。比较时核对模型、实际选取的样本、用例集摘要和工具配置。C2 受 Tavily 配置影响，可先查 `run.tools`。若 `working_tree_dirty=true`，还需核对当时未提交的改动。

基线随代码归档，提交前核对其中的原文与参数是否适合分享。保留旧基线，避免以临时调试结果覆盖已记录的对照。
