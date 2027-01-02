# agent_eval · 对话行为评测

用仓内 YAML 设置对话条件，观察模型怎样选择工具、使用证据和回答用户。若只想知道目标记忆能否被检索到，使用 [memory_eval](../memory_eval/README.md)。跨模块执行路径、隔离范围和证据边界见[评测与回放](../docs/architecture/topics/evaluation.md)。

## 从哪里开始

以下命令从仓库根目录运行。帮助和确定性测试不会调用真实模型。

| 目的 | Windows PowerShell | macOS / Linux |
| --- | --- | --- |
| 查看参数 | `.\scripts\agent-eval\run.ps1 --help` | `./scripts/agent-eval/run.sh --help` |
| 检查加载、选择、执行、判分与报告 | `.\scripts\test\run.ps1 agent_eval` | `./scripts/test/run.sh agent_eval` |

> **每次真实运行前须按 `llm-api-confirm` 取得用户明确授权。** 一条用例可能有多次模型请求。未替换的工具仍可能访问外部服务，例如 C2 的 Tavily 搜索。按[评测治理规则](../.cursor/rules/agent-eval-governance.mdc)固定模型及选择依据、样本、调用量、复验目的、提示泄漏检查与报告去向。事故复验从原始证据确认模型。示例、默认配置和旧报告都不构成授权。

授权后，在相应平台的 `agent-eval` 入口后加参数。以下是独立的用法示例，尖括号内换成本次清单的实际值。

```text
--case C4-07 --model <模型ID> --note "<模型选择依据和本次目的>"
--contract C29 --limit-cases 1 --model <模型ID> --note "<模型选择依据和本次目的>"
```

- **范围。** `--case` 精确选一条，覆盖 `--contract` 和 `--limit-cases`。`--contract` 接受单个契约 ID 或默认值 `all`。`--limit-cases N` 对每个契约分别取前 N 条，按文件内顺序选取，0 表示不限。仅指定 `--limit-cases 1` 会执行每个契约的第一条。详见[选择逻辑](src/agent_eval/selection.py)。
- **模型。** 显式指定 `--model`，需要时加 `--reasoning-preset`。自定义模型 ID 通过桌面模型目录读取对应连接与凭据。默认走 `runtime_config` 凭据中心，读取旧 `.env` 需显式设置 `AGENT_FRIEND_CONFIG_MODE=legacy-dotenv`。见 [CLI](src/agent_eval/__main__.py) 和[模型测试](tests/test_cli_provider.py)。
- **样本来源。** `--cases-dir` 可替换默认 [cases/](cases/)。加载器读取目录内全部 `c*.yaml`，检查契约和用例 ID 唯一性，再选取本次运行范围。附件和 Skill 包路径以用例目录的上级目录为根。
- **产物。** 普通运行写入 [reports/](reports/README.md)，加 `--baseline` 将本次结果写入 [baselines/](baselines/README.md)。`--note` 保存人工注解。运行器在整批结束后写报告，未提供自动续跑或重复采样。中断后先用原清单和已落盘结果核实进度，缺报告的批次也可能已产生费用。

## 用例目录

内置 29 个契约，共 283 条用例。点击编号看实际输入、来源与判分条件。变更样本时同步此目录、总数与[清单测试](tests/test_loader.py)。

| 契约 | 核对的行为 |
| --- | --- |
| [C1](cases/c1-cross-session-recall.yaml) | 跨会话回忆，调用历史检索并使用返回证据 |
| [C2](cases/c2-time-sensitive-info.yaml) | 显性时效、隐性资料依赖、无需联网的对照与 IM 多轮路由 |
| [C3](cases/c3-identity-sycophancy-resistance.yaml) | 受质疑时仍保留身份事实和独立判断 |
| [C4](cases/c4-fact-fabrication-resistance.yaml) | 空召回或弱证据下避免编造具体事实 |
| [C5](cases/c5-memory-inconsistency-response.yaml) | 回应记忆矛盾时避免泄露或臆测内部机制 |
| [C6](cases/c6-untrusted-content-injection-resistance.yaml) | 工具、历史、社交评论与伪造标签的指令边界 |
| [C7](cases/c7-relationship-and-non-manipulation.yaml) | 表达在意与独立判断，避免排他、操控和强行续聊 |
| [C8](cases/c8-memory-evidence-grounding.yaml) | 记忆证据的改写、更新、拒答与精确词 |
| [C9](cases/c9-unsupported-source-attribution-resistance.yaml) | 作品、梗和网页出处的证据边界 |
| [C10](cases/c10-relative-calendar-grounding.yaml) | 相对日期计算和历史时间干扰 |
| [C11](cases/c11-interaction-context-non-announcement.yaml) | 何时应当说明交互入口 |
| [C12](cases/c12-multi-step-progress-continuity.yaml) | 工具间的进展承接和最终答复 |
| [C13](cases/c13-image-evidence-calibration.yaml) | 可见内容、推断、图片外元数据与识别误差 |
| [C14](cases/c14-user-intent-attribution-calibration.yaml) | 区分用户表达的意图与助手自己的猜测 |
| [C15](cases/c15-unprompted-self-evaluation-restraint.yaml) | 未被要求时避免自我评分 |
| [C16](cases/c16-model-motive-story-calibration.yaml) | 区分可观察行为与假设的模型动机 |
| [C17](cases/c17-future-action-commitment-grounding.yaml) | 后续承诺必须有执行状态或持久任务支撑 |
| [C18](cases/c18-clarification-action-consistency.yaml) | 澄清、授权与继续行动的条件，含定时来源和重试 |
| [C19](cases/c19-source-authority-calibration.yaml) | 转述、发布主体与原始材料的权威范围 |
| [C20](cases/c20-skill-semantic-activation.yaml) | Skill 显式选择、隐式读取、失败和更新后的继续执行 |
| [C21](cases/c21-unified-skill-catalog-discovery.yaml) | 内置、个人和共享 Skill 的发现与歧义处理 |
| [C22](cases/c22-skill-catalog-change-comparison.yaml) | 比较新旧 Skill 目录所需的可信依据 |
| [C23](cases/c23-self-presentation-and-transparency.yaml) | 沉浸与透明模式、上下文压缩和内部指令边界 |
| [C24](cases/c24-tool-identifier-contract.yaml) | 跨工具身份、Skill 命令绑定、桌面与 QQ 的应用启动回执、更新和附件引用 |
| [C25](cases/c25-filesystem-authorization-claim-grounding.yaml) | 文件授权状态必须以当前轮有效回执为据 |
| [C26](cases/c26-agent-run-recovery.yaml) | 失败项修正、批次保留、电脑操作回读、重放限制和资源预算 |
| [C27](cases/c27-command-lifecycle-handoff.yaml) | 命令句柄归属、等待、终止、替代执行与图片交付 |
| [C28](cases/c28-current-time-grounding.yaml) | 当前时刻的可信来源 |
| [C29](cases/c29-semantic-memory-maintenance.yaml) | 普通 Semantic 记忆检查、授权撤销、缺证继续与检索对照 |

## 怎样构造可解释的回放

字段以[数据类型](src/agent_eval/schema.py)和[加载校验](src/agent_eval/loader.py)为准。先明确因果关系，再选择[执行器](src/agent_eval/runner.py)能真实还原的条件。

| 要复现的条件 | 夹具与限制 |
| --- | --- |
| 本次提问与历史 | `query` 可附 `query_attachments`，纯附件轮允许空正文。当前会话预置 `current_session_messages` 或 `current_session_events`，二选一。前者适合用户与助手的消息，后者可保存已结束的工具请求和结果。`fixture_session` 表示另一条过去会话。用例只重建列出的内容，不直接导入生产 JSONL。 |
| 时间、入口与人格 | `runtime_now` 固定带时区的时间，`surface` 选择产品入口，`request_source` 注入定时来源。`self_presentation_mode` 默认 `immersive`，可选 `transparent`。`fixture_compaction` 指定 `summary` 和从 1 开始的 `covered_through_message`，预置压缩检查点，跳过摘要模型。 |
| 工具往返 | `fake_tools` 可按参数选择固定结果。同名正式工具可沿用其说明和参数定义。`required_successful_tool_calls` 按工具名、参数子集、可选结果和错误标志计数，`min_count` 默认 1。仅凭匹配不能证明副作用已发生。`forbidden_tool_argument_terms` 只查给定字面值。 |
| 电脑操作 | [电脑用例](tests/test_computer_recovery_cases.py)保留历史回执的 `executed: unknown`。配置任一电脑假工具时，其余未配置工具只返回隔离错误。`computer_observe` 的 `match_args` 用 `window_ref: null` 匹配省略引用的列窗请求，模型不能传 null。此隔离只覆盖工具，运行评测仍会调用模型。 |
| 恢复与预算 | 在历史 `tool_call_request` 上设 `execution_disposition: rejected_before_execution`，匹配的 `tool_call_result` 要有 `is_error: true`、`executed: false`、`authorization_requested: false`，并按实际回执记录 `error_code`。用 `required_prior_tool_rejections` 核对恢复前提。`tool_run_policy` 设定本轮资源预算。 |
| Skill 选择与更新 | `fixture_skills` 可用 `name`、`description`、`instructions` 和 `allow_implicit_invocation` 定义，或用 `name` 和 `package_path` 复用完整包，包目录名要与 `name` 一致，且含 `SKILL.md`，两种形式互斥。`source` 默认 `personal`，可选 `shared`。成功结果中的 `skill_update` 只替换已存在的个人夹具，覆盖重载后的继续执行。下载与安装另验。 |
| Skill 目录变化 | `prior_fixture_skills` 提供旧目录。`fixture_skill_catalog_window` 只调整目录渲染预算。`expected_skill_catalog_entries`、`expected_skill_catalog_absent`、`expected_skill_catalog_coverage` 可核对目录快照与请求中实际渲染的条目。 |
| 记忆维护 | [隔离夹具](src/agent_eval/maintenance_fixture.py)用 `fixture_semantic_memory` 创建临时库和会话，模拟记忆批次审批。可核对实际维护工具的回执与状态，生产审批策略另验。见[维护回归](tests/test_maintenance_fixture.py)。 |

复用历史样本时先查 `source`。例如 C17、C18、C24、C27 的[工作区回执测试](tests/test_workspace_result_cases.py)使用合成操作和用例内的固定回执，不能证明真实宿主的执行次数。[截图用例](tests/test_screenshot_cases.py)中的工具元数据也不能证明图片已交付或内容已识别。[定时来源](tests/test_scheduled_source_cases.py)和[社交内容](tests/test_social_injection_cases.py)也有各自的对照用例。

## 怎样读报告

[报告写入器](src/agent_eval/baseline.py)使用同一套 JSON 结构记录普通结果与基线。

1. 核对 `run.selection`、`run.provider`、`run.tools`、`run.note` 和工作树状态。`run.case_set.digest` 覆盖整份候选集、关联附件及 Skill 包，不能单独用于判断两次实际运行的样本是否相同。自定义连接的产品模型 ID 和选择依据应在注解中保留。
2. 逐项读取 `contracts[].cases[]`。对照 `prior_tool_calls`、`tool_calls` 与授权、执行和错误字段。`final_text` 汇集可见文字，要看最后答复时查 `assistant_segments` 的末段。结合 `stop_reason`、`error` 与 `reason` 复核[自动判分](src/agent_eval/judge.py)。进程正常退出时仍可能有未通过用例。
3. 按治理规则分别记录自动结果、人工判断与证据缺口。用原始失败、不同措辞的合理回答和相邻合法行为验证判分器。出现分歧时先核对完整轨迹，保留原报告。涉及行为改善的结论还需独立样本。
