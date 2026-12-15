# tools

这里是 Python 工作区中的[开发工具包](pyproject.toml)。查找模型能调用的产品工具，请从 [Agent 工具注册](../agent/src/agent/tools/factory.py)和[工具与审批](../docs/architecture/topics/tools-approvals.md)进入。环境初始化、测试、构建等仓库操作统一从 [scripts](../scripts/README.md) 进入。

## 调试对话

在仓库根目录运行 `./scripts/cli/run.sh`（macOS、Linux）或 `.\scripts\cli\run.ps1`（Windows）。[CLI 入口](src/tools/cli/__main__.py)会读取 `.env`。未指定 Bridge 时在当前进程中装配对话，传入 `--bridge URL` 或设置 `AGENT_BRIDGE_URL` 时使用 [Bridge 客户端](src/tools/cli/bridge_client.py)。

输入消息可能写入用户数据并触发真实模型请求。两种模式的配置和验证范围见[开发运行环境](../docs/architecture/topics/development.md)。批量检查行为契约、记忆抽取和检索请看[评测与回放](../docs/architecture/topics/evaluation.md)。

## 其他入口

- [pokemon 实验](src/tools/pokemon/__main__.py)由 `scripts/pokemon/` 调用，相关操作、实例约束和授权范围见[脚本索引](../scripts/README.md)。
- [tests](tests/) 包含实验测试，也覆盖开发实例归属、前台日志和展示快照。
