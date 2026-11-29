# AF 版本感知与更新说明 — 进度

## 总体状态

COMPLETED

实现、验证与用户验收完成，已通过合并提交 8ea111c06e1d4191fad6a4e20838be144153b7ca 合入主干并确认远端包含。未覆盖 production 安装。

## 任务列表

- [x] 需求与技术方案确认，记录只读工具约束及实施授权。
- [x] 安装事务版本快照、成功提交、同版本继承及恢复。
- [x] 已验证运行身份与后端版本快照接线。
- [x] 产品信息查询、Release 区间读取与缓存。
- [x] 工具候选实际导出、用户确认及正式装配。
- [x] 确定性回归、影响检查与冻结/安装矩阵验证。
- [x] 用户授权的三个真实模型案例，各执行一次并复核 transcript。
- [x] 用户确认按本轮验证结果合入并推送；真实 production 安装实例对话与 Windows 10 仍标为未执行。
- [x] 同步最新主干、复核并发布公开 Guide r135、完成合入与推送。

## AC 验证

需求文档为验收标准唯一正文；下列证据供用户验收，未执行项不计为通过。

| AC | 已有证据 | 剩余边界 |
| --- | --- | --- |
| AC-1 | runtime 身份解析、正式工具装配单测；C19-187-01 正确查询当前版本；frozen doctor 与安装后 runtime smoke 通过 | 未做 production 安装实例对话 |
| AC-2 | 旧 receipt 升级、历史绑定、跳版本与 committed journal 恢复单测；真实候选 installer 消费旧身份夹具并完成升级、修复和迁移 | 前版为经过完整性校验的 0.0.0 身份夹具，不是历史公开二进制执行 |
| AC-3 | Release 语义版本范围、分页与未来版本过滤单测；C19-187-02 正确汇总两条夹具 Release 并引用来源；真实 GitHub 读取 0.4.1→0.4.2 通过 | 模型案例使用合成工具结果，不代表真实安装历史 |
| AC-4 | 同版本继承、未提交回滚、提交后历史落盘失败重试单测；隔离中断重试、失败回滚、同版本修复及迁移场景通过 | Windows 11 隔离 profile；未进行真实断电试验 |
| AC-5 | 首次安装、未知/损坏历史、身份不匹配、开发与非公开构建单测；C19-187-03 拒绝用旧聊天替代未知历史；安装矩阵实际 receipt 首装及迁移断言通过 | 未新增 macOS/Linux 安装历史支持 |
| AC-6 | 网络失败、缓存、缺正文、分页不完整、体积/超时和并发边界单测 | 未额外调用模型观察每一种异常措辞 |
| AC-7 | 三个真实模型案例均主动调用正确工具，无需目录/版本/GitHub 凭据 | 三例定点观察，不是可靠性统计或完整安装 E2E |
| AC-8 | Windows backend/frontend/rust、frozen doctor、16 项隔离矩阵及标准 verifier 全部通过；真实模型与 fake/fixture 边界分别记录；用户确认本轮验收 | Windows 10、production 实例对话未执行 |

## 实现日志

| 日期 | 完成内容 | 验证或备注 |
| --- | --- | --- |
| 2026-11-29 | 用户授权实现，仅通过只读工具暴露版本信息；建立设计与进度 | 基线 ea6f362c0898279df2e7b2b3e195f1d024fe09ad，Windows；保留上一轮已知的发布 Skill 与 AGENTS 修改 |
| 2026-11-29 | 用户确认具体工具定义；正式 ToolRegistry 导出与候选逐字段一致 | artifacts/product-info-tool-candidate.json 与 product-info-tool-verified.json；未修改提示词或 SessionModelContext |
| 2026-11-29 | 完成本地版本、Release 与缓存；定向测试 70 passed | 首轮修正测试类型标注和 Rust fixture 能力标签；不放宽生产校验 |
| 2026-11-29 | Windows frontend 检查通过：1668 tests、lint/typecheck/build；Rust 检查通过：371+1+9 tests，2 ignored，release check | 新增安装场景尚待真实矩阵 |
| 2026-11-29 | 按用户独立授权执行 gpt-6-astra/xhigh 三个模型案例，各一次；自动判定及 transcript 复核均通过 | 真实模型、生产 Conversation 与工具定义、合成工具结果；不冒充真实安装实例 E2E；详见 artifacts/real-model-results.json |
| 2026-11-29 | 真实 GitHub read 成功返回 0.4.1→0.4.2 的完整公开说明范围 | 两端身份来自本机正式制品 manifest 夹具；不表示 production 安装版本；artifacts/public-release-smoke.json |
| 2026-11-29 | package-baseline 只读复核：Guide r133 / 2682498f1c16542a7b4dc46f68816f9611326bdc，immutable、clean、verify 通过 | 当前新增能力将来需补 using-agent-friend/data-and-privacy 的版本查询与缓存说明；本次不发布 Guide，安装验证复用已发布兼容基线 |
| 2026-11-29 | Windows backend 完整阶段通过：lint/format、mypy 1006 files、pytest 5138 passed / 6 skipped | 测试退出码 0；既有 HTTPX/LiteLLM/bilibili 清理警告不作新增能力通过证据 |
| 2026-11-29 | 源码离线 product_info capability smoke 通过；启动标准 installer-smoke-build | 同一 Guide pin；标准入口按需回收 4 个空闲受管缓存后空间准入通过，未操作 production 安装 |
| 2026-11-29 | frozen doctor 全部通过，包含 product_info 的 local_versions / bounded_release_query / cache_restored；frozen services smoke 通过 | 验证候选 20261129T054932Z-ea6f362c0898-80be27fb，0.4.2 / local-test / installer-smoke；安装器压缩仍在进行，尚无矩阵通过结论 |
| 2026-11-29 | installer-smoke-build 成功，候选 installer SHA 42bc86b11f78ef8135c6bb79cbe9a06a97ea5cbb7d54ce537ce2067f57ada953 | packageInputSha256=66efcf2a7e38f2938570dd65f4f6c98673bfe5cc0d5dc00581fcada5d6707e19；未发布远端 |
| 2026-11-29 | 首次矩阵入口在安装前因共享 Guide HEAD 并发前移而 fail closed；建立本任务独立 detached checkout 后按同一 commit 重试 | 保留共享 checkout 现状；本任务改用 maintenance/agent-friend-guide-187-r133，仍固定 2682498f1c16542a7b4dc46f68816f9611326bdc，不更换候选或放宽门禁 |
| 2026-11-29 | Windows 11 隔离安装矩阵 16/16 passed；installer-smoke-verify exit 0，报告与 candidate build/hash、当前 package input 匹配 | 新增历史场景 previous=0.0.0 / current=0.4.2，repairPreserved=true、migrationPreserved=true；artifacts/installer-verification.json 记录原报告 hash、场景及验证边界 |
| 2026-11-29 | 标准入口清理隔离安装和候选构建中间目录；最终工作树无 Guide baseline overlay，git diff --check 通过 | 验证制品和报告保留；独立 r133 checkout 保留供后续证据复验；未改用户 production 安装 |
| 2026-11-29 | 用户明确要求合入主干并推送，接受本轮验证结果及已说明边界 | 进入 merge-main-and-push 流程，公开 Guide 按规则复核；不因此新打产品安装包 |
| 2026-11-29 | 已提交 Release changelog 规则 af8e72fe 与产品实现 14d528fe，并以 ccfeb2e3 合入已刷新主干 99c4812b | 仅生成文件 AGENTS.md 冲突，保留双方源规则后通过 adapter sync/doctor 重新生成；产品代码无冲突 |
| 2026-11-29 | 集成后 backend 完整阶段通过：lint/format、mypy 1021 files、pytest 5181 passed / 6 skipped，exit 0 | 本次 frontend 业务代码与 origin/main 相同，沿用可信主干；Rust、安装行为输入及新增查询代码与已验 14d528fe 内容相同，复用已有验证，不因 Git 合并重新打包。原安装报告仍绑定原候选与原指纹，不声称是新包验证 |
| 2026-11-29 | 公开 Guide 增补使用方式、历史未知/缓存限制及数据外发边界；validator、verify 和 diff check 通过，形成本地提交 00831b1b790fc4523b7a2a98a2ecca76d4aee117 | 来源锚点 ccfeb2e3；尚未推送或发布。已发布 0.4.2 不具备新能力，首个正式支持版本待用户确认；只用于指南兼容下界，不修改产品版本或构建安装包 |
| 2026-11-29 | 用户确认指南兼容下界 0.4.3；Guide 提交 00831b1b 已推送并发布 [r135](https://github.com/A1m233/agent-friend-guide/releases/tag/agent-friend-guide-r135) | 兼容范围 [0.4.3, 0.5.0)，immutable=true；ZIP SHA e646d36934248f4c0eddf309a990726625c7a0780bcbf5c51c31144cdb6d2f72，snapshot SHA d36b251cec218e6245e6dc26dd7ceeec2bd08fcaebc259126e700e70b40092ea；未同步 builtin、未修改产品版本、未重新打包 |
| 2026-11-29 | 以 [8ea111c0](https://github.com/A1m233/agent-friend/commit/8ea111c06e1d4191fad6a4e20838be144153b7ca) 合入 main 并推送；远端 main 精确回读一致，feature 分支同步至 d01f8b07 | 合入树与已验 feature 内容一致；随后仅更新完成状态记录，不变更产品代码或验证输入 |

## 验证入口与证据定位

- `scripts/test/run.ps1 agent/tests/test_product_info.py runtime_config/tests/test_product_info.py agent/tests/test_tool_factory.py scripts/package/test_installer_smoke.py scripts/package/test_install_contract.py -q`：70 passed。
- `scripts/check/run.ps1 --stage backend`、`--stage frontend`、`--stage rust`：分别执行，结果见上表。仅文档证据更新发生在这些检查之后，未重复执行相同代码检查。
- 三例真实模型命令、模型身份及边界见 `artifacts/real-model-run-manifest.json`，逐例输出见 `real-model-results.json`；没有额外真实模型调用。
- 打包顺序为 `scripts/package/run.ps1 installer-smoke-build` → `installer-smoke` → `installer-smoke-verify`，均固定 Guide commit `2682498f1c16542a7b4dc46f68816f9611326bdc`。后两步使用独立 r133 checkout，保持相同内容输入。
- build report：`C:/Users/chens/AppData/Local/agent-friend/packaging/work/4aa1f81a6164/10e6d74eed4b/installer-smoke-reports/build-20261129T054932Z-ea6f362c0898-80be27fb.json`。
- smoke report：同目录 `smoke-20261129T054932Z-ea6f362c0898-80be27fb.json`。精确 candidate、installer SHA、package input、平台及逐项结果保存在 `artifacts/installer-verification.json`。
- 本次未进行 UI 视觉验收：没有改动前端 UI。未进行 production 覆盖安装或正式版对话；模型行为的三个观察不能替代这些证据。公开 Guide 的版本查询与缓存说明已随 r135 发布；未来产品打包仍按当次发布流程选取兼容基线。
