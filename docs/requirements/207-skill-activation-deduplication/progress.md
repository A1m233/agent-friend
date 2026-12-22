# 207 · Skill 激活正文去重进度

## 总体状态

COMPLETED

## 任务列表

- [x] 确认[需求](./requirement.md)及[方案](./design.md)，核对历史提交、工具卡片、更新及权限边界。
- [x] 离线渲染现行输入和独立候选，核对逐字差异。
- [x] 在具体模型输入确认环节收到合入推送指令，应用该版候选到正式入口。
- [x] 统一正文来源，保留工具回执及失败语义。
- [x] 按候选补齐当前指引，验证前缀和恢复。
- [x] 用同一样例复核正式输入，运行受影响检查并验收。

## AC 验证

| 条件 | 状态 |
| --- | --- |
| AC-1 首次激活 | 通过。[预选、按需加载和工具配对](../../../agent/tests/test_skill_conversation.py)及[预选失败](../../../agent/tests/test_skill_activation_deduplication.py) |
| AC-2 同轮重复与多选 | 通过。[重复读取、追加 B、多选和插话采纳](../../../agent/tests/test_skill_activation_deduplication.py) |
| AC-3 跨轮续接 | 通过。[三次激活](../../../agent/tests/test_skill_activation_deduplication.py)后的正文分别为 1、2、3 份，另验[继续与权限](../../../agent/tests/test_skill_continuation.py) |
| AC-4 恢复与换版 | 通过。[保留、裁剪、失效与换版](../../../agent/tests/test_skill_update_lifecycle.py)及[容量拒绝重试](../../../agent/tests/test_skill_activation_deduplication.py) |
| AC-5 前缀连续性 | 通过。[连续请求、旧版历史及 Chat 和 Responses 转换](../../../agent/tests/test_skill_activation_deduplication.py)与[重开](../../../agent/tests/test_execution_snapshot_dynamic.py) |

## 实现日志

| 日期 | 完成内容 | 验证或备注 |
| --- | --- | --- |
| 2026-12-22 | 基于最新 origin/main `b05db47d` 建立并推送 207 分支。用户确认范围、方案并授权实现。 | Windows。原会话按三次激活累积 2、4、6 份正文。保留已有哈希字段，跨轮仍可重新激活。 |
| 2026-12-22 | 在独立副本中用真实 Conversation 构造 9 次 ModelRequest，固定时间、作用域 ID、两个样例包和前序响应。假模型依次点名、两次跨轮激活、同轮重复、加入 B、更新 A、切换至无技能轮。更新使用本地夹具。 | 对照包含所有消息、角色、工具和设置。候选 `candidate.json` SHA-256 为 `b3a9facc0698d553af953894d7a268d916d3d30e90bcf86fc29069f0904650e9`。无真实模型调用。 |
| 2026-12-22 | Windows 候选专项通过。首轮 99 项，后续扩至插话、历史、重启、投影等 129 项，另有 1 项容量拒绝重试。各批覆盖有重叠。 | 均通过 `scripts/test/run.ps1` 指向独立候选。正式实现、受影响阶段和用户验收待完成。 |
| 2026-12-22 | 将同一条三轮回归切回未改动的正式入口，复现 `[2, 2, 4, 4, 6]`，候选为 `[1, 1, 2, 2, 3]`。 | 13 个相关文件通过候选 Ruff 和 mypy 检查。首次独立类型检查缺少工作区各包源码根，补齐搜索路径后通过。候选补丁可干净应用，等待具体模型输入确认。 |
| 2026-12-22 | 提交候选和逐字差异供确认后，用户要求合入主干并推送。将该版补丁应用到正式入口，沿用同一离线夹具重跑 9 次请求。 | 正式 JSON 与纯文本均逐字匹配候选，JSON 摘要同上。三次激活后的正文为 1、2、3 份，后续请求保留前一请求的输入前缀。 |
| 2026-12-22 | 更新架构专题的绑定与指引说明，按默认检查入口核验上表 5 个测试文件。 | 42 项全部通过。架构引用、导航、工作区及 Mermaid 校验通过。 |
| 2026-12-22 | Windows 以 `b05db47d` 为基线，`scripts/check/run.ps1 --plan --base origin/main` 选中 backend，等级 standard。 | 不涉及前端、原生或冻结打包行为。按 `merge-main-and-push` 对照公开指南基线 `b17ebac8`，激活、使用、更新和权限操作不变，无需更新公开指南。 |
| 2026-12-22 | 执行 `scripts/check/run.ps1 --stage backend`。Lint、格式和类型检查通过。pytest 首次 7,221 通过、17 跳过、1 失败、23 警告。 | `test_all_mode_sends_selected_qq_and_pet_even_when_desktop_is_focused` 等待模拟 IM 回执 1 秒超时。测试库中两条提醒均已完成，六条投递均为 delivered。未改动提醒实现、测试或超时值。退出时另有第三方 bilibili_api 清理回调报告事件循环已关闭。 |
| 2026-12-22 | 单独运行提醒投递文件，再用 `scripts/check/run.ps1 --stage backend -q --tb=short agent_bridge/tests/test_reminder_delivery.py` 复验。 | 两次各 30 项通过，门禁复验退出码 0。沿用其余同一源码的通过项，去重后 7,222 通过、17 跳过、无遗留失败，未重跑整套。按用户合入推送指令完成验收。 |
