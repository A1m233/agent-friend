# 职责与数据所有权

要改一个字段或加一个消费者，先找下面最接近的业务事实。**谁有权改变它，谁解释它，重启后还剩下什么**，这三件事经常分属不同模块。表中给的是维护入口，写入应走对应业务服务，避免直接操作它管理的文件。

默认数据位置由 [Python 路径入口][paths]和[桌面路径入口][shell-paths]解析，具体装配以 [Bridge 运行时][py:_assemble_runtime] 为准。用户数据、配置、凭据、日志、安装目录各自独立。更换测试数据根不会自动隔离其余位置，详见[配置来源][configuration]。

## 一条输入对应的多份事实

| 事实 | 谁维护，保存在哪 | 谁依赖它，何时需要再核实 |
| --- | --- | --- |
| 当前窗口里编辑的文字 | [草稿状态][drafts]和[启动输入][startup]按工作区、发送身份维护 | [聊天窗口][frontend]要区分尚未提交和已提交未确认。重启后不能靠本地预览恢复收件 |
| 会话创建身份与提交记录 | [SessionManager][py:SessionManager]协调变更，[JsonlSessionStore][py:JsonlSessionStore]保存会话日志 | [收件服务][py:SessionRequestService]查原请求，编辑和删除复核原目标。临时会话不具备同等的持久化保证，见[写入与恢复][persistence] |
| 会话列表、归档与变化提示 | [SessionMetadataStore][py:SessionMetadataStore]保存展示标题、归档和会话审批设置。[SessionDirectory][py:SessionDirectory]从日志与管理数据生成可重建的导航目录，[SessionCatalog][py:SessionCatalog]解析标题候选 | 目录进度与[详情修订号][py:SessionRevisionStore]独立。标题和排序不能证明原会话身份，也不能据此授权，见[历史与搜索][history] |
| 活动历史、可编辑原话、采纳与回复 | 日志记录输入和后续事件。[SessionRead][py:SessionRead]在同一版本解释活动范围，[执行输入查询][py:turn_inputs]根据执行关系组装任务 | 编辑、提醒、回复引用、通知分别选用[自己的查询][semantics]。索引可重建，不能独立改写历史 |
| 按执行提交的请求与启动创建记录 | [请求账本][py:SessionRequestStore]保存请求和创建占用等信息，位于 `session-requests` | 请求提交、定时派发和启动新建需要核实。查到请求登记仍要查日志里这条消息的收件，见[协议入口][bridge] |
| 正在进行的执行与增量 | 调度器持有进程内句柄，[运行监听器][py:ListenerRegistry]保存有限的事件窗口，已发布的业务事实另存会话 | 桌面、网页和订阅者按实例校准。实例更换后从持久历史重建可证明部分，见[执行生命周期][execution] |
| 用户实际看到了什么 | [消息展示存储][py:MessageExposureStore]接收界面报告，与普通文本写入、气泡展示回执分开 | 历史工具可核对展示证据，不能由此判定已阅读或同意。旧记录缺失时保留未知 |

## 模型、工具和文件之间的交接

| 事实 | 产生与持有位置 | 变更影响 |
| --- | --- | --- |
| 连接、默认模型和会话选项 | [设置与连接][configuration]维护可用配置，Bridge 解析当前连接。[会话模型服务][py:SessionModelService]处理已有会话的选择 | 首次引导、新建、重开、IM 控制和后台任务有不同取值时点，见[模型选择][providers] |
| 此次请求的模型输入 | [Conversation][py:Conversation]持有本次执行状态，[提示装配][prompts]提供材料，[上下文管理][context]选择前缀与可恢复检查点 | [模型适配][providers]按协议编码。回放、预算和用量要关联具体请求，不能拿界面文本替代 |
| 拟执行动作与审批答复 | 工具注册和对话层确定候选，[审批代理][py:ApprovalBroker]协调请求、模式和当前答复 | 桌面与 QQ 共享对应请求身份。审批通过后还要核对派发和结果，见[工具与审批][tools] |
| 副作用与命令状态 | 领域操作维护实际结果。[工具证据][py:ToolExecutionEvidenceStore]与事务恢复协调会话记录，命令运行时另管进程和资源 | 工具回包、操作是否发生、主进程终态和目录是否可释放分别判断，见[命令运行][command] |
| 附件原件与工作副本 | [附件库][py:AttachmentStore]持有草稿与原件，会话和请求持有引用。[工作区管理器][py:WorkspaceManager]维护工作目录及其身份 | 多条消息可能共用原件，编辑或删除后的[回收][assets]仍须核对其他引用。对工作副本的写入遵循[文件访问范围][files] |
| 可发现的 Skill 与实际激活内容 | [目录服务][py:SkillCatalogService]提供候选和本轮快照，[首方版本存储][py:FirstPartySkillStore]解析 Guide 的生效来源 | 桌面列表、模型看到的目录和已激活资源可能处于不同版本，见[Skill 更新][skills] |
| 在线服务返回的数据 | [各能力的适配器][external]解释平台响应，工具层保存具体调用结果 | 平台、宿主和模型分别持有不同证据。外部可见性或投递未知时，不能从自然语言回复补推成功 |

## 从一个会话扩展到后台与其他窗口

| 事实 | 维护方与持久化范围 | 消费方和失效条件 |
| --- | --- | --- |
| 人格和长期资料 | 人格目录与会话切换事件决定生效身份。[记忆库][py:SqliteMemoryStore]保存各类记忆、来源和有效性 | [人格与陪伴][companion]、[记忆召回][memory]按不同范围读取。编辑撤回、归档和永久删除对来源的处理不同 |
| 自主陪伴的唤醒和分享 | [CompanionshipStore][py:CompanionshipStore]维护运行安排与进展。内心活动正文另属会话日志 | 观察变化、分享操作和目标会话写入分开核实，不按最近一次唤醒时间推断发送成功 |
| 待办与定时请求 | [TodoStore][py:TodoStore]持有事项、提醒和到期记录。[ScheduledTaskStore][py:ScheduledTaskStore]持有任务版本、触发与执行跟踪 | [调度协调][schedule]决定派发，执行状态和渠道结果分别回填。变更计划不等于取消已开始的操作 |
| IM 绑定及跨会话投递 | [IMStateStore][py:IMStateStore]管理绑定状态。[跨会话投递账本][py:SessionDeliveryStore]按操作记录会话和 IM 进度 | [QQ 回复和主动投递][im]共用选定后的资格判定。IM 暂存和会话收件分别核实，普通回复、主动分享、待办和定时各自记录发送进度 |
| 通知与桌面提示 | [NotificationStore][py:NotificationStore]保存通知及展示变化。[窗口状态][notify-ui]合并版本，原生层消费声音信号 | [气泡确认][notice]依赖窗口及尝试身份，呈现后的记忆处理可单独重试 |
| 宿主、桌宠和通话 | [桌面宿主][desktop]管理本机服务与窗口。模型资源由[桌宠][pet]相关模块管理，通话控制由[语音服务][voice]协调 | 当前窗口状态、通话状态、会话日志互相校准。窗口关闭不能证明会话为空 |
| 安装内容与迁移进度 | [安装与更新][package]管理产品载荷，[Windows 迁移][migration]管理用户数据替换与恢复日志 | 重开时先分清哪一类事务尚未完成。诊断包只提供[选定范围的证据][diagnostics]，不能替代原账本 |
| 替换用户数据期间的写入 | [桌面维护准入][desktop-admission]协调本机窗口，独立进程通过[数据根许可][root-admission]与维护互斥 | 服务退出、独占数据和完成恢复分别核对。用户导入旧数据后，本机保留的任务和待投递记录需要重新确认执行资格 |

## 修改前怎么找完整影响面

例如改动“第一次发送如何确认”。先沿请求服务找创建记录和日志写入，再查桌面与 QQ 各自如何去重、界面如何处理迟到回执、后台恢复怎样核对未决操作。只在负责该事实的专题维护契约，其余入口引用它。对应条件可以从[不变量与反例][invariants]反查。

[paths]: ../../agent/src/agent/paths.py
[shell-paths]: ../../frontend/src-tauri/src/paths.rs
[py:_assemble_runtime]: ../../agent_bridge/src/agent_bridge/assembly.py
[drafts]: ../../frontend/src/stores/drafts.ts
[startup]: ../../frontend/src/stores/startupText.ts
[frontend]: topics/frontend-state.md
[py:SessionManager]: ../../agent/src/agent/sessions/manager.py
[py:JsonlSessionStore]: ../../agent/src/agent/sessions/store.py
[py:SessionRequestService]: ../../agent_bridge/src/agent_bridge/session_requests/service.py
[persistence]: topics/session-persistence.md
[py:SessionMetadataStore]: ../../agent/src/agent/sessions/metadata.py
[py:SessionDirectory]: ../../agent/src/agent/sessions/navigation/service.py
[py:SessionCatalog]: ../../agent/src/agent/sessions/catalog.py
[py:SessionRevisionStore]: ../../agent/src/agent/sessions/changes.py
[history]: topics/history-access.md
[py:SessionRead]: ../../agent/src/agent/sessions/reading/snapshot.py
[py:turn_inputs]: ../../agent/src/agent/sessions/reading/turns.py
[semantics]: topics/session-semantics.md
[py:SessionRequestStore]: ../../agent/src/agent/session_requests/store.py
[bridge]: topics/bridge.md
[py:ListenerRegistry]: ../../agent/src/agent/runtime/listeners.py
[execution]: topics/execution-lifecycle.md
[py:MessageExposureStore]: ../../agent/src/agent/message_exposure/store.py
[configuration]: topics/configuration.md
[py:SessionModelService]: ../../agent_bridge/src/agent_bridge/session_models.py
[providers]: topics/providers.md
[py:Conversation]: ../../agent/src/agent/conversation.py
[prompts]: topics/prompts.md
[context]: topics/context.md
[py:ApprovalBroker]: ../../agent/src/agent/approvals/broker.py
[tools]: topics/tools-approvals.md
[py:ToolExecutionEvidenceStore]: ../../agent/src/agent/sessions/tool_execution_evidence.py
[command]: topics/command-runtime.md
[py:AttachmentStore]: ../../agent/src/agent/attachments/store.py
[py:WorkspaceManager]: ../../agent/src/agent/session_workspaces/manager.py
[assets]: topics/attachments.md
[files]: topics/session-workspace.md
[py:SkillCatalogService]: ../../agent/src/agent/skills/service.py
[py:FirstPartySkillStore]: ../../agent/src/agent/skills/first_party_updates/store.py
[skills]: topics/skills.md
[external]: topics/external-services.md
[py:SqliteMemoryStore]: ../../memory/src/memory/store/sqlite_store.py
[companion]: topics/companionship.md
[memory]: topics/memory.md
[py:CompanionshipStore]: ../../agent/src/agent/companionship/store.py
[py:TodoStore]: ../../agent/src/agent/todos/store.py
[py:ScheduledTaskStore]: ../../agent/src/agent/scheduled_tasks/store.py
[schedule]: topics/scheduling.md
[py:IMStateStore]: ../../agent_bridge/src/agent_bridge/protocols/im/state.py
[py:SessionDeliveryStore]: ../../agent/src/agent/session_delivery/store.py
[im]: topics/im.md
[py:NotificationStore]: ../../agent/src/agent/notifications/store.py
[notify-ui]: ../../frontend/src/stores/notifications.ts
[notice]: topics/notifications.md
[desktop]: topics/desktop-runtime.md
[pet]: topics/pet.md
[voice]: topics/voice.md
[package]: topics/packaging.md
[migration]: topics/migration.md
[desktop-admission]: ../../frontend/src-tauri/src/maintenance.rs
[root-admission]: ../../runtime_config/src/runtime_config/maintenance.py
[diagnostics]: topics/diagnostics.md
[invariants]: invariants.md
