# AF 版本感知与更新说明 — 证据索引

## 用途与范围

- 归属：[需求 187](./requirement.md)，需求和方案已确认，实现、验收和主干交付已完成。
- 采集日期：2026-11-29；Windows 开发环境。证据分为基线代码阅读、候选代码确定性检查、真实模型配合合成工具结果、真实公共 GitHub 读取、真实 frozen doctor 与 Windows 11 隔离安装矩阵；未进行 production 安装。
- 基线代码锚点：`ea6f362c0898279df2e7b2b3e195f1d024fe09ad`。实现与本需求证据位于当前未提交工作树；另保留上一轮已知 `package-release` Skill 与生成 AGENTS 索引修改。构建身份和验证指纹由标准打包报告绑定。
- 分支：`feature/187-version-awareness-and-release-changelog`，从刷新后的 `origin/main` 创建并推送占号。编号来源为本地目录 185、远端主干目录 185、远端 feature 分支 186。

## 当前综合判断

初始代码事实见 E-001～E-008。版本历史已接入安装事务，版本信息仅经只读工具提供。源码门禁、真实模型三个定点观察、真实 GitHub 读取、frozen doctor、16 项隔离安装矩阵及标准 verifier 均通过。不能把模型夹具验证写成真实 production 安装实例的 E2E。用户已接受本轮证据边界并确认交付，main 已合入并推送。

## 证据账本

本地路径均相对仓库根。E-001～E-009 保留为实施前的历史观察，代码描述绑定上述基线 SHA，不代表当前候选仍未实现；E-010 起记录实施授权与候选证据。

| ID | 问题 | 来源与直接观察 | 置信度 / 状态 | 局限 |
| --- | --- | --- | --- | --- |
| E-001 | 当前版本从哪里来 | `frontend/src-tauri/src/install_contract.rs` 的 `BuildIdentity` 与 `validate_active_payload_controlled` 绑定 shell、receipt、payload、profile 和构建 hash；`frontend/src-tauri/src/runtime_services/supervisor.rs` 将校验后的身份传给服务；`runtime_config/src/runtime_config/build_identity.py` 读取身份 | code-supported / confirmed / active | 只证明现有入口与校验，不证明新增查询能力已存在 |
| E-002 | 为什么现有材料不能作为长期历史 | installer helper 的 `begin_transaction` 备份 `active-install.json`，`rollback_transaction` 恢复未提交事务，`commit` 标记提交并删除事务目录；`cleanup` 清理非 active payload | code-supported / confirmed / active | 尚未运行真实失败、回滚或断电场景 |
| E-003 | 旧身份应何时采集 | `scripts/package/windows/nsis-hooks.nsh` 顺序为 verify → activate → cleanup → 可选 retire-source → restore-shortcuts → commit；helper 的 `preinstall` 知道 target 与 migration source | code-supported / confirmed / active | 说明必须在旧 payload 清理前获取事实，不自动授权调整所有安装步骤 |
| E-004 | 事务提交的耐久性边界 | helper 的 `write_state` 当前直接 create/write/sync `state.json`；active receipt 更新使用临时文件加 `atomic_replace`。`committed=true` 之后的清理失败可以留下事务 | code-supported / confirmed / active | 新记录的写入、提交与恢复顺序仍需方案确认及故障注入验证 |
| E-005 | AF 当前可见的入口 | `agent_bridge/src/agent_bridge/assembly.py` 将 product version 用于 first-party Skill 兼容检查；`agent/src/agent/sessions/model_context.py` 的固定 contributor 尚无产品版本；`agent/src/agent/tools/factory.py` 尚无产品版本工具 | code-supported / confirmed / active | 通用网页/文件工具可能间接读取资料，但不构成稳定版本识别协议 |
| E-006 | Guide updater 可复用到什么程度 | `agent/src/agent/skills/first_party_updates/models.py` 固定 Guide 仓库、release sequence、immutable manifest 与资产；同目录 `service.py` 使用无凭据 httpx、ETag 和有界下载，但现有 ReleaseInfo 不含 changelog body | code-supported / confirmed / active | 可以参考 HTTP 边界；不能把 Guide 兼容版本、序号或状态当成本机安装历史 |
| E-007 | 公共版本说明是否能无凭据读取 | [GitHub Releases REST 文档](https://docs.github.com/en/rest/releases/releases#list-releases) 提供公开 release 列表、tag、body、发布状态与分页；公开资源可无认证读取；latest 返回公共发布，不描述某台机器 | external-doc / confirmed / active | 在线文档于本日访问，未固定文档提交；未验证 AF 网络环境与限流 |
| E-008 | 同类 Agent 如何区分版本来源 | [Codex app-server v1 协议](https://github.com/openai/codex/blob/main/codex-rs/app-server-protocol/src/protocol/v1.rs) 明确区分 `ClientInfo.version`、initialize 返回的宿主信息以及历史 `ConversationSummary.cli_version` | external-code / confirmed / active | 访问的是本日 main，未固定上游提交；不证明 Codex Desktop 能查询升级历史，也不外推其闭源实现 |
| E-009 | 初始需求和阶段边界 | 用户确认 187 范围后要求分析具体实现；当时需求已落盘，产品代码与设计文档尚未修改 | user-confirmed / confirmed / superseded | 阶段状态已由 E-010 的后续授权取代，保留历史来源 |
| E-010 | 最终入口与授权 | 用户否决自动上下文携带，授权只读工具方案实现，并分别确认实际导出的工具定义与三例真实模型调用 | user-confirmed / confirmed / active | 取代 E-009 的阶段描述；不扩展为额外模型调用、正式打包发布或 production 安装授权 |
| E-011 | 模型能否查询而不猜测 | artifacts/real-model-results.json 与 run manifest：当前设置选中的 gpt-6-astra/xhigh；三例各执行一次，三个明确工具调用，跨版本来源引用及未知历史回答均通过自动/人工核对 | runtime-observed / confirmed / active | 合成版本与 Release 结果，生产 Conversation 和工具定义；不是成功率估计或安装 E2E |
| E-012 | 真实发布接口是否兼容 | artifacts/public-release-smoke.json：真实无凭据 GitHub read 返回 0.4.1→0.4.2，status=complete，source=live | runtime-observed / confirmed / active | 宿主事实取正式制品 manifest 作为夹具，不代表用户本机实际安装关系 |
| E-013 | 候选源码是否通过受影响门禁 | Windows backend：5138 passed / 6 skipped，lint/format/mypy 通过；frontend：1668 tests 及 lint/typecheck/build 通过；Rust：371+1+9 tests、2 ignored，release check 通过 | test-observed / confirmed / active | 只证明当前候选在本机的源码检查；不能替代 frozen doctor、安装矩阵或其它平台 |
| E-014 | 冻结能力检查是否覆盖新增工具 | scripts/package/capability_smoke/product_info.py 经源码、真实冻结及隔离安装后的 doctor 执行，local_versions/bounded_release_query/cache_restored 全部 true | test-observed / confirmed / active | 网络结果使用离线 fixture；真实公共 HTTP 证据独立见 E-012 |
| E-015 | 安装状态转换与已有行为是否通过 | artifacts/installer-verification.json：16/16 场景通过；标准 installer-smoke-verify exit 0，源码输入与 candidate build/hash 绑定成功；新增历史场景修复与迁移后均保留前版 | runtime-observed / confirmed / active | Windows 11 / installer-smoke 隔离 profile；旧身份为校验后的 0.0.0 夹具，不是旧公开二进制；未覆盖 production 安装或 Windows 10 |
| E-016 | 并发依赖变化如何处理 | 首次矩阵入口检测共享 Guide HEAD 前移，在安装 mutation 前拒绝；本任务创建独立 detached r133 checkout，以原 commit 和同一 candidate 完成矩阵与 verifier | runtime-observed / confirmed / active | 未回退共享工作区，未改产品代码或绕过指纹校验；保留独立 checkout 供复验 |
| E-017 | 最新主干集成是否影响交付 | ccfeb2e3 合入 99c4812b；backend 5181 passed / 6 skipped、lint/typecheck 通过；安装器和新增查询模块相对已验实现 14d528fe 无内容变化，adapter doctor 通过 | test-observed / confirmed / active | 原安装报告绑定原验证候选；未因合并生成新包或追加真实模型调用 |
| E-018 | 交付是否已到远端 | 产品 main 的合并提交 8ea111c06e1d4191fad6a4e20838be144153b7ca 已推送并精确回读；Guide r135 的 commit/immutable/asset digest 经标准发布入口核验 | remote-observed / confirmed / active | Guide 下界按用户确认设为 0.4.3；产品仍为 0.4.2，未构建或发布新的产品安装包 |

## 未决问题

- 真实安装实例上的对话和 Windows 10 尚无证据；本次三个获授权模型案例仅使用合成版本及 Release 结果，不扩大为额外付费调用。
- 用户已在获知证据边界后要求合入并推送，并确认 Guide 从 0.4.3 起适用；Guide r135 与产品 main 均已完成远端交付。

## 决策影响

- E-001、E-005 支持复用宿主身份；E-010 明确事实只经只读工具查询，不接入系统提示词或 SessionModelContext。
- E-002～E-004 约束历史写入必须与成功提交及恢复语义一致，不能仅在应用启动时比较上次启动版本。
- E-006～E-008 支持分开维护安装事实与公共发布资料，不把 Guide 或旧会话版本当作当前事实。
- 新证据若改变已确认需求范围，回到需求确认；源码、模型、公共 HTTP 与安装证据分别表述，不互相冒充。

## Artifact 映射与对账

- `artifacts/product-info-tool-candidate.json` 与 `product-info-tool-verified.json`：已确认文本和正式 ToolRegistry 导出逐字段一致。
- `artifacts/eval-cases/c19-product-version.yaml`、`real-model-run-manifest.json` 与 `real-model-results.json`：三例真实模型的固定输入、调用授权、完成状态和脱敏结果；原始报告 SHA 保留用于对账，私有连接信息不入库。
- `artifacts/public-release-smoke.json`：真实公共 Release 读取结果，明确两端安装身份来自制品夹具。
- `artifacts/installer-verification.json`：原始 build/smoke 报告 hash、精确候选及安装器 SHA、package input、Guide pin、16 项结果与 verifier 状态。
- 确定性检查、打包入口、原始报告路径与各 AC 对应证据见 `progress.md`；实现已合入并推送，完成状态更新仅涉及文档。
