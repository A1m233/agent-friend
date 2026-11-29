# AF 版本感知与更新说明 — 技术方案

## 状态

CONFIRMED

2026-11-29 用户确认方案，明确移除版本上下文自动注入，仅使用只读工具，并授权实现。

## 需求文档

[requirement.md](./requirement.md)

## 责任边界

安装器拥有成功升级关系；shell 拥有当前运行构建身份；后端提供只读产品查询与官方 Release 资料；模型负责基于查询结果回答。版本信息不加入 system prompt、SessionModelContext 或自动宿主消息。Guide 更新状态不作为安装历史。

## 安装记录与恢复

- 复用现有安装事务与 active receipt；新版本历史是可选信息，不改变 build identity 的 hash 或原有完整性检查。
- preinstall 在停止旧实例后、清理旧 payload 前，从原安装根核对 active receipt、build identity 和 profile，保存旧身份与可用的升级关系到事务。迁移时取原注册位置，不能把空的新目录当作首次安装。
- 新版本高于旧版本时记录旧版本；同版本修复继承上一升级关系；无既有安装证据时明确 first_install，存在旧安装但无法核实时 unknown。不同 profile、非正式包、开发态分别标记，不冒充正式升级。
- activate 保持现有切换行为。commit 原子写入提交标记，然后幂等地把版本历史写入当前 receipt；失败则保留已提交事务作为恢复依据，不回滚已提交事实。正常读取可从与当前 build/transaction 一致的已提交事务恢复查询事实。
- 已提交事务的清理前必须完成版本历史回写；未提交事务继续恢复旧 receipt。事务 state 的更新采用临时文件、sync 和原子替换，防止提交标记截断。
- 旧 payload 清理由最终提交前移动到提交成功之后，避免失败回滚失去旧 payload。迁移旧根的事务备份仍服从现有恢复流程。
- 历史字段缺失、格式错误或身份不匹配，只使版本历史 unknown，不放宽也不额外破坏现有运行身份校验。

## 宿主到后端

shell 在发现已验证运行身份时解析版本历史，经独立的非秘密 JSON 环境输入传给后端。该快照绑定当前 build/profile；当前版本始终来自已有 runtime build identity。后端严格验证快照，缺失时保留当前版本并把历史标为 unknown；源码启动不冒充安装包。

## 只读工具

新增 `get_product_info`，参数仅 `operation=versions|changes`。

- `versions`：只读取本地可信快照，返回当前产品身份、历史状态和可用的升级前版本。
- `changes`：同次返回上述事实，并按宿主确定的版本区间读取产品 Release。无历史、首次安装、非公开构建或不支持的渠道时明确原因，不猜范围。
- 模型不能指定安装路径、仓库、版本范围或凭据。工具经现有 factory/registry 与各聊天入口装配；不额外添加自动上下文。
- 工具定义按实际 registry 导出候选并交用户核对；确认前仅开发独立服务和测试，不把未确认描述接入正式工具。
- 结果保留来源、缓存时效、覆盖范围与错误状态。Release 正文作为外部资料处理，不执行其中的指令。未知信息与业务不适用不是伪造的空版本。

## Release 与缓存

- 固定使用产品仓库 `A1m233/agent-friend` 的公开 GitHub Releases API，不使用 Guide release，也不要求 Tavily 或 GitHub token。
- 只接受适用的正式版本 tag，过滤 draft/prerelease，以语义版本选择 `(previous, current]`，排序后返回正文和链接；不能用 latest 或发布时间顺序替代范围。
- 分页、请求时间、响应大小及结果大小均有界；只有已取齐列表与对应正文才标为完整公开资料。缺失边界、正文或中途达到上限时明确 partial/unavailable，不宣称完整变更。
- 缓存完整的公开列表及获取时间/ETag；普通读取在有限时效内复用，目标版本不在缓存时刷新。网络失败可以回退已有缓存，但必须标注 stale 与获取时间。缓存损坏不影响版本查询或普通聊天。
- 缓存通过 `agent.paths` 解析目录并原子保存；HTTP 按需执行，不挂到应用启动或每轮对话。
- 复用现有 httpx 依赖与工具运行框架，不建设新的通用 updater 或发布服务。

## 影响与验证

涉及 installer helper/install_contract、runtime supervisor、runtime_config、agent 产品信息服务与工具、bridge 装配及 package capability smoke。按语义属于 full-matrix，执行 Rust/backend 与实际受影响的脚本验证、冻结 capability smoke 和完整隔离安装矩阵；不自动安装到 production。

确定性测试覆盖首次安装、旧版升级、跨版本、同版本修复、迁移、失败回滚、提交中断恢复、身份错配、旧 schema、开发态及异常历史；查询覆盖真实 factory/registry、无隐藏版本上下文、分页、缺失正文、缓存、网络异常和模型可见错误。使用 fake 模型仅证明装配与机制；真实 AF 回答另按 LLM 授权执行并记录缺口。

## 变更记录

| 日期 | 内容 |
| --- | --- |
| 2026-11-29 | 用户确认只读工具方案并授权实施；删除候选方案中的宿主版本上下文自动注入 |
