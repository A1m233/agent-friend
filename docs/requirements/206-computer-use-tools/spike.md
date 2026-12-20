# 206 · 从其他 Agent 到 AF 的电脑工具

2026-12-19，需求前调研。当前判断和取舍以[证据索引](evidence-index.md)为准。[Windows 探测](windows-probe.md)单列实测范围。本页没有冻结工具名称、参数、提示词、权限默认值或交付阶段。

## 已对齐的方向

用户希望现有 AF 能在对话中使用电脑。工具应该能补上已有能力够不到的界面，例如读取导出窗口，调整选项，核实结果并在用户要求的位置停下。能直接处理文件、命令或连接器的工作继续走原有工具。没有独立 Agent、第二套对话循环或额外视觉模型调度的需求。

本轮讨论希望集中管理权限，尽量用行为指引和既有审查理解意图。用户认为从 Codex 的交互、OpenClaw 的观察引用、HCU 的混合操作和 Cua Driver 的系统接入中取长处值得继续。尚未选定依赖。

## Codex 到底何时免问

| 问题 | 公开证据 | 对 AF 的启示 |
|---|---|---|
| 以前允许过的应用，每次还要问吗？ | [应用授权](https://learn.chatgpt.com/docs/computer-use#permissions-and-approvals)可以保存和撤销。Windows 还可预先列出 `always_allowed_app_ids`，未列出的应用按文档需要提示。 | 已经允许的普通使用可以免打扰。保存的允许决定和当前操作应分别有明确归属。 |
| 具体操作都会提交审查吗？ | [Auto-review 说明](https://learn.chatgpt.com/docs/sandboxing/auto-review#when-it-triggers)区分应用准入与符合审查条件的操作。[Full Access 预设](https://github.com/openai/codex/blob/8aedba0c4f5e0f52abb8e49388d9cc8b1f84ec1e/codex-rs/utils/approval-presets/src/lib.rs#L48-L57)组合 never 和完整访问。[app-server 测试](https://github.com/openai/codex/blob/8aedba0c4f5e0f52abb8e49388d9cc8b1f84ec1e/codex-rs/app-server/tests/suite/v2/guardian_policy_tests.rs#L20-L98)在该模式下对普通和标敏感的模拟 CUA 调用均期望零次评分、零次审查。 | 操作层确实存在免审路径。测试用了模拟服务，未触发 Windows 首次访问应用的真实对话框。 |
| 全局免询问能批准所有新应用吗？ | [执行代码](https://github.com/openai/codex/blob/8aedba0c4f5e0f52abb8e49388d9cc8b1f84ec1e/codex-rs/core/src/session/mcp.rs#L1226-L1246)对满足条件且不需填写字段的请求可以直接同意。另一条 [MCP 请求路径](https://github.com/openai/codex/blob/8aedba0c4f5e0f52abb8e49388d9cc8b1f84ec1e/codex-rs/core/src/mcp_tool_call.rs#L2104-L2112)遇到 never 可能拒绝。甚至有 [macOS Messages 专用插件](https://learn.chatgpt.com/docs/plugins#use-apple-messages-from-codex)因无法显示确认框而无法发送的已知问题。 | 尚无证据证明全局模式能一律隐式批准陌生应用。后两个反例只说明免询问的含义有上下文，不能代替 Windows 实测。 |
| 管理员允许与用户授权相同吗？ | [管理策略](https://learn.chatgpt.com/docs/enterprise/managed-configuration#configure-native-app-access)可统一限制应用及授权保存；允许访问的策略仍保留适用的用户确认和操作系统权限。 | 不从工具可见性或某个审批模式推断执行一定可用。 |

[远程连接](https://learn.chatgpt.com/docs/remote-connections#what-comes-from-the-connected-host)可以转交指令和审批，继续受宿主配置约束。[定时任务](https://learn.chatgpt.com/docs/automations#permissions-and-security-model)继承默认沙箱，部分模式下不能操作本机应用。它们说明统一策略可以根据现有授权和是否有人能响应产生不同结果。AF 的 QQ 身份与已配对的 Codex 设备没有天然的等价关系。

**接管和停止。** [本地产品](https://learn.chatgpt.com/docs/computer-use#safety-guidance)允许随时停止或接管，Windows 会占用活动桌面。[云端的接管按钮](https://learn.chatgpt.com/docs/browser)和 macOS 锁屏模式的本地输入检测各有适用范围。未找到本地 Windows 全局快捷键或移动鼠标自动暂停的保证。[已经合入的清理变更](https://github.com/openai/codex/pull/65311)按会话和轮次通知辅助进程结束。可借鉴 AF 现有停止入口与执行结束清理，停止后禁止续发，已经送达的输入仍要核实。

**限制和意图。** [产品安全说明](https://learn.chatgpt.com/docs/enterprise/chatgpt-work-local-security#computer-use-and-application-approvals)列出自身、终端、系统授权与管理员认证等限制，也说明应用能打开的文件可能超出直接文件工具的范围。公开资料无法说明每项保护如何实现。[API 指南](https://developers.openai.com/api/docs/guides/tools-computer-use#run-safely)向自建循环建议步数、时间或成本限制，未证明桌面产品另有专属预算。AF 不按按钮文案维护风险词表，也不假定现有命令沙箱自然覆盖 GUI。

## 同一任务如何选择工具

以“把导出格式改为 PNG，保留原图，停在导出前”为例。先核实用户要的是修改界面还是直接得到文件。如果是界面，读取应用与控件，在当前窗口选择格式，再读实际选中值。如果只有自绘选项且模型能看图，才考虑局部视觉定位。弹出另一个窗口、引用过期、用户接管或结果不明确时中止旧计划。点击请求被接收不能证明目标状态成立。

| 候选接口 | 适用条件和局限 |
|---|---|
| 单个 computer 工具 | [OpenClaw 协议](https://github.com/openclaw/openclaw/blob/b4e7cb4a26db7defab6c3d26848c132c42dca763/docs/nodes/computer-use.md#L45-L79)将屏幕、窗口、控件与观察版本绑定。几何未变仍可能内容已变。其[注册入口](https://github.com/openclaw/openclaw/blob/b4e7cb4a26db7defab6c3d26848c132c42dca763/src/agents/openclaw-tools.ts#L508-L520)会排除无视觉模型。Cua 的单进程模式又强制回图。 |
| 按控件与视觉拆分 | [HCU](https://microsoft.github.io/Hybrid-Computer-Use/)把 AX、GUI 放在已有文件和命令工具旁。AX 提供压缩树、短引用、差异和等待，GUI 处理像素。它面向独占桌面。[回归用例](https://github.com/microsoft/Hybrid-Computer-Use/blob/v1.0.0/computer-use/internal/core/ax_desktop_frame_test.go#L170-L190)表明仅隐藏 GUI 仍有 AX 回整屏图的路径。 |
| 按观察与操作拆分 | AF 内部已有[可选工具原型](../../../tools/src/tools/pokemon/af_tools.py#L24)和[过期观察、未决操作及超时对账的实现](../../../tools/src/tools/pokemon/runtime/client.py#L89)。同一操作可返回新观察。模拟器有权威回执，桌面需另找业务结果。当前最值得验证这个方向。 |
| 直接提供可编程操作环境 | [OpenAI 接入指南](https://developers.openai.com/api/docs/guides/tools-computer-use)列出代码执行及原生 Computer Tool 两类。可编程方式便于组合和等待，也扩大了可执行代码和权限边界。[Browser Use 的信任约定](https://github.com/browser-use/browser-use/blob/68dd14f0b5203a086dac0f50acee6b3322e4bd7f/MIGRATING.md#L383-L398)提示同类风险。当前未见 AF 需要增加另一套任意代码入口的理由。 |

另有几条边界可参考。

- [Claude Cowork](https://support.claude.com/en/articles/14128542-let-claude-use-your-computer-in-cowork)按连接器、浏览器、屏幕操作选择路径。macOS 的后台体验不能直接外推到 Windows。需要无人值守时，可另行考察 [Copilot Actions 的独立桌面](https://blogs.windows.com/windows-insider/2025/11/17/copilot-on-windows-copilot-actions-begins-rolling-out-to-windows-insiders/)。
- 网页优先考虑[结构化快照](https://github.com/microsoft/playwright-mcp)和元素引用。[OpenClaw](https://github.com/openclaw/openclaw/blob/c457eb8a2bf7ed7a8ee9cb34d7193f2d188de95e/docs/tools/browser-control.md#L342-L386)在主框架导航后截断批次。[人工接管](https://github.com/openclaw/openclaw/blob/c457eb8a2bf7ed7a8ee9cb34d7193f2d188de95e/docs/tools/browser/profiles.md#L123-L202)时观察与在途操作仍可能继续。现阶段不单列浏览器产品需求，也不重做[既有平台专用方案](../072-chinese-social-platform-search/spike.md#L111)。
- [UFO² 源码](https://github.com/microsoft/UFO/blob/eae3c0a8d168c47cb10df0652e293e092eda1078/ufo/client/mcp/local_servers/ui_mcp_server.py#L811-L850)在窗口捕获失败时可能回退到桌面。[UI-TARS 的操作循环](https://github.com/bytedance/UI-TARS-desktop/blob/3ac2cb8d946d78d5ff92ad17b318eaafa18c178c/packages/ui-tars/sdk/src/GUIAgent.ts#L351-L420)可参考暂停与求助。借鉴时分开观察范围和动作范围。
- 模型厂商分别提供 [OpenAI](https://developers.openai.com/api/docs/guides/tools-computer-use)、[Anthropic](https://platform.claude.com/docs/en/agents-and-tools/tool-use/computer-use-tool)、[Gemini](https://ai.google.dev/gemini-api/docs/computer-use) 协议。三者都要有实际执行环境。AF 目前的 [Responses 请求适配器](../../../llm_providers/src/llm_providers/responses/request.py#L197)只接受函数工具，优先试通用工具可少改一层协议。

## 有哪些量化证据

[微软 HCU 论文附录 A.4，表 7](https://arxiv.org/pdf/2610.41432#page=18)在 Codex + GPT-5.4 的 111 个 Windows Agent Arena 任务上报告如下结果。

| 方案 | 得分（含部分分） | 满分任务 | 平均步数 | 平均秒数 | 总推理费用 |
|---|---:|---:|---:|---:|---:|
| 论文当时的 CUA Driver | 71.89% | 78 | 24.45 | 344.3 | $73.00 |
| HCU | 80.86% | 88 | 17.35 | 220.3 | $36.06 |

对照组有一项因运行故障计零。双方都完成的 110 项上 HCU 仍高 8.14 个百分点。控件、批处理、等待、反馈及安全检查一起变化，无法将收益单归于某一项。本文没有复跑基准，也没有证据说明论文使用了本次探测的 0.77.1。

[同文工具指南消融](https://arxiv.org/pdf/2610.41432#page=9)中，OSWorld 1.0 上 GPT-5.4 的 AX/GUI 调用因参数格式被拒的比例从 17.37% 降到 1.36%。这支持用简短指引帮助模型选择通道、组装参数、处理失效。实验没测授权是否可靠。工具参数仍须由宿主验证。

## AF 接入时真正需要处理的差异

以 AF `892ea20b` 为准。下列是调研建议，后续需求可以改变。

1. **权限与身份。** [现有审批](../../architecture/topics/tools-approvals.md#L20)允许桌面和 QQ 处理同一待决请求，普通会话与自主陪伴的模式范围不同，当前授权期限仅有一次。[同一次执行](../../architecture/topics/im.md#L3)能跨渠道采纳输入。AF 如要保存应用授权，应明确由谁记录、撤销和消费。不能只凭渠道、会话或工具是否列出决定权限。
2. **能力与结果投影。** [工具列表](../../../agent/src/agent/tools/registry.py#L215)和[工具图片支持](../../../llm_providers/src/llm_providers/multimodal/tool_images.py#L36)可作为能力裁剪入口。[AF 错误结果不允许带图](../../../agent/src/agent/tools/protocol.py#L34)，[HCU 失效结果却能带图](https://github.com/microsoft/Hybrid-Computer-Use/blob/v1.0.0/computer-use/internal/core/gui_errors_test.go#L266-L287)。可将是否派发、已完成部分、未知状态和下一步写入文本，需要时另取新观察。
3. **停止与并发。** [调度器](../../../agent/src/agent/runtime/scheduler.py#L60)支持跨会话并发。[插话不保证撤回已派发的操作](../../architecture/topics/conversation.md#L43)。共用前台键鼠的任务要避免争抢，停止后不能再派发新动作。第一轮优先验证单步，批处理须报告哪一步生效或状态未知。
4. **截图和记录。** [当前截图脚本](../../../agent/src/agent/skills/builtin_assets/screenshot/scripts/take_screenshot.ps1#L148)按窗口矩形复制屏幕，可能包含遮挡物。[工具参数](../../../agent/src/agent/conversation_engine/results.py#L84)会进历史，[图片可恢复](../../architecture/topics/attachments.md#L36)。不另建隐私系统的取舍不会消除这些事实。不能承诺画面只含单窗、永不落盘或敏感字段自动脱敏。
5. **工具与进程。** [原决策 §3.8](../../decisions/0002-incubation-tech-stack/README.md#L150)曾预留独立执行进程，[现有应用启动](../../architecture/topics/session-workspace.md#L42)只证明请求被受理。若使用第三方驱动，可借鉴[固定操作映射](../../../agent/src/agent/tools/builtin/social_platforms/connectors/xiaohongshu.py#L327)。授权、模型循环、停止和最终任务结果仍由 AF 负责。

## 2026-12-20 · Codex 四项复核

这是需求确认后的补充调研。产品文档给出外部行为，开源代码只说明相应组件，API 指南只说明开发者可选的接法。没有操作真实用户窗口或重放历史任务。开源样本固定为 openai/codex `8aedba0c4f5e0f52abb8e49388d9cc8b1f84ec1e`。

### 一次调用里发生了什么

只复核用户指定的 Codex 明日方舟活动记录。按历史工具调用 ID 在各轮内去重，统计 2026-11-29、12-01 和 12-13 五轮中明确出现目标窗口操作接口的 703 次调用。计数单位为一条工具请求，不能解释为模型请求次数或成功动作数。抽取调用参数中的方法和先后顺序，未把命令执行、其他工具链或助手自述算成桌面操作。

| 观察口径 | 全部请求 | 历史标记完成的请求 |
|---|---:|---:|
| 样本里的窗口接口调用 | 703 | 695 |
| 含点击、拖动、滚动或按键的调用 | 393 | 392 |
| 上一行中，同次调用先输入再取窗口状态 | 392 | 391 |

393 次请求各包含一个显式输入动作。390 次点击、拖动或滚动都引用了截图标识，另 3 次为按键。读取窗口状态不能证明模型收到了整张图，也不能证明操作生效。此样本以游戏界面为主，不能据此推出其他软件的最优批量或客户端上限。

[OpenAI 的开发者接口](https://developers.openai.com/api/docs/guides/tools-computer-use#execute-the-requested-actions)允许依次执行多项已获准的动作，再捕获新画面。对照 [AF 旧引用实验](windows-probe.md#旧引用能否防止重复点击)，依赖上一步新画面才能确定的目标应重新观察。一次输入、等待界面响应、取新状态可以在同一次工具调用里完成。是否需要把多项独立输入合成一批，仍需用真实任务的往返成本判断。

### 人工允许的范围

[原生应用设置](https://learn.chatgpt.com/docs/enterprise/managed-configuration#configure-native-app-access)支持当前会话批准与跨会话保存。关闭保存后仍可批准当前会话。[网站审批期限](https://help.openai.com/en/articles/20001510-manage-browser-and-computer-use-in-your-enterprise-workspace)中单轮和整段对话的选项属于浏览器网站策略，[公开配置结构](https://github.com/openai/codex/blob/8aedba0c4f5e0f52abb8e49388d9cc8b1f84ec1e/codex-rs/app-server-protocol/src/protocol/v2/config.rs#L602-L676)也区分这两类设置。不能把原生应用文档里的 session 精确等同于 AF 的一次执行或长期会话。

[应用准入与动作审查分开](https://learn.chatgpt.com/docs/sandboxing/auto-review#when-it-triggers)。因此“已经可以使用应用”和“该应用里的任意操作都已获准”是两个判断。AF 目前[只启用一次性审批](../../../agent/src/agent/approvals/models.py#L20)，保存自动批准模式与复用某个具体授权的语义不同。若要增加本次任务内复用的选择，需在公共审批中显式区分范围，不能悄悄延长“仅这次”。

### 前台与后台

[官方本机说明](https://learn.chatgpt.com/docs/computer-use#windows-foreground-use)将 Windows 定位为占用活动桌面，macOS 支持部分后台工作。未找到本地 Windows 每次切前台都弹独立确认框的承诺。这个产品边界无法回答 AF 后台失败该如何处理。[AF 双窗实验](windows-probe.md#同进程双窗与后台焦点)支持保留后台优先。已知需要前台时可提前说明；已获准范围只含后台时，不应静默抢焦点。结果不明的后台操作要先核实，切前台不能充当重试。

### 截图与模型历史

- [MCP 图片投影](https://github.com/openai/codex/blob/8aedba0c4f5e0f52abb8e49388d9cc8b1f84ec1e/codex-rs/protocol/src/models/mcp_content.rs#L82-L113)可以把工具图片送入模型。仓内测试分别检查[后续请求中的图像](https://github.com/openai/codex/blob/8aedba0c4f5e0f52abb8e49388d9cc8b1f84ec1e/codex-rs/core/tests/suite/rmcp_client.rs#L3547-L3579)、[大图缩放](https://github.com/openai/codex/blob/8aedba0c4f5e0f52abb8e49388d9cc8b1f84ec1e/codex-rs/core/tests/suite/rmcp_client.rs#L3665-L3680)和[无图模型的文本占位](https://github.com/openai/codex/blob/8aedba0c4f5e0f52abb8e49388d9cc8b1f84ec1e/codex-rs/core/tests/suite/rmcp_client.rs#L3937-L3951)。本次只阅读测试。
- [常规工具输出截断](https://github.com/openai/codex/blob/8aedba0c4f5e0f52abb8e49388d9cc8b1f84ec1e/codex-rs/utils/output-truncation/src/lib.rs#L419-L451)保留图片项，不能据此推断压缩后永久保留或每次都重传原图。[Guardian 的 4 张、8 MiB 上限](https://github.com/openai/codex/blob/8aedba0c4f5e0f52abb8e49388d9cc8b1f84ec1e/codex-rs/guardian-context/src/images.rs#L1-L33)限制审查用图及其引用字节，不是执行模型通用限制。未找到桌面产品只保留最后一帧的保证。
- AF 已有[图片历史裁剪](../../../agent/src/agent/context/tool_projection.py#L368)。当前界面可否可靠定位、历史可否恢复图片、模型是否真的看到了当次画面应分别核实。旧图可作解释依据，不能重新激活过期坐标。

## 截图历史与缓存复核

2026-12-20。沿用[本轮 Windows 端到端记录](progress.md#windows-桌面端到端记录)的工作树、模型和测试范围。此次只读源码及既有记录，未重跑模型。以下是调研和容量回放，未调整已确认方案。

### 同类产品的处理边界

| 对象 | 公开实现能确认的行为 | 适用边界 |
|---|---|---|
| Codex | [一般工具结果截断](https://github.com/openai/codex/blob/80ff018848f34485325f571fee57d327b8e33859/codex-rs/utils/output-truncation/src/lib.rs#L417-L450)保留图片项。[新图准备](https://github.com/openai/codex/blob/80ff018848f34485325f571fee57d327b8e33859/codex-rs/core/src/image_preparation.rs#L447-L515)区分内联和文件引用，按[图片细节估算](https://github.com/openai/codex/blob/80ff018848f34485325f571fee57d327b8e33859/codex-rs/core/src/context_manager/history.rs#L1746-L1781)成本。整体接近上下文阈值时可[触发压缩](https://github.com/openai/codex/blob/80ff018848f34485325f571fee57d327b8e33859/codex-rs/core/src/session/turn.rs#L910-L944)。 | 本次检查的开源执行路径未见统一按 10 张裁剪。[4 张和 8 MiB](https://github.com/openai/codex/blob/80ff018848f34485325f571fee57d327b8e33859/codex-rs/guardian-context/src/images.rs#L1-L35)属于 Guardian 审查。桌面插件、服务端及压缩后的留图不能从这里外推。[增量传输](https://github.com/openai/codex/blob/80ff018848f34485325f571fee57d327b8e33859/codex-rs/core/src/client.rs#L1999-L2062)也不能替代计费用量。 |
| OpenCode v2.6.5 | [默认图片预算](https://github.com/anomalyco/opencode/blob/224ee6e2b793f63aec5e52a31f3a96ae7349a738/packages/core/src/session/model-request.ts#L53-L60)按内联编码体积，超过 25 MiB 时从最早图片开始删至 15 MiB 以内，换成可重新获取的提示。[算法](https://github.com/anomalyco/opencode/blob/224ee6e2b793f63aec5e52a31f3a96ae7349a738/packages/core/src/session/model-request.ts#L346-L444)和[测试](https://github.com/anomalyco/opencode/blob/224ee6e2b793f63aec5e52a31f3a96ae7349a738/packages/core/test/session-model-request.test.ts#L389-L402)明确保护两次裁剪之间的前缀。 | [模型或会话限制](https://github.com/anomalyco/opencode/blob/224ee6e2b793f63aec5e52a31f3a96ae7349a738/packages/core/src/session/media-limit.ts#L63-L159)可以根据拒绝信息收紧数量或总体积。普通工具和用户媒体共用此路径。原始 PNG 字节与内联编码体积口径不同。 |
| Browser Use | [Python 循环](https://github.com/browser-use/browser-use/blob/68dd14f0b5203a086dac0f50acee6b3322e4bd7f/browser_use/agent/loop.py#L88-L93)统计带图工具结果，超过 20 个就[集中保留最近 2 个的图片](https://github.com/browser-use/browser-use/blob/68dd14f0b5203a086dac0f50acee6b3322e4bd7f/browser_use/agent/loop.py#L1291-L1316)，保留旧结果的文字。 | 单个结果有多张图时只计一次。该实现的阈值不能直接换算为图数。 |
| Anthropic | [Computer Use 官方文档](https://platform.claude.com/docs/en/agents-and-tools/tool-use/computer-use-tool#manage-screenshot-history)为适用模型举例每 25 轮批量清理，保留最近 3 张。逐步删图会频繁改变前缀。 | 超过 20 张的请求有更严的尺寸约束。保留思考块的模型建议优先使用按需压缩，客户端删除早期截图可能使后续思考块失效。此处是开发指引。 |

### AF 的实际表现

[168 的观测](../168-autonomous-pokemon-firered/evidence-index.md#L83)已经发现按步淘汰旧图会频繁改变请求前缀。[现行历史预算](../../../agent/src/agent/context/tool_projection.py#L368)允许追加至 10 张且原始图片不超过 32 MiB。越过任一上限，成组淘汰至最多 4 张且不超过 16 MiB，至少保留最新完整结果组。此处只影响模型可见历史，单次工具返回和磁盘资产另有边界。

- 本次用量按运行与请求序号核对，Bridge 的模型响应日志和会话用量的 190 组输入及缓存数字逐项一致。191 次请求中，前台操作板首次任务最后一次调用被取消，无计量。有效输入 10,047,573 Token，命中 9,510,042，按输入量加权为 94.65%。
- 方舟首次第 13 次请求、Cubase 最长一轮第 32 与第 40 次请求，均在新增第 11 张时将 7 条历史图片结果改写为文字及引用，实际请求最早变化项均为工具结果。三次命中率依次为 71.05%、59.11%、56.99%。它们合计未命中 83,241 Token，其中含正常新增内容，不能将其全部计为可节省量。
- 75 次带图返回中，观察 37 次、动作回读 32 次、取回旧图 6 次。按请求前的实际图片集合核对，6 次 `recover_tool_result(mode=images)` 都通过 SHA-256 对应到已从上下文移出的图。方舟首次第 15 次请求取回 1 张，Cubase 第 36、37、41、42、43 次请求各取回 1 张。取回旧图不会使旧坐标重新获得操作资格。
- Cubase 最长一轮的 22 张图含 5 张取回图，按 PNG 内联估计共 4.60 MiB。方舟首次的 14 张图含 1 张取回图，共 21.04 MiB。两次任务都由张数触发清理。按体积单独控制仍可能让易压缩的高分辨率截图占满视觉上下文。[AF 的无校准估算](../../../agent/src/agent/context/budget.py#L44)对工具图有保守预留，不能当作供应商实测值。

### 离线容量回放

固定全部 24 次执行、191 份请求准备记录，包括末次取消和 6 次旧图取回。每次按原顺序重放图片，每个结果只有一张图。现行策略重放的图片序列与 191 份准备记录逐张一致。表中只比较图片减少的批次和展开后的内联体积，不重跑上下文摘要、提供方限制或模型选择。图片累计体积包括多次引用。要判断网络传输和费用，仍需实测。

| 策略 | 清理次数 | 峰值张数 | 峰值图片 MiB | 累计图片 MiB |
|---|---:|---:|---:|---:|
| 每次只留最后 4 张 | 35 | 4 | 7.55 | 163.9 |
| AF 现行 10 → 4 | 3 | 10 | 15.75 | 258.9 |
| 16 → 4，原始字节限制保持不变 | 1 | 16 | 21.04 | 326.3 |
| 20 → 4，原始字节限制保持不变 | 1 | 20 | 21.04 | 338.7 |
| 仅模拟 OpenCode 图片默认体积 25 → 15 MiB | 0 | 22 | 21.04 | 354.8 |

20 → 4 仅在 Cubase 第 43 次请求触发一次，当时第 21 张图来自取回旧图。再做一项条件推演，若历史中仍有同一图片时不重复取回，则两个长任务分别只需承载 17 和 13 张直接工具图，均未超过 20 张。这只能说明容量足够，无法证明模型会少调六次工具。真实对照应同时记录任务正确性、旧图恢复次数、未命中输入量、端到端耗时和峰值请求体积。

<details>
<summary>回放输入与计量方法</summary>

每行记录一次执行的请求数和新增图片列表。图片以首次进入模型输入的请求序号（从 1 开始）及 PNG 原始字节计。第 1 行是方舟首次，第 8 行是 Cubase 最长一轮。按 `22 + 4 × ceil(原始字节 / 3)` 计算每个 PNG data URI 的长度，MiB 按 1,048,576 字节换算。每轮仅对新增图片引起的越界计一次清理。未记录图片、哈希、窗口名或会话标识。

```json
[
  [16,[[3,1830207],[4,1804153],[5,1149464],[6,1152601],[7,1173434],[8,1115823],[9,1047071],[10,1037775],[11,1037527],[12,1037325],[13,1037325],[14,1037325],[15,1037325],[16,1047071]]],
  [9,[[3,1037325],[4,1037325],[5,1037325],[7,1037325],[9,1037325]]],
  [4,[]],
  [4,[[3,26968],[4,28563]]],
  [7,[]],
  [3,[[3,99669]]],
  [12,[[3,99669]]],
  [46,[[5,575064],[6,577267],[7,575943],[9,137971],[11,137971],[12,133364],[23,158945],[24,171200],[25,130735],[31,53864],[32,48205],[33,52495],[35,52581],[36,43863],[37,133364],[38,137971],[39,52613],[40,47871],[41,53864],[42,43863],[43,171200],[44,130735]]],
  [3,[[3,274586]]],
  [7,[[3,22280],[4,22280],[6,22509],[7,21304]]],
  [3,[[3,26308]]],
  [11,[[3,21721],[4,21387],[5,20898],[6,20898],[7,20898],[8,20898],[9,20898],[10,20898]]],
  [5,[[3,21688],[4,22037],[5,21490]]],
  [11,[[3,86992],[4,101086],[6,116780],[7,75322],[8,82472],[11,101086]]],
  [3,[]],
  [2,[]],
  [6,[[3,670231],[4,991532],[5,1260857],[6,313909]]],
  [9,[[3,314345]]],
  [8,[]],
  [5,[]],
  [4,[]],
  [4,[[3,29863],[4,31824]]],
  [5,[]],
  [4,[]]
]
```

</details>

## 长图像历史与首个输出延迟

2026-12-20，Windows 11，UTC+8。[双账号任务](progress.md#图片历史调整后的开发版验证)沿用 Tauri dev 和自定义 Responses 路由。AF 在 `383f30c6584ec66c1d71ac3684f1b6c3839c0ded` 上带 206 未提交改动。以下是对既有运行的只读观察，没有另发模型请求、调整限额、切换账号或更改代理。

### 限流与计时边界

- 12:53:10 至 14:11:35，按会话的请求顺序、时间、输入和缓存 Token 数，把 Bridge 的 `llm_stream_done` 与本机 CPA 用量记录中的 `timestamp`、`ttft_ms`、`latency_ms`、`failed` 对齐。58 次有完整计量，均为同一 Codex 凭据、同一模型，AF 重试为零。同期 CPA 访问日志中 62 个 Responses 请求返回 200，唯一的 499 与用户中断时间吻合。未见 429 或限流错误。未保留上游每次响应的限额头，不能排除未显式报错的调度或代理内部行为。
- 13:23:59 开始的请求约 18.88 MiB，首个输出等待 41.2 秒。同时段同凭据、同模型的两笔小请求分别于 13:24:09、13:24:14 开始，输入约 5 千和 3 千 Token，分别只等了 1.57 和 1.45 秒。没有证据支持整个账号的所有请求同时被拖慢。请求大小、内容及服务端状态未控制。
- 本机 CPA 为 `v7.2.155-local.refresh1`，二进制 SHA-256 为 `c8bed11941a74f8b8a5e381d5e1039c6f8dcc993b512248177291a73140282e1`。编译信息为 `7fac6b15` 加本地修改，留存源码的执行器与该版本一致，不能据此还原全部构建输入。HTTP 路径[移除续接 ID](https://github.com/router-for-me/CLIProxyAPI/blob/7fac6b15bcfe5ea55c18c9eaec8e5b7e6457d974/internal/runtime/executor/codex_executor_stream.go#L49-L112)，[用完整 JSON 构造 POST](https://github.com/router-for-me/CLIProxyAPI/blob/7fac6b15bcfe5ea55c18c9eaec8e5b7e6457d974/internal/runtime/executor/codex_executor_request.go#L149)。[CPA 的计时](https://github.com/router-for-me/CLIProxyAPI/blob/7fac6b15bcfe5ea55c18c9eaec8e5b7e6457d974/internal/runtime/executor/helps/usage_helpers.go#L534-L547)始于上游传输前，覆盖连接、上传、转发和等待。AF [首个流事件](../../../llm_providers/src/llm_providers/responses/stream.py#L882)与 CPA 的首个有效输出口径不同。

### 上行流量与响应时间

在同一任务继续运行时，只读取活动物理网卡的累计发送字节。三个重叠采样窗口共 280 个点，采样间隔约 1.3 至 2.3 秒。只统计时间连续的一份采样，重叠段不相加。表内时间按本地时钟，取持续上行末段最后一个采样点，首输出时刻按 CPA 时间戳加 TTFT 估算。

| 请求序号 | AF 请求体 | CPA 开始 | CPA TTFT | 持续上行末点 | 首输出约 | 末点至首输出 |
|---|---:|---|---:|---|---|---:|
| 62 | 17.805 MiB | 14:17:16.463 | 196.849 秒 | 14:20:25.786 | 14:20:33.312 | 7.5 秒 |
| 63 | 18.698 MiB | 14:20:45.924 | 182.185 秒 | 14:23:40.671 | 14:23:48.109 | 7.4 秒 |

第 62 次开始约 21 秒后才取样。两次之间的 18.45 秒上行均值约 2.84 KiB/s。第 63 次输入 200,256 Token，其中 199,255 命中缓存。14:20:45.785 至 14:23:40.671 全机累计发出 20.43 MiB，平均 119.6 KiB/s，后续 11.55 秒降到 2.45 KiB/s。网卡计数含其他进程、协议开销和可能的重传。没有抓包，未记录单请求上传完成时间。两次相近的变化支持优先查大请求上行，不能直接把约 175 秒全部归给上传，也不能定位是哪一段在限速。

### 可比公开记录

- [Codex #52555](https://github.com/openai/codex/issues/52555) 报告用户在同一模型、同一提问下，即使长会话缓存命中 99.73%，首输出仍耗时 42.33 秒，新会话为 2.92 秒。[Codex #60831](https://github.com/openai/codex/issues/60831) 的两个近等体积请求等待响应头的时间分别约 109 秒和 16 秒。动态因素仍然重要。
- [Magpie 的一组代理记录](https://github.com/yetone/magpie/issues/5560#issuecomment-7129306907) 中，大请求整包上传与增量发送的首输出中位数为 111.8 秒与 5.2 秒。另一位用户[报告相似现象](https://github.com/yetone/magpie/issues/5560#issuecomment-7479282510)后[更正了上传时长归因](https://github.com/yetone/magpie/issues/5560#issuecomment-7479425446)。这些报告不能作为 AF 的提速预测。
- [CPA #9027](https://github.com/router-for-me/CLIProxyAPI/pull/9027) 的作者在高往返时延链路测试相同图片请求，切换 HTTP 协议后耗时有差异。版本和网络不同，未在本机复验。[Codex #63861](https://github.com/openai/codex/issues/63861) 则记录了明确的 429 与重试等待。此次没有同类日志。

要区分传输与服务端调度，需要同一请求在代理出口的发送完成、上游响应头和限流信号，结合首个有效输出核对。若中间还有转发代理，单次本地写入完成也不能证明远端已收齐。以上观察不改变当前图片预算。

### 同一代理的独立上传测量

2026-12-20 14:37 至 14:43（UTC+8）。本机 CPA、系统 HTTP 代理和测试工具均指向同一个本地代理。使用 Go 1.26.8 标准库经 HTTP CONNECT 新建 TLS 连接，验证证书，按实际协商协议分组。只把合成随机字节发往 [Cloudflare 官方测速服务](https://developers.cloudflare.com/network-quality/reference/measurement-endpoints/)，请求为 `POST /__up?bytes=N`，无凭据、对话或图片。没有调用新模型、切换节点或绕过系统代理。

普通测速域名的两次 1 MiB 请求均协商成 HTTP/1.1，耗时 13.97 和 12.86 秒。下表统一用支持两种协议的 `h3.speed.cloudflare.com`，均返回 200，返回的边缘站点标识相同。时间从发起请求到读完响应，含建连。小样本按顺序列出，不据此排名。

| 单次上传 | HTTP/1.1 秒 | HTTP/2 秒 | 观测条件 |
|---|---|---|---|
| 1 MiB | 14.36 | 14.58 | AF 有并行流量，分别约 71 和 70 KiB/s |
| 768 KiB | 7.17 | 9.41 | 相邻背景上行约 87 KiB/s |
| 512 KiB | 2.38 | 9.50 | 网卡流量降低后，先测 HTTP/2，后测 HTTP/1.1 |
| 512 KiB | 5.41、2.46 | 6.32、2.68 | 背景流量恢复，顺序为 1、2、2、1 |

- 在 1 MiB HTTP/2 样本中，连接就绪、请求写入完成、收到首字节分别在 0.88、12.94、14.58 秒。HTTP/1.1 样本约 1.18 秒即写完，但到 14.35 秒才收到首字节。写给本地代理可能先进入缓冲区，[客户端写完](https://pkg.go.dev/net/http/httptrace#ClientTrace)不代表远端收到。
- 通过同一代理访问 ChatGPT 公开首页的无认证 HEAD 请求与测速端点均观察到 HTTP/2 初始流窗口 65,536 字节。测速时可见窗口更新。[窗口大小会改变](https://www.rfc-editor.org/rfc/rfc9113.html#section-6.9.2)，不能把首页参数当成实际推理请求的窗口，更不能仅凭初始值断定限速。
- 本机到局域网网关 8 次均收到响应，2 至 3 毫秒。测试前后网卡收发错误与丢弃计数为零。这只覆盖本地一跳及网卡自身。测试时有真实任务并行，测量也可能影响同期任务。不同域名可能经不同线路，未做直连、换节点或运营商对照。
- 第 67 次 AF 请求约 21.94 MiB，CPA 首输出约 259 秒。按 1 MiB 样本的有效速率，传输这一级别的数据就可能需要数分钟。慢上传可以在 CPA 和 Codex 之外复现，现有证据支持优先排查经代理的上行路径。未证实固定速率上限，也不足以断言某个节点、运营商或协议是唯一原因。

### 日常请求与工具图片重传

2026-12-20 只读复查。同一台机器，同一返回模型 GPT-6.3 Astra。筛选日用环境与隔离 dev 的 Bridge 日志中 `llm_stream_done` 记录，取输入 Token、[序列化请求长度](../../../llm_providers/src/llm_providers/request_witness.py#L254)和 AF 收到首个流事件的时间。下表后三列均为中位数。首个流事件不等同于 CPA 的首个有效输出。

| 范围 | 完整请求 | 输入 Token | 请求体 | 首个流事件 |
|---|---:|---:|---:|---:|
| 12 月 16 至 19 日，日用 AF 的三个会话 | 467 | 194,085 | 1.00 MiB | 7.31 秒 |
| 12 月 20 日活动任务，截至 16:56:30 | 100 | 196,487 | 18.38 MiB | 88.78 秒 |
| 其中前 16 次未带工具图 | 16 | 103,386 | 0.40 MiB | 5.68 秒 |
| 其中后 84 次带工具图 | 84 | 200,534 | 18.91 MiB | 146.81 秒 |

按输入及缓存 Token 相同、结束时刻相差不到 3 秒唯一匹配，日用 465 次和本次 100 次均对应同一 CPA 凭据。另两次日用请求无法唯一匹配。当天凌晨另一次桌面验收中，15.97 MiB 的请求等了 16.27 秒。活动任务中六次 15 至 16 MiB 的请求等了 85 至 179 秒。两个时段缺少可比的独立测速，输入内容、时间和使用方式也不同，无法从以上样本分离网络变化与产品变更的各自贡献。

按活动会话前 101 次请求准备记录中的段和条目数还原图片，排除未完成计量的第 37 次。以工具调用和结果内序号唯一识别一次产出的图片，并与工具结果哈希核对。按媒体类型前缀与 Base64 长度估算图片占用。

- 72 个工具图片项中 68 个来自命令，3 个来自电脑工具，1 个来自图片查看。按内容哈希去重有 63 种。相同工具图片项随历史累计出现 1,765 次，其中 1,693 次是再次携带，单项最多出现 45 次。
- 100 份请求体共 1,539.60 MiB。工具图首次出现约 56.74 MiB，再次携带约 1,409.71 MiB，后者占全部请求体的 91.56%。其中 18 份只有旧图，没有新增工具图。此处统计 [AF 的内联图片](../../../llm_providers/src/llm_providers/multimodal/adapter.py#L71)，代理转发后的实际线上字节未单独计量。
- 95 次请求的历史前缀为 [`strict_extension`](../../../llm_providers/src/llm_providers/request_witness.py#L115)，这仅描述前缀关系。[请求构造](../../../llm_providers/src/llm_providers/responses/request.py#L238)仍传完整投影。原基线 `383f30c6` 也会重传，超过 10 张时通常清到 4 张。现有策略允许更多图片留在历史，因而可能放大传输成本。未运行旧策略实战对照。
- [提示词缓存](https://developers.openai.com/api/docs/guides/prompt-caching/)复用已计算的前缀。[Responses 增量续接](https://developers.openai.com/api/docs/guides/websocket-mode/)允许只发新条目，但要求端到端支持。当前代理 HTTP 路径不满足这一前提。以上只记录问题与候选方向，不替换已确认方案。
