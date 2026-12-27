# AF 桌面端自动更新 · 证据索引

## 用途与范围

[需求 209](requirement.md) 的调研与设计核对，最近对账为 2026-12-27。E-001 至 E-012 的 Windows 源码基线是 `47663149a88e29ddafee1fc9e6a5579a367492f1`。后续核对基线为 `643ef33461ccbe38d68fb32a99029f4fdd6d3078`，两者只差需求 007 的一处链接。工作区仅有 209 文档。记录源码、既有用例和官方发布资料，不作为新功能的运行或验收证据。

## 当前综合判断

已有安装记录能支持历史查询，无法据此判断是否有新版本或是否已经通知。宿主应分别处理新版发现、可安全安装的时机及实际升级结果。运行期间采用明确锁屏加业务复核，保留启动安装。现有锁屏、电源和调度信息有复用价值，仍需补齐跨入口交互时间、睡眠恢复和可撤销的安装准备。

## 证据账本

| ID | 日期 | 问题或主张 | 类型 | 关键锚点 | 摘要 | 置信度 | 状态 | 详细记录 |
|---|---|---|---|---|---|---|---|---|
| E-001 | 2026-12-26 | 当前能查什么 | 代码 | `ProductInfoService.query` | 只允许可信前后版本，范围截至当前版。检查新版不能依赖已知升级历史 | confirmed | active | [工具](../../../agent/src/agent/tools/builtin/product_info/tool.py)、[查询](../../../agent/src/agent/product_info/service.py) |
| E-002 | 2026-12-26 | 同版本修复会怎样 | 代码与用例 | `prepare`、`version_history_upgrade_repair_migration` | 首装、未知历史和已知升级分开。修复或迁移可继承前次升级信息 | confirmed | active | [安装历史](../../../frontend/src-tauri/src/install_contract/version_history.rs)、[隔离场景](../../../scripts/package/installer_smoke.py) |
| E-003 | 2026-12-26 | 手动覆盖验证能证明什么 | 代码与用例 | `installer_smoke.py` 第 605、1128 行附近 | 测试进程从应用外运行安装器，覆盖安装和恢复。尚不能证明 AF 发起更新后能安全重启 | confirmed | active | [安装说明](../../architecture/topics/packaging.md)、[安装钩子](../../../scripts/package/windows/nsis-hooks.nsh) |
| E-004 | 2026-12-26 | 谁接收不同渠道的请求 | 代码 | `IMRouter.handle_inbound`、`receive_human` | QQ 在绑定有效时进入普通真人收件路径，与桌面共用本机执行入口。已有入口没有更新写操作 | confirmed | active | [QQ](../../../agent_bridge/src/agent_bridge/protocols/im/router.py)、[桌面](../../../agent_bridge/src/agent_bridge/protocols/ag_ui/routes.py)、[会话](../../../agent_bridge/src/agent_bridge/session_requests/service.py) |
| E-005 | 2026-12-26 | 内心活动和用户收到消息有何区别 | 代码与现行说明 | `contact_allowed`、`tick` | 活动、联系和投递有各自的状态。会话写入和 QQ 外发也可能得出不同结果 | confirmed | active | [活动服务](../../../agent_bridge/src/agent_bridge/companionship/service.py)、[主动分享](../../architecture/topics/companionship.md) |
| E-006 | 2026-12-26 | 发布包和说明有哪些实际约束 | 公开发布记录 | GitHub Release 488216595、478369115、465198347 | 0.4.7 安装器 452,373,208 字节，附件另有 SHA-256。0.4.6 对比前一交付版 0.4.5，另述前一公开版 0.4.4。不可假定每个版本都有公开 Release | confirmed | active | [0.4.7](https://github.com/A1m233/agent-friend/releases/tag/v0.4.7)、[0.4.6](https://github.com/A1m233/agent-friend/releases/tag/v0.4.6)、[0.4.4](https://github.com/A1m233/agent-friend/releases/tag/v0.4.4) |
| E-007 | 2026-12-26 | 为何单靠折叠附录不够 | 代码与发布规范 | `parse_release`、`MAX_RESULT_CHARS` | 当前读取完整正文，跨版本累计截断。页面折叠仍会把工程内容带给 AF | confirmed | active | [发布规则](../../../.cursor/skills/package-release/SKILL.md)、[正文读取](../../../agent/src/agent/product_info/releases.py)、[汇总](../../../agent/src/agent/product_info/service.py) |
| E-008 | 2026-12-26 | 更新器有哪些现成能力 | 官方文档与源码 | Tauri v2，插件源码 `014cb2ce`，项目安装模板 `499df79` | 支持签名安装包和静态清单。所查下载实现累积整包，Windows 启动安装器后退出。与 AF 的退出、语言选择及恢复流程仍须实测 | strongly-supported | active | [官方文档](https://v2.tauri.app/plugin/updater/)、[下载和交接](https://github.com/tauri-apps/plugins-workspace/blob/014cb2ce80d121d8517f71aec1ad446ee1aaa088/plugins/updater/src/updater.rs#L815-L1085)、[项目模板处理](../../../scripts/package/run.py) |
| E-009 | 2026-12-26 | 是否引入空闲自动重启 | 产品资料与需求确认 | Codex app 26.1123 | 官方列出空闲更新选项，未公布精确阈值。AF 当时选定只在启动时安装。E-019 取代此项中的范围决定 | confirmed | superseded | [公开记录](https://learn.chatgpt.com/docs/changelog?date=2026-12-01)、[需求变更记录](requirement.md#变更记录) |
| E-010 | 2026-12-26 | 启动是否有明确边界 | 代码 | `lib.rs` 第 1957–2046 行附近 | 启动先验证运行环境、恢复迁移和读取设置，再开放正常服务。更新不能越过阻塞状态 | confirmed | active | [启动流程](../../../frontend/src-tauri/src/lib.rs)、[服务生命周期](../../architecture/topics/desktop-runtime.md) |
| E-011 | 2026-12-26 | 服务启动前会不会已有输入 | 代码与现行说明 | `lib.rs` 第 1953、2063 行附近 | 窗口可先于服务可用。首条待发文字可能只在窗口内存中，重启不会自动补发。补充 E-010 | confirmed | active | [启动与输入](../../architecture/topics/data-access-performance.md)、[窗口启动](../../../frontend/src-tauri/src/lib.rs) |
| E-012 | 2026-12-26 | 能否先试退出再判断是否忙碌 | 代码 | `RunScheduler.drain` | 停收后会取消排队项，宽限期过后还会请求取消活动任务。不能用普通退出探测能否安全更新 | confirmed | active | [调度器](../../../agent/src/agent/runtime/scheduler.py)、[桌面退出](../../architecture/topics/desktop-runtime.md) |
| E-013 | 2026-12-27 | 检查和重启能否分开 | 官方资料 | Teams Windows、Zoom 企业策略 | 前者在启动和运行期间查新版。后者结合锁屏或屏保、通话和近期会议判断时机。仅作产品参考 | directional | active | [Teams 更新](https://learn.microsoft.com/en-us/microsoftteams/teams-client-update)、[Zoom 策略](https://support.zoom.com/hc/en/article?id=zm_kb&sysparm_article=KB0058493) |
| E-014 | 2026-12-27 | 解锁或睡眠时如何处理 | 官方源码 | VS Code `4b2e229d`，仅 macOS | 解锁或挂起取消等待，恢复后重新计时，窗口失联会阻止重启。不能据此认定 Windows 可用 | confirmed | active | [平台范围](https://github.com/microsoft/vscode/blob/4b2e229d9eecadaab4b4c2825906a0c2a4ae8f68/src/vs/platform/update/common/update.ts#L115-L122)、[调度与复核](https://github.com/microsoft/vscode/blob/4b2e229d9eecadaab4b4c2825906a0c2a4ae8f68/src/vs/platform/update/electron-main/unattendedRestartScheduler.ts#L433-L463) |
| E-015 | 2026-12-27 | 锁屏和接电是否可查 | 代码 | `current_session_locked`、`power_source` | 有本会话锁屏通知与查询，电源可区分接电、电池、未知。桌宠显示器开启事件不能证明系统从睡眠恢复 | confirmed | active | [锁屏](../../../frontend/src-tauri/src/windows_display_state.rs)、[电源](../../../frontend/src-tauri/src/power_policy/platform/windows.rs) |
| E-016 | 2026-12-27 | 锁屏后还能否靠桌面在线状态推断交互 | 代码 | `last_desktop_interaction`、`record_interaction` | 锁屏、睡眠或快照超过 15 秒时桌面查询可返回空值。QQ 按绑定记录交互。空值不证明无人使用 | confirmed | active | [桌面状态](../../../agent_bridge/src/agent_bridge/presence.py)、[IM 绑定](../../../agent_bridge/src/agent_bridge/protocols/im/state.py) |
| E-017 | 2026-12-27 | 能否安全暂停新工作 | 代码 | `pause`、`next_wakeup_at`、QQ 持久收件 | 两类到期时间可查，可能包含重试。暂停调度不等在途派发完成。QQ 落盘与会话执行之间也有时间差 | confirmed | active | [协调器](../../../agent/src/agent/scheduling/coordinator.py)、[任务](../../../agent/src/agent/scheduled_tasks/store.py)、[提醒](../../../agent/src/agent/todos/store.py)、[收件](../../../agent_bridge/src/agent_bridge/protocols/im/intake.py) |
| E-018 | 2026-12-27 | 为何要给近期任务留余量 | 历史隔离验证 | 需求 188 E-029 | 两个历史升级安装进程耗时 239.238 和 206.435 秒，旧身份来自夹具。没有测量当前包的停机分位数，不能保证 10 分钟一定足够 | directional | active | [原始口径](../188-windows-sandbox-failure-recovery/evidence-index.md#证据账本) |
| E-019 | 2026-12-27 | 常驻期间采用哪种策略 | 需求确认 | R2、AC-01/02/11–13 | 取代 E-009 的仅启动限制。用户确认启动及每 6 小时查新版，运行中锁屏 5 分钟、前后各 10 分钟保护、受阻 60 秒复核，保留启动安装 | confirmed | active | [需求](requirement.md) |

## 未决问题

| 问题 | 需要区分的情况 | 下一项证据 | 阻塞情况 |
|---|---|---|---|
| 大包如何兼顾启动速度 | 新发现、已备好、离线、损坏或过期 | 用隔离安装版核对首次与再次启动、锁屏安装及服务恢复总时长 | 待实现验证 |
| 交接前最后一次检查能否保护新输入 | 先锁屏后到件、检查期间到件、已提交后到件 | 用受控时钟与暂停点重放，检查持久收件、恢复与去重，再做真实 Windows 锁屏验证 | 待实现验证 |
| 哪次升级应当告知 | 外部升级、同版修复、更换目录、失败后恢复 | 对照实际运行版本、安装历史和已完成的分享记录 | 待实现验证 |
| 说明能否独立阅读 | 纯修复、跨过未公开版本、旧正文没有分区 | 以 E-006 的样例核对用户摘要、对话内容和工程附录 | 待发布规则验证 |

## 决策影响

| 决定 | 依据 | 状态及复核条件 |
|---|---|---|
| 仅启动时自动触发 | E-009 | 已由 E-019 取代，保留启动安装能力 |
| 常驻时允许锁屏安装，用户仍可主动更新 | E-003、E-006、E-008、E-010 至 E-019 | 已确认。阈值来自需求讨论，若实测无法保护在途工作或可靠恢复，复核安装时机 |
| 同一份更新状态，升级结果经内心活动告知 | E-001 至 E-005 | 需求已确认。新增入口或安装身份变化时复核 |
| 正式版用户说明与工程附录分开 | E-006、E-007 | 需求已确认。发布格式或消费入口变化时复核 |

## Artifact 映射

| 证据 ID | 原始位置与保留方式 | 完整性和访问边界 |
|---|---|---|
| E-001 至 E-005、E-007、E-010 至 E-012、E-015 至 E-018 | 表内仓库文件，直接从各自基线提交复查 | 由 Git 版本定位，未复制运行数据 |
| E-006、E-008、E-009、E-013、E-014 | 表内公开链接，保留发布 ID、版本或提交及必要摘要 | 只读核对，未下载或验证发布包。在线正文可能变更，未归档个人日志 |
| E-019 | 需求修订与变更记录 | 保留确认结论，无原始聊天归档 |

## 对账记录

| 日期 | 范围 | 结果 |
|---|---|---|
| 2026-12-26 | 需求、基线、公开发布样例与前期调研 | 现有能力与待实现项已分开。未执行桌面升级、安装矩阵或模型行为测试 |
| 2026-12-27 | 更新时机、停收、调度和恢复 | 确认 R2 已调整，E-019 取代原范围。[技术方案](design.md)区分手动、启动和锁屏安装，已核对现有代码边界，本轮没有运行时测试 |
