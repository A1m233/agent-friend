# 领域概念与身份

同一句“上一条消息”，在编辑、提醒、模型历史和结果通知里有四种答案。先问需要识别哪个对象，再选身份和证据。字段名以对应协议为准。

## 会话、执行与消息的关系

```mermaid
flowchart TD
    S["持久会话"] --> T["逻辑轮次 · 用于组织展示"]
    T --> R["执行实例 · run_id"]
    R --> I["接收的输入 · 消息 ID"]
    R --> A["采纳记录 · message_ids"]
    A -.->|"核对具体原话"| I
    R --> M["模型请求 · 一次执行可有多次"]
    M --> L["助手回复段"]
    M --> C["工具调用"]
    C --> O["工具结果"]
    N["继续执行 · 新 run_id"] -.->|"source_run_id"| R
    N -.->|"可能采纳此前未处理的输入"| I
```

图示普通持久对话中的关联。逻辑轮次由业务关系组织，不能假设有独立持久化的轮次主键。模型也可能只输出文本或只请求工具。旧历史、显式继续和系统触发的解释见[输入与轮次][semantics]。

| 要区分的对象 | 实际含义与查证方法 |
| --- | --- |
| 会话、会话创建身份、会话标题 | 桌面输入的 `threadId` 对应会话 ID。删除后可以出现同 ID 的新会话，有创建身份条件的路径还要核对原创建时间。标题可改且会重名，不能替代身份。[写入与恢复][persistence] |
| 逻辑轮次、执行、模型请求 | 用户视角的一轮可以包含多条插话和回复段。一次运行由调度器管理，显式继续另建执行。执行内部可多次采样、执行工具和组织下一次请求。[执行交接][execution]、[对话循环][conversation] |
| 建议执行 ID、实际接收方、实际采纳方 | 客户端 `runId` 是提议，回执 `ownerRunId` 给出实际归属。新收件是否纳入某次执行还要对照 `input_applied`。继续执行可以采纳前次遗留收件。[收件协议][bridge] |
| 原话、收件、活动事件 | `user_message` 与 `user_input_received` 都可能承载用户原话。收件可以先于运行开始记录。被编辑失活的事件仍可能在原始日志里，活动查询和原始审计读到的集合不同。[历史访问][history] |
| 助手段、显示气泡、工具结果 | 助手段通过回复对象指向具体输入。工具结果按调用身份关联。QQ 可把一个回复拆成多个气泡，桌面也可合并展示过程，气泡数量不代表执行次数。[QQ 投递][im] |
| 一次网络请求、原业务请求、结果 | HTTP 请求 ID 关联一次请求的观测。响应丢失后重新核对是另一次网络请求，原消息、请求内容和目标身份仍需保留。[诊断][diagnostics] |

## 为什么同一条记录有几种版本和顺序

| 证据 | 能比较的范围 | 不要据此推断 |
| --- | --- | --- |
| 日志位置、事件时间、事件 ID | 在一份会话历史内按位置找最后一条符合条件的事件，时间用于描述发生时刻，ID 定位具体记录 | 时间唯一、时钟单调，或最大时间戳必然对应最后一条输入 |
| 运行时实例、执行事件序号、运行快照版本 | 在同一实例内按已应用到会话的事件位置补读，用版本避免旧快照覆盖新状态 | 换进程后旧游标仍有效，或已进入展示队列的事件一定刷新到了视图 |
| 会话修订号与历史分页边界 | `revision` 提示列表或详情变化，`history_epoch` 参与判断旧分页能否接续 | 列表有更新就意味着旧页一定失效，或运行事件序号可作历史游标 |
| 通知账本游标、通知版本、展示尝试 | `cursor` 对应账本增量，`version` 对应单项状态，`attempt` 关联窗口领取 | 收到推送就能推进账本游标，或响过提示音就证明用户读过 |
| 产品版本、Guide 发布序号、已激活的包 | 宿主版本决定兼容范围，更新器选择可用发布，执行持有实际激活内容 | 最新发布一定已经在本轮生效，或相同入口文本必然对应相同资源 |

相关入口见[运行补读][bridge]、[前端状态][frontend]、[通知呈现][notifications]和[产品 Skill][skills]。

## 业务名词中的同名与近义

| 概念组 | 边界与归属 |
| --- | --- |
| 历史、模型上下文、摘要 | 历史供检索和展示，当前请求按采纳与预算选择材料，压缩检查点服务于后续请求。界面仍看得到的原文可能不在本次模型输入里。[上下文][context] |
| 人格、用户与记忆 | 人格决定扮演身份。当前本地用户的 Core 用户资料、按人格区分的关系、普通语义事实和情节各有范围。切换人格不等于换了一套用户数据。[人格][companion]、[记忆][memory] |
| 原文、情节、语义事实 | 会话记录原话，情节保存经历，语义事实表达可随时间变化的陈述。搜到原话不代表已抽取，永久删除会话也不必然删除已形成的记忆。[召回与撤回][memory] |
| 附件草稿、原件、会话引用与工作副本 | 每次上传有独立草稿，相同字节可共用原件。会话持有引用，工具可在工作区处理副本。一个引用消失不证明原件已可回收。[附件][attachments]、[工作区][files] |
| 提议、审批、派发与完成 | 工具调用提出动作，审批允许继续，派发意味着开始尝试，完成要看结果或领域回执。进程退出和释放资源还有不同证据。[工具][tools]、[命令][command] |
| 定时任务、待办、单次触发 | 定时任务提交请求，待办承载事项及其状态，提醒可以到期。计划可反复触发，每次触发有独立身份。计划耗尽与最后一次执行完成分开判断。[调度][schedule] |
| 绑定、目的地、投递、展示 | QQ 绑定确定外部会话与本地会话的对应，具体投递有其目的地和尝试记录。会话写入、外部接收、桌面展示都需独立核对。[IM][im]、[通知][notifications] |
| 桌面语音输入、语音通话、QQ 语音 | 转写草稿、实时通话会话、私聊附带的单次音频分别处理。普通转写成功不能证明通话的回调链路可用。[语音][voice] |
| 桌面实例、服务实例、窗口 | 同一桌面宿主可有多个窗口。主管的操作代次随启停操作变化，启动代次和实例身份标识实际进程，修订号用于排序快照。一次受阻的配置重启可以保留原进程。[桌面运行时][desktop] |

[semantics]: topics/session-semantics.md
[persistence]: topics/session-persistence.md
[execution]: topics/execution-lifecycle.md
[conversation]: topics/conversation.md
[bridge]: topics/bridge.md
[history]: topics/history-access.md
[im]: topics/im.md
[diagnostics]: topics/diagnostics.md
[frontend]: topics/frontend-state.md
[notifications]: topics/notifications.md
[skills]: topics/skills.md
[context]: topics/context.md
[companion]: topics/companionship.md
[memory]: topics/memory.md
[attachments]: topics/attachments.md
[files]: topics/session-workspace.md
[tools]: topics/tools-approvals.md
[command]: topics/command-runtime.md
[schedule]: topics/scheduling.md
[voice]: topics/voice.md
[desktop]: topics/desktop-runtime.md
