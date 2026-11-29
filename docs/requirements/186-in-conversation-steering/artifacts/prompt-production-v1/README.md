# 186 · 正式入口模型请求复核

五个场景沿用 [v1 样例](../prompt-v1/README.md)的时钟、会话、人格、计算器定义和模型响应。这里创建正式的 `Conversation` 和 `RunInputBuffer`。首条输入和每条插话都走实际 `offer`，执行者负责收件落盘、发布回执、纳入模型输入及结束运行。

- 在第一个可见文本增量处送入纠正，脚本化提供方仍准备继续发送剩余文字。观察实际运行忽略旧尾文，后续请求中保留已输出前缀。
- 在工具工作线程或待审批监听器中送入一条或三条输入，等待全部实际回执，再用持久化存储独立读取已收消息。此时工具结果尚未记录，补充尚未被标记为已纳入。随后计算器正常返回，或由原审批的正式决定准许后计算一次。
- 在工具请求已经发出、尚未交给执行器时送入改变目标的消息。实际工具启动次数为零，结果关联原调用 ID，并记录 `executed=false`、`is_error=true` 和 `superseded_before_dispatch`。
- QQ 样例在同一模型执行中注入已认证入口的等效合成数据。测试覆盖实际模型装配和 surface 变化，QQ 网络收件投递、桌面自身交互及重启恢复另行验证。

比较对象为五组首个请求及其下一次决策，共十个完整的 `LanguageModel.stream(ModelRequest)`。逐项核对消息的角色、顺序、原文、工具 ID、完整工具定义、设置及缓存路由。测试还核对真实用户 UUID 收件顺序和两个纳入检查点。每次运行同时验证归档的 v1 摘要，在本地具备全量候选时还直接比较解析后的结构值。

[结果清单](verification.json)包含此次输入摘要、分场景执行计数、持久检查点，以及测试时的工作树源码锚点。完整 `production.json` 在本机同目录生成。默认执行只做校验，设置 `AF_CAPTURE_OUTPUT` 可将完整请求和本次报告保存到指定目录。Windows 复核命令如下，macOS/Linux 使用对应的 `run.sh`：

```powershell
.\scripts\test\run.ps1 docs/requirements/186-in-conversation-steering/artifacts/prompt-production-v1/verify.py -q
```
