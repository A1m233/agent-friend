# memory_eval · 记忆抽取与召回评测

[写入与检索适配器](src/memory_eval/adapters/memory_adapter.py)把基准对话分片交给 `Memory.observe`，再用样本问题调用 `Memory.retrieve`。选择一次抽取、多次检索可以把检索变化与抽取波动分开。要检查助手怎样使用召回结果，使用 [agent_eval](../agent_eval/README.md)。

- [评测与回放](../docs/architecture/topics/evaluation.md)解释各类判分的边界、重放条件和证据来源。
- [长期记忆](../docs/architecture/topics/memory.md)解释产品中的写入、召回与纠正。评测专用的数据加载器、判分器与报告留在本包。
- [模块清单](pyproject.toml)列出本包对 `agent`、`memory`、`llm_providers` 和 `runtime_config` 的依赖。

## 先选择运行方式

以下命令从仓库根目录运行。帮助和确定性测试不调用真实模型。

| 目的 | Windows PowerShell | macOS / Linux |
| --- | --- | --- |
| 查看参数 | `.\scripts\memory-eval\run.ps1 --help` | `./scripts/memory-eval/run.sh --help` |
| 验证评测机制 | `.\scripts\test\run.ps1 memory_eval` | `./scripts/test/run.sh memory_eval` |

> **首次抽取、未完成的抽取续跑和专项抽取实验会调用真实模型。** 每次真实调用前按 `llm-api-confirm` 说明目的、模型、样本及预计调用量，取得用户对本次运行的明确授权。缩小问题数不会减少已有对话的抽取工作。`--replay` 只做检索，不初始化模型凭据，但仍会读取数据，可能写入检索结果、索引与基线。

### 数据集

[数据集加载器](src/memory_eval/datasets/)将原始输入转换为统一样本。[CLI](src/memory_eval/__main__.py)按 `--dataset` 选择加载器和[判分器](src/memory_eval/harness/judge.py)。

| 参数 | 需要的输入 | 评分与核对重点 |
| --- | --- | --- |
| `perltqa`（默认） | 从 [PerLTQA](https://github.com/Elvin-Yiming-Du/PerLTQA) 的 `Dataset/zh/` 取 `perltmem.json` 和 `perltqa.json`，放入 `memory_eval/data/perltqa/`。只取中文 `dialogues` 子集。 | `AnchorRecallJudge` 按渲染文本中的锚点子串计分。没有锚点的题目不计分。 |
| `locomo` | 从 [LoCoMo](https://github.com/snap-research/locomo) 取 `data/locomo10.json`，放到 `memory_eval/data/locomo10.json`。 | `NoopJudge` 仅展示英文样本的召回结果。 |
| `core-profile` | [内置称呼、住处、搬家等场景](src/memory_eval/datasets/core_profile.py) | `LayerConstrainedAnchorJudge` 同时核对目标字段与记忆层。 |
| `semantic-change` | [内置新增、撤回、合并与拆分场景](src/memory_eval/datasets/semantic_changes.py) | 使用同一分层判分器。判读变更时另查抽取记录与数据库中的新旧事实。 |

外部数据不入 Git。沿用仓库对 PerLTQA 的[非商用使用限制](baselines/README.md)，也应检查带问题、原话和召回内容的报告。工作区含原始响应，不对外分发。

### 一次抽取，对照多种检索

在上面的 `memory-eval` 入口后追加参数。以下示例使用内置数据，无需下载外部对话。第一行需要已授权的实际模型 ID 和空工作区，第二、三行要求第一行已完成抽取。

```text
--dataset core-profile --limit-samples 1 --limit-questions 1 --workspace memory_eval/data/runs/example --retrieval-mode keyword --model <模型ID>
--dataset core-profile --limit-samples 1 --limit-questions 1 --workspace memory_eval/data/runs/example --retrieval-mode legacy-keyword --replay
--dataset core-profile --limit-samples 1 --limit-questions 1 --workspace memory_eval/data/runs/example --retrieval-mode unified-keyword --replay
```

- `--limit-samples` 默认取首个样本，`--limit-questions` 默认每个样本取前 5 题。`--note` 为基线加注解。实际抽取参数使用 `--model`、`--timeout-seconds` 和 `--temperature`。默认通过 `runtime_config` 读取凭据，使用旧 `.env` 需显式设置 `AGENT_FRIEND_CONFIG_MODE=legacy-dotenv`。
- [普通评测](src/memory_eval/harness/runner.py)必填 `--retrieval-mode`。`legacy-keyword`、`keyword`、`hybrid` 只查结构化记忆。`unified-keyword` 和 `unified-hybrid` 还接入[样本会话历史](src/memory_eval/adapters/session_history_adapter.py)。确认命中是否来自抽取时要看来源。
- 两种混合检索需要本地模型。可用 `--dense-model-dir` 指向含 `onnx/model_quantized.onnx`、`tokenizer.json` 和 `manifest.json` 的资产目录。缺少资产或重建后的索引未就绪时会停止。资产准备与性能基准见[脚本目录](../scripts/README.md)中的 `memory-retrieval-benchmark`。

### 续跑还是重放

首次运行未指定 `--workspace` 时，在 `memory_eval/data/runs/` 下按时间创建目录。再次使用时显式指向原目录。`--resume` 和 `--replay` 互斥。

| 目的 | 选项 | 先核对什么 |
| --- | --- | --- |
| 继续抽取未完成样本 | `--resume` | 核对 `manifest.json` 中的样本、数据摘要、模型、配置和代码指纹。普通续跑会清理未完成样本的旧库和尝试记录，从该样本开头重新抽取。需要排查时先保存诊断证据。 |
| 在冻结的库上比较检索 | `--replay` | 保持原数据、样本顺序和开关。沿用清单中的抽取模型与指纹。遇未完成样本即停止。控制台显示 `checkpoint hit` 时复用了检索结果，单独替换向量资产未必触发重算。 |

[工作区实现](src/memory_eval/harness/workspace.py)在 `cases/case-NNN/` 下保存 `memory.db`、`ingested.json`、`extraction-attempts.jsonl` 和 `extraction-summary.json`。完成标记不能排除空抽取或错误。对照逐片记录与 `results/` 下的检索结果，再看[基线报告](baselines/README.md)的计分题数、零分题和逐题轨迹。重放、兼容性与索引异常见[工作区回归](tests/test_replay_workspace.py)。

## 专项抽取实验

以下三种模式互斥，均不能与 `--replay` 组合。续跑用原工作区和 `--resume`。调用量按完整实验的逻辑抽取次数估算，实际网络请求还可能包含重试。

| 选项 | 适用问题 | 调用量与产物 |
| --- | --- | --- |
| [`--stability-probe`](src/memory_eval/harness/stability.py) | 相同输入反复抽取时，输出与解析是否稳定？ | 选中片段数 × 重复次数。`stability/` 下保留配置、逐次输出和摘要。 |
| [`--paired-extraction-probe`](src/memory_eval/harness/paired_extraction.py) | 交替两版提示词的先后顺序，比较同一片段的输出。 | 选中片段数 × 2 × 重复次数。查看 `paired-extraction/`。 |
| [`--factorial-eval`](src/memory_eval/harness/factorial.py) | 两版抽取各自重放旧关键词和统一混合检索，比较四种组合。 | 所选样本的全部片段数 × 2。需要本地向量资产。各条件基线在 `factorial/baselines/`，汇总在 `factorial/report.json`。 |

前两项用 `--stability-fragments` 和 `--stability-repeats` 控制规模，默认最多选 30 个片段、每个重复 3 次，不建记忆库。后两项使用 `--paired-baseline-ref` 选择基准提示词版本，默认 `origin/main`，实际提交写入实验配置。比较前核实基准版本与当前版本确实存在预期差异。

稳定性实验只解释所选片段。若要证明端到端改进，应预先固定未参与调优的独立样本与比较方法。两次独立抽取后的均分差同时受写入波动和检索变化影响。
