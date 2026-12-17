# 业务流程 · 从操作追到结果

先找用户最后能确认的那一步，再看下一个模块应该拿到什么。职责与数据源见[所有权表][ownership]，遇到缺口或重启见[恢复路径][recovery]。下文的流程只覆盖各自标明的入口。

## 用户发一句话，后来又改了主意

假设用户从桌面发送“整理照片”，随后补充“只看今年”。要核对的是两条输入各自交给了谁、哪次模型请求使用了它们、已经发生的操作能否撤销。

```mermaid
sequenceDiagram
    participant U as 聊天窗口
    participant B as Bridge 收件服务
    participant R as 执行调度与输入缓冲
    participant J as 会话写入方
    participant C as Conversation
    participant M as 模型与工具
    U->>B: 提交原消息身份和内容
    B->>R: 查重后交给执行
    R->>J: 请求持久化带执行归属的输入
    J-->>B: 已保存的收件事实
    B-->>U: 返回实际归属
    R->>C: 向执行者提供待处理输入
    C->>J: 记录本次采纳
    C->>M: 组装请求并开始处理
    U->>B: 提交另一条补充
    alt 原执行仍可接收
        B->>R: 交给本轮，保留新消息身份
    else 已关闭接收
        B->>R: 交给后继执行
    end
    R->>J: 按实际归属保存补充
    Note over C,M: 已派发的操作另查结果
    M-->>C: 输出片段或工具结果
    C->>J: 保存相应业务记录
    R-->>U: 由 Bridge 传递运行变化
```

图中首条输入走初次提交成功路径，省略重复请求、审批和多次模型往返。图示的是职责交接，网络回包可能晚于服务端采纳。补充仍要经历独立收件和采纳，中断时可以停在收件之后。新消息的到达也不保证上一个工具能被叫停。

| 想知道什么 | 从哪里查起 | 下一处交接 |
| --- | --- | --- |
| 用户发了几次 | [本地草稿与提交][frontend]区分气泡、提交和重试 | [Bridge][bridge]核对会话创建身份、消息 ID 与请求内容，同一个 HTTP 请求 ID 只能追一次网络请求 |
| 哪次执行负责 | [收件与恢复][persistence]查可复用回执，必要时查未确认状态 | [调度][execution]决定插话截止和执行交接，回执中的实际归属可以和客户端提议不同 |
| 模型用到了哪些条件 | [活动输入和采纳][semantics]按执行查检查点 | [对话循环][conversation]合并新材料，[提示装配][prompts]和[上下文预算][context]决定最终提供给[模型适配层][providers]的内容 |
| 文件动过没有 | [工具与审批][tools]核对操作身份、批准与派发 | 分别查[文件写入][files]或[进程结果][command]。被批准、已启动、进程退出、用户目标完成各自需要证据 |
| 为什么看到两段回复 | 按[回复归属][semantics]找各段对应输入，核对[过程与最终答复][display] | [桌面投影][frontend]按轮组织过程，终态另由[通知服务][notifications]复核是否需要提示 |

## 同样是发起对话，入口改变了什么

| 场景 | 业务流程与关键分界 |
| --- | --- |
| 应用刚打开，用户先打了一句话 | [窗口出现][desktop] → [确认启动目标][startup] → 带目标提交 → 按原请求查证。启动时明确新建的请求丢失响应后，查不到旧记录也不能据此再建一个会话 |
| QQ 私聊发来文字、语音或文件 | [原绑定与临时收件][im] → 核对各来源的持久收件 → 必要时转写、合并或[导入附件][attachments] → 向目标会话收件 → 依据原输入逐段回到对应会话的 QQ 目的地 |
| 输入框点麦克风 | [单次识别][voice] → 写入当前草稿 → 用户提交时才进入普通发送或编辑路径。通话窗口另有拨号、会话通道和挂断清理 |
| 外部客户端调用兼容接口 | [请求解码与会话选择][bridge] → 无指定会话时用客户端历史构造临时会话，有指定会话时校验并沿用本地持久历史 → 按请求选择流式或汇总回包 |
| 用户编辑、停止或继续 | [编辑][persistence]先复核目标再改写活动历史。[停止][execution]针对执行并等待结算。显式继续另起执行，沿直接来源关系核对输入。三者都不能替代收件重试 |

## 什么会在用户没有继续输入时发生

| 用户看到的结果 | 如何产生 | 何处可能只完成一半 |
| --- | --- | --- |
| 到点自动生成日报 | [定时任务][schedule]冻结触发记录与目标 → 提交执行 → 跟踪终态 → 按设置通知已绑定目的地 | 计划耗尽时最后一次执行仍可排队，执行完成时各目的地未必送达 |
| 收到待办提醒 | [待办与提醒][schedule]领取本次到期记录 → [选定并冻结去向][semantics] → 写入提醒并按策略通知 | 固定提醒已落地后，附加的助手回复仍可能失败 |
| 桌宠主动分享 | [陪伴服务][companion]在唤醒时判断是否开展活动 → 内心会话执行 → [投递][im]将内容写到目标会话，按条件发送到 QQ | 目标会话写入成功与外部投递成功分开记录，分享也不等于用户本人说过这些话 |
| 响了一声却没见气泡 | [通知事实与策略][notifications] → 准备展示内容 → 声音信号和窗口展示分别处理 | 声音机会、领取、实际展示、关闭、记忆投影分开核对 |
| 旧对话里的内容后来被提起 | [观察与记忆维护][memory] → 后续请求检索与过滤 → [动态材料][prompts] | 也可能是[原文搜索][history]或当前对话上下文。要核对来源，不能仅凭回答推断已经形成长期记忆 |

## 数据、能力和版本如何变更

- **配置模型或切换人格**。从[设置写入与生效][config]分别进入[模型选择][providers]和[人格切换][companion]。核对作用范围是默认值、已有会话还是一次请求，再看当轮采用的快照。
- **让模型处理文件或使用在线能力**。先确认[附件与引用][attachments]、[工作区访问][files]或[在线服务][external]的前提。模型能看到入口、产生调用、获得许可和拿到可用结果可能发生在不同阶段。
- **改变桌宠外观**。[模型导入与选择][pet]经过本机资源管理，再由桌宠窗口加载与渲染。主窗口中的预览、已保存的选择和运行中的形象要分别核对。
- **更新能力或换电脑**。产品 [Skill 与 Guide][skills]可在不换安装包的情况下更新。[覆盖安装][build]改变可执行版本，[数据迁移][migration]改变选定的用户数据。验证其一不能证明另外两项成功。
- **反馈故障**。从[诊断证据][diagnostics]核对实例、记录范围、选择与遗漏。需要复现时，再选择[开发入口][dev]或[评测][evaluation]，注明替身与真实使用的差别。

[ownership]: ownership.md
[recovery]: recovery.md
[frontend]: topics/frontend-state.md
[bridge]: topics/bridge.md
[persistence]: topics/session-persistence.md
[execution]: topics/execution-lifecycle.md
[semantics]: topics/session-semantics.md
[conversation]: topics/conversation.md
[prompts]: topics/prompts.md
[context]: topics/context.md
[providers]: topics/providers.md
[tools]: topics/tools-approvals.md
[files]: topics/session-workspace.md
[command]: topics/command-runtime.md
[notifications]: topics/notifications.md
[desktop]: topics/desktop-runtime.md
[startup]: topics/data-access-performance.md
[im]: topics/im.md
[attachments]: topics/attachments.md
[voice]: topics/voice.md
[schedule]: topics/scheduling.md
[companion]: topics/companionship.md
[memory]: topics/memory.md
[history]: topics/history-access.md
[config]: topics/configuration.md
[external]: topics/external-services.md
[pet]: topics/pet.md
[skills]: topics/skills.md
[build]: topics/packaging.md
[migration]: topics/migration.md
[diagnostics]: topics/diagnostics.md
[dev]: topics/development.md
[evaluation]: topics/evaluation.md
[display]: topics/reply-display.md
