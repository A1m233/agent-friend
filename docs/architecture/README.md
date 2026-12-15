# 架构知识库

**第一次接手**，从[系统全景与模块依赖][system]看窗口、桌面宿主、两个本地服务和 Python 包之间的关系。**排查具体问题**，可直接在下方的业务问题表中找到专题、代码和行为测试。

根目录放系统全景和六类跨模块知识，`topics/` 存放业务专题。**从代码开始读**，先查模块 README。已有改动时，可用[检查计划][dev]反查引用了这些代码的页面。

## 按六类知识查全局

| 入口 | 适合回答的问题 |
| --- | --- |
| [业务流程][flows] | 一条消息、一个定时任务、一次主动分享怎样从触发走到用户可见的结果？ |
| [领域概念与身份][concepts] | 消息、轮次、执行、模型请求、回复段分别用什么识别？哪些版本和游标能比较？ |
| [职责与数据所有权][ownership] | 谁有权改变一项状态？状态写在哪里，哪个窗口或后台任务会读它？ |
| [业务不变量][invariants] | 哪些结果在重试、并发、乱序或重开时仍须成立？用哪个反例检验？ |
| [失败、恢复与兼容][recovery] | 操作在哪一步失去确认？依据什么恢复，什么时候应该停止？ |
| [性能与资源约束][performance] | 哪些开销会随有效工作量增长？怎样识别无关历史、重复读取和资源占用？ |

**专题负责说明具体行为和例外**，全局页保留跨模块关系、判断依据和指向专题的链接。下表覆盖当前产品主路径、开发验证和交付链路。测试链接便于核对既有行为，不能单凭链接推定某个平台或在线服务已经实测。

## 按业务问题查专题

### 打开应用、设置与连接

| 用户问题 | 查阅入口 |
| --- | --- |
| 再点一次应用会怎样？哪个进程管理窗口、服务、自启和退出？ | [桌面运行时][desktop] |
| 设置已保存，为什么窗口和下一次请求读到的内容不同？ | [首次设置、配置与凭据][config] |
| 切窗后消息去了哪里？重开时恢复哪些状态？ | [前端状态与多窗口][frontend] |
| 连接断开后用什么补回进度？两套对话协议怎样选择会话？ | [Bridge、协议与推送][bridge] |
| 气泡已显示，首条输入还在等什么？什么情况下需要读完整历史？ | [启动与数据读取][cost] |
| 桌宠跨屏、点击穿透、模型导入、气泡定位由谁负责？ | [桌宠与气泡][pet] |

### 发消息、执行与查历史

| 用户问题 | 查阅入口 |
| --- | --- |
| 收件响应丢失，能否重发？编辑和删除中断后还剩什么？ | [会话写入与恢复][persistence] |
| 插话影响哪次回复？编辑、提醒和结果通知各查哪条输入？ | [输入、轮次与业务查询][meaning] |
| 排队、运行、停止、结束和显式继续如何交接？ | [执行生命周期][execution] |
| 一轮为什么有多次模型请求，何时结束工具往返？ | [Conversation 对话循环][conversation] |
| 流式回复里的文字为什么会被替换或收起？重开后还能定位原文吗？ | [助手回复、执行过程与链接][display] |
| 归档后还搜得到吗？历史展示、读取和已读有什么区别？ | [会话目录、搜索与访问][history] |
| 为什么附件能预览，模型却看不到？删除后何时回收？ | [附件、文字引用与图片交付][attachments] |

### 模型、工具与记忆

| 用户问题 | 查阅入口 |
| --- | --- |
| 切换模型后哪次请求生效？流式重试、能力与用量怎么判断？ | [模型连接与提供方][providers] |
| 本次模型请求里有哪些人格、记忆、技能、工具和动态材料？ | [提示与输入装配][prompts] |
| 为什么历史里有原文，下一次请求只剩摘要？ | [上下文预算与压缩][context] |
| 点了允许，操作到底执行了吗？ | [工具与审批][tools] |
| 进程退出后为什么仍未释放工作目录？ | [命令运行与结果确认][commands] |
| 授权可以看哪些文件？修改、冲突与本机应用启动怎么看？ | [会话工作区、文件与桌面应用][files] |
| Skill 已更新，当前对话用的是哪份资源？ | [产品 Skill 与内置指南][skills] |
| 过去说过的内容为什么会被想起，怎样核实来源与纠正结果？ | [长期记忆][memory] |

### 主动行为、任务与外部渠道

| 用户问题 | 查阅入口 |
| --- | --- |
| 换人格后什么会改变？自主唤醒、内心活动和分享如何衔接？ | [人格与自主陪伴][companion] |
| 定时执行和待办提醒如何触发、补做和投递？ | [调度、定时任务与待办][schedule] |
| 有结果却没提示，或有声音却没气泡，应该查哪份回执？ | [通知、展示与提示音][notice] |
| QQ 绑定到了哪个会话，连续消息、引用和不同类型的回复怎么发？ | [IM 与会话投递][im] |
| 输入框转写、实时通话和 QQ 语音走哪条路径？ | [语音输入与通话][voice] |
| 搜索、网页、地点、天气或社交互动返回成功，可以证明什么？ | [在线查询与社交服务][external] |

### 数据维护、交付与验证

| 用户问题 | 查阅入口 |
| --- | --- |
| 跨设备迁移了什么？中途退出后能否安全恢复？ | [Windows 数据迁移][migration] |
| 覆盖安装、独立指南更新和产品版本查询各在什么时候生效？ | [构建、安装与更新][package] |
| 反馈里的日志、会话片段、附件和崩溃证据能说明什么？ | [诊断与导出][diagnostics] |
| 怎么确认当前运行的是哪份源码，哪些结果适用于安装版？ | [开发与验证环境][dev] |
| 行为评测、记忆评测和回放能支持哪些结论？ | [评测与回放][evaluation] |

## 怎样从一个现象查到责任模块

**跨专题怎么查？** 例如排查“启动时发送一次，重开后像是发了两次”，先在[启动专题][cost]区分本地气泡和实际提交，再到[会话写入][persistence]核对同一请求的收件记录，最后到[轮次专题][meaning]查实际采纳和回复归属。仅凭两个气泡无法判断执行了几次。

**没有对应专题时**，从实际入口追到写入方，再沿同一份数据找到读取方和失败路径。对照[已交付需求][requirements]和行为测试确认约束。只在某页提到一个模块，不能据此推定该模块的全部业务都已覆盖。

## 什么值得长期维护

判断一条知识是否值得收录，可以问两个问题。更换内部实现之后，哪些行为仍要成立？另一个模块如果不知道这件事，可能做出什么错误选择？

全局页按知识类别维护，专题按业务需要取舍，不要求每页填写六栏。内部算法与局部状态留在源码和测试中。历史需求保留当时的目标和实测结果，[经验记录][lessons]保存可复用的排查方法，[问题记录][issues]跟踪尚未解决的缺陷。

### 同一条知识写在哪里

以“新消息还能否加入当前执行”为例。[执行生命周期][execution]解释服务端何时关闭接收、怎样交给后继。[领域概念][concepts]说明如何识别这两次执行。[桌面状态][frontend]说明如何按回执校准气泡。它们共享判定依据，各自只维护本领域的结果。改变截止条件时，核对另两页和实际消费者，仍然正确的说明可以保留。

模块 README 负责从目录找到代码、运行方式和相关专题。接口前提、局部算法的原因和特殊分支放在实现附近。随配置变化的名单、阈值和完整参数表优先指向声明或测试。对用户承诺的限制要写清适用条件。历史资料仅解释当时的选择。

## 变更时怎么维护

- **复用已有约定。** 新消费者先对照现有入口的适用条件，验证它能回答自己的问题。实现细节变化、跨模块约定不变时，运行相关回归即可。
- **更新已有专题。** 职责、公共入口、适用范围或例外变化时，一起查找受影响的调用方、说明和测试。在负责该事实的页面修改一次，其他页面链接过去。若跨域关系、身份、异常处置或成本边界也改变，更新相应的全局入口和受影响的图。入口废弃时移除旧指引，合并或移除专题时同步修正导航和引用。
- **新增专题。** 遇到已有页面无法解释的独立业务流程，先用代码和行为证据核实交接点。以维护者能认出的业务问题命名，在 `topics/` 新增专题并接入对应业务分组。给出实际入口、容易出错的边界及可复查的验证。仅有设想时先留在需求中，不预建空页面。

### 从改动反查说明

在项目根目录按[交付规则][delivery]运行 `scripts/check/run.ps1 --plan` 或 `./scripts/check/run.sh --plan`。查看 `architectureImpact`，先读直接引用变更定义的页面，再看仅引用同一文件的页面和相关模块 README。[反查实现][py:architecture_impact]使用工作树里的现行引用和基线到当前内容的差异。尚未登记的新消费者、通过配置选中的实现、未改动的上层入口都可能不在结果中。

例如最近真人输入的定义发生变化时，需沿[业务查询][meaning]追到[待办投递][schedule]，核对待采纳的真人收件、定时消息和重试时已冻结的去向。即使投递函数本身没有改动，也要复核这一场景。同一文件被多篇引用，只核实与本次变化有关的行为。

### 说明与实现有冲突时

先确认版本、用户场景和前置条件相同。看已确认的业务目标要求什么，再沿当前代码和可复现用例核对实际结果。特别注意旧数据、失败恢复等合法例外。

- 行为已按新要求交付，说明仍指向旧入口时，更新说明和引用。
- 现行要求仍成立，代码却破坏了它时，保留约束，用反例定位实现偏离。
- 各模块都遵守约定，合起来仍达不到用户目标时，指出缺失的职责或交接条件。证据不足时写明还缺什么，暂不把推测写成现行规则。

## 维护示例（Few-shot）

下面用三个例子展示判断方法。它们不穷举业务场景，也不规定新页面的写法。具体业务约束以相应专题为准。

### 复用现有约定 · 新的通知界面要显示本次任务

用户发出“整理照片”，随后补充“不要动原图”。若补充刚收件就中断，它会影响最近真人交互，但不能直接列为这次执行已采用的条件。沿[通知任务归属][meaning]复用执行与采纳事实，对照“中断前未采纳”和“继续后已采纳”。若原入口足够，补消费者回归即可。

### 局部修改 · 更换历史页的内部缓存

固定页大小和输出，增加无关历史，再检查缓存命中、失效和历史改写后的结果。若分页语义和[读取成本边界][cost]保持不变，专题无需跟着缓存实现改写。如果改成由各调用方主动清除缓存，失效责任就变了。此时应更新原专题，并复核现有调用方。

### 新增专题 · 支持批量导出中断后继续（假设场景）

假设产品新增可跨重启继续的批量导出。用户关心“重启后会不会重复导出已经完成的文件”。如果任务服务记录进度、文件模块发布结果、桌面提供重试入口，就要约定哪一步算完成，以及文件已写出但进度尚未保存时由谁核实。功能交付时可按“批量导出与恢复”单独成页，链接发布与恢复入口，用中断前后的对照验证，再登记到对应业务分组。

## 引用与验证

本目录用单行 Markdown 引用定义链接仓库内文件。正文可写 `[写入与恢复][persistence]`，在页末声明 `[persistence]: topics/session-persistence.md`。对需要随改名检查的 Python 公共入口，引用名用 `py:函数名` 或 `py:类名.方法名`，路径指向直接定义它的文件。

实际运行 `scripts/check/run.ps1` 或 `./scripts/check/run.sh` 时，按计划选择阶段。`--plan` 只列计划与线索，不能代替验证。

- [引用与导航检查][py:check_references]检查声明的文件及 Python 定义。从本页沿正文使用的引用链接应能到达每篇说明。只有页末定义、示例代码或彼此互链的孤立页面均不算接入导航。
- [工作区依赖图][py:check_workspace]以成员清单为准，失配时打印可替换的完整图块。手绘的运行关系和可选路径仍由维护者核对。
- [图表语法][py:check_diagrams]使用前端安装的 Mermaid 解析器。默认检查涉及架构文档、运行前端阶段或已有前端依赖时，都会解析现有图表。首次需要时按[脚本说明][scripts]安装前端依赖。其他环境若跳过会明确提示。图能解析仍须核实箭头、时序和例外。

日常开发遵循[编码设计规则][coding]。需要独立审视一条流程、一组变更或整个项目时，明确请求架构审计，或调用 [`$audit-agent-friend-architecture`][audit]。审计只读，返回证据、影响和未覆盖范围。

[system]: system-map.md
[flows]: flows.md
[concepts]: concepts.md
[ownership]: ownership.md
[invariants]: invariants.md
[recovery]: recovery.md
[performance]: performance.md
[desktop]: topics/desktop-runtime.md
[config]: topics/configuration.md
[frontend]: topics/frontend-state.md
[bridge]: topics/bridge.md
[cost]: topics/data-access-performance.md
[pet]: topics/pet.md
[persistence]: topics/session-persistence.md
[meaning]: topics/session-semantics.md
[execution]: topics/execution-lifecycle.md
[conversation]: topics/conversation.md
[display]: topics/reply-display.md
[history]: topics/history-access.md
[attachments]: topics/attachments.md
[providers]: topics/providers.md
[prompts]: topics/prompts.md
[context]: topics/context.md
[tools]: topics/tools-approvals.md
[commands]: topics/command-runtime.md
[files]: topics/session-workspace.md
[skills]: topics/skills.md
[memory]: topics/memory.md
[companion]: topics/companionship.md
[schedule]: topics/scheduling.md
[notice]: topics/notifications.md
[im]: topics/im.md
[voice]: topics/voice.md
[external]: topics/external-services.md
[migration]: topics/migration.md
[package]: topics/packaging.md
[diagnostics]: topics/diagnostics.md
[dev]: topics/development.md
[evaluation]: topics/evaluation.md
[requirements]: ../requirements/README.md
[lessons]: ../lessons/README.md
[issues]: ../issues/README.md
[audit]: ../../.cursor/skills/audit-agent-friend-architecture/SKILL.md
[coding]: ../../.cursor/rules/coding-design.mdc
[delivery]: ../../.cursor/rules/dev-workflow.mdc
[py:architecture_impact]: ../../scripts/check/architecture/impact.py
[py:check_references]: ../../scripts/check/architecture/references.py
[py:check_workspace]: ../../scripts/check/architecture/workspace.py
[py:check_diagrams]: ../../scripts/check/architecture/diagrams.py
[scripts]: ../../scripts/README.md
