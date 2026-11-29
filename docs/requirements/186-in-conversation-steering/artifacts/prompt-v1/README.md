# 186 · 插话后模型输入候选 v1

2026-11-29 的固定合成样例。五个场景各捕获首个请求及下一次模型决策，两版共二十个请求。每个场景两版的首个请求完全一致。[逐字差异](changes.diff) 和 [SHA-256 清单](checksums.json) 标识本次供确认的内容。

本地同目录的 `baseline.json`、`candidate.json` 包含完整的 `messages`、`tools`、`settings`、`cache_key`。请求是在 `LanguageModel.stream(ModelRequest)` 边界记录的，尚未经过外部供应商的序列化。运行控制回调与内部 trace 独立于模型可见输入。公开仓库保留生成夹具、差异和摘要校验值，完整官方产品 prompt 的渲染保留在本地。

| 场景 | 固定的前序事件 | 候选下一次请求 |
| --- | --- | --- |
| sample | 模型发出“我先把两个数列出来。”时用户插话。基线在原回复写完后另起一次普通发送。 | 在同一 run 中保存用户已看到的前半句，再读“只给我最后的数字。” |
| tool | `calculate` 在工具执行中收到三条补充，真实计算 12 + 7。 | 原调用结果 19 后面是三条独立的 user 消息，顺序与收件一致。 |
| approval | 合成的提案通过实际 `ApprovalBroker` 等待并接收原提案的明确批准，再使用只读计算器执行一次。 | 收到真实结果 19 和审批期间的补充。“批准原操作后，把结果写成一行。”本身不产生批准。 |
| qq | 同一个计算中的桌面会话收到来自 QQ 的补充。 | 加入 user 原文，并使用现有宿主渲染器产生 QQ surface delta。 |
| before_dispatch | 在模型已经给出完整工具调用、执行器尚未派发时收到补充。 | 首先给原 call ID 补“用户补充了新信息，本次工具调用在派发前中止，尚未执行。”的 tool 结果，再加入 user 原文。计算器执行计数为零。 |

版本锚点为 `ea6f362c0898279df2e7b2b3e195f1d024fe09ad`。使用内置 Echo 人格、固定 UTC 时间、独立临时会话和一个真实只读计算器，模型响应均由本地脚本提供。基线使用 `Conversation.stream` 的原有装配。候选的独立 `Candidate` 子类在工具收尾后按序纳入输入，调用同一续轮 builder 与模型发送路径；QQ 场景的当前入口由夹具提供。采样场景固定旧输出在第一段结束，测试目标是之后的模型可见输入。实际中断 transport、并发收件、前端、持久化、QQ 平台投递以及模型行为仍需执行阶段的专项验证。

使用仓库已有测试入口执行 `docs/requirements/186-in-conversation-steering/artifacts/prompt-v1/capture.py`。Windows 入口是 `scripts/test/run.ps1`，macOS/Linux 是 `scripts/test/run.sh`。默认检查已归档的差异及校验和。设置 `AF_CAPTURE_OUTPUT` 为本地输出目录后，可重新生成完整请求文件。后续修改了模型装配的代码，请使用上述基线版本的项目源和本目录夹具重建原对照，再用正式实现复核候选内容。

Windows 已分别用工作树和固定 commit 的独立 Git 归档运行此夹具。归档中加载的 `agent`、`llm_providers`、`memory` 和 `runtime_config` 源码与持续修改的工作树隔离。两次均通过五个场景的断言，所有完整请求和差异的 SHA-256 逐项一致。
