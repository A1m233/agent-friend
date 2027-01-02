# 桌面窗口、会话选择与前端状态

切到设置后，聊天仍能接收回复。重新加载主窗口后，已收件的消息可以从历史找回，输入框里还没发出的字可能已经丢失。判断一种状态能保留多久，先看它由哪个窗口维护，重开后又能从哪里读取。

## 一次导航会打开哪个窗口？

[桌面壳][desktop]管理原生窗口。[构建入口][entries]还包含开发导航、Live2D 调试和 Spine 试验页面。[窗口配置][windows]列出主要窗口，引导窗由[原生入口][setup-window]单独创建。各 WebView 有自己的 React 树、Zustand store 和模块缓存。

| 入口 | 窗口内的职责 | 如何与其他窗口配合 |
| --- | --- | --- |
| [chat 主窗口][chat] | 管理工作区导航、选中会话、历史和输入。切页时主窗口继续探测连接、同步会话并订阅审批。 | 发布当前会话，接收指向会话、设置或新对话的导航请求。 |
| [onboarding 引导窗][setup] | 读取待打开的步骤，探测连接，跟踪模型目录和运行凭据状态。 | 窗口显示时再取待处理步骤，完成时调用 `finish_onboarding`。 |
| [voice-call 通话窗][voice-main] | [通话状态][voice]由持有 RTC 客户端的窗口维护，处理拨号、挂断和静音。 | 其他窗口可交给原生层暂存拨号请求并打开通话窗，订阅 `voice://state` 并请求当前快照。聊天窗的[语音输入][dictation]单独向草稿提供转写。详见[语音输入与通话][voice-call]。 |
| [pet 与 bubble][pet] | 分别更新桌宠动作与气泡。气泡窗还维护[通知队列][notification]。 | 两窗各自接收 `agent://push`。通知另有变更信号、重连补查及带游标的快照，是否已展示需查[通知回执][notification-receipt]。 |

[工作区导航][nav]以 `target` 选择页面，`visitedTargets` 记录已访问的内容。聊天页始终在树中，设置、IM 接入、定时任务、待办和记忆检查器首次访问才加载，切换用 `Activity` 控制可见性。主窗口通过 `get_local_capabilities` 核对记忆检查器入口。打开其他页面可以保留 `currentSessionId`，侧栏只在聊天页高亮相应会话。

跨窗导航先订阅 `workspace://navigate`，再取 `consume_pending_workspace_navigation`。只应用比已处理 `requestId` 更新的请求。本地切页不推进这个序号。新建对话、打开提醒对应的会话和定位设置项的请求独立保留，普通切页不会清掉这些参数。提醒打开失败时恢复上一个视图并提示。见[请求乱序与深链回归][nav-test]。

## 首屏如何恢复？哪些状态会写回？

| 状态 | 首次读取与后续变更 | 失败或重载时的边界 |
| --- | --- | --- |
| [桌面设置][config] | [主窗口入口][bootstrap]先用注入值同步主题，再[订阅变更][settings-listen]并读 `get_setting`。窗口重新可见或取得焦点时补查，按修订号排除旧值。 | [普通设置写入][settings]先在本窗预览。若已保存但广播失败，保留已保存值并提示。失去回执时核对原生值，较早请求的失败不能撤销后来的修改。 |
| 模型与凭据 | 主窗口在线后读取[模型能力目录][catalog]，同窗并发读取共用请求。[凭据状态][credentials]按组接收原生变更事件。 | 目录加载失败记录错误。请求遇到认证失败时，按[发送时记录的凭据版本][credential-test]报告，不能由此断定后来更换的凭据失效。 |
| 上次会话 | [选择记录][pointer]将本窗写入串行化，由[原生 UI 状态][ui-state]在 `ui-state.json` 的 `chatUi` 保存 ID 和可用的创建时间。显式新建时清空上次选择。 | 保存失败不阻止当前对话。ID 可能先于服务端创建写入，恢复时还要验证。 |
| 会话视图 | [会话 store][conversation]维护当前消息、按会话缓存的视图、按执行保存的快照。切换时保存原视图，优先保留当前、有待确认输入、活动执行或普通草稿的视图，按访问时间淘汰多余空闲视图。 | 重载后从 Bridge 重读。运行与消息的临时状态不能充当持久历史。 |
| 页面局部状态 | [待办][todos]在活动时分开轮询列表和详情。[定时任务][tasks]结合变更信号与轮询重读。[IM 接入][im]维护扫码进度和待绑定目标。 | 各页按自己的接口重新取数。[记忆检查器][inspector]用本地存储保留所选人格 ID，记忆内容另由服务提供。 |

[启动恢复][restore]先读本地选择。用户已经切换目标，或在目标未明时写了首页草稿，迟到的旧选择不能把草稿移到别处。只有 ID 时等待在线核实。已有创建时间时仍需核对原身份。服务缺少导航标记时按 ID 补查目录。原会话消失、变为只读、不可见或创建身份不符时，有草稿或待处理启动文字就保留并提示重新选择，空闲无内容时可回到新对话。对可恢复的读取错误只做有限次重试。见[恢复与同名重建回归][restore-test]。

[侧栏][sidebar]与归档列表各自保留[有限页窗口][directory-window]。[滚动视口][virtual-list]双向补页，只挂载附近的行。深页刷新时尽量沿用未移动的可见行及其像素偏移。列表页被淘汰不清除当前选择、草稿或待审批项。后台刷新失败保留旧行。当前会话在页外时，正在恢复、加载历史、处理任务、有消息或独立打开的归档视图都保留。若当前视图空闲且没有内容，再补查 `composer`，确认不可见或返回 404 才自动重置。归档删除和工作区清理分别核对回执，见[删除恢复][persistence]。

定时任务、IM 绑定与诊断导出使用[各自的候选页和按目标查询][directory-readers]。已选会话可能不在候选页。任务列表只取相关会话标题，编辑器选定后再读模型配置。IM 绑定和诊断导出在提交前核对目标身份。见[翻页与过期响应回归][directory-window-tests]和[滚动锚点回归][virtual-tests]。

## 气泡出现后，怎样知道收件和停止是否生效？

[内容页][surface]分别观察连接、[输入配置和准备状态][composer-session]、历史加载及运行校准。打开已有会话时，`composer` 提供身份、模型、审批与只读状态。支持定向收件时，`configured` 表示满足配置条件，普通文字可在核实目标后提交。历史页独立加载，预热失败或被回收不影响收件。旧服务仍按原协议跟踪执行准备，结束后停止轮询。只读视图隐藏输入器，同会话通话处于阻断阶段时停用文字输入。

1. [输入器][composer]使用[草稿 store][draft]区分首页、会话和按会话与消息 ID 隔离的编辑草稿。普通发送通过本地校验后，提交内容按消息 ID 暂存，用户可另写下一条。首次从首页发送会先把草稿转给新会话。切换会话会取消当前编辑。移除已上传的草稿附件会请求释放，原消息已有的附件不走此释放路径。
2. [启动等待][startup]在原视图显示一条纯文字预览。目标与请求身份已固定，离开页面不会改投。切换视图后仍在当前窗口内存中等待。可提交的条件、计时和重启后的边界见[启动首发][cost]。
3. 普通发送和启动首发都走 [`/ag-ui/input/targeted`][input-api]。[收件协调][delivery]按会话串行提交。首页连发时，只有首条使用新建目标，后续消息等首条确认创建时间。先前提交仍未确认时，下一条不能越过它发送。
4. 没有活动运行时可先显示版本为零的候选运行。[时间线][timeline]按回执的 `ownerRunId` 纠正归属。当前实例的 `input_received` 只有核对原目标、消息、执行和正文后才能直接确认。带附件、引用或实际归属不同的输入还需查原请求。若 `input_applied` 先到，按[对应消息和执行核对采纳][meaning]。
5. 未知状态保留原消息，确定未发送时才允许取回到空草稿。服务更换后仍可[核对原请求][persistence]，不因实例变化把未知改为拒收。编辑重发和显式继续走[专用流式接口][stream]，正文按 [Bridge 的桌面与 Web 分流][bridge]更新。

显式继续时，[新执行可采纳旧执行留下的输入][py:ConversationInputs.resume]。原消息仍保留收件时的执行 ID，因此新执行的增量不会直接改动它的采纳状态。[会话视图刷新][conversation]后，按[历史页中该消息的采纳记录][input-history]校准。

[运行展示][presentation]优先取本会话正在运行的执行，再看排队项。无活动快照且校准未就绪时显示恢复中。空草稿且运行可由桌面文字入口控制时显示停止，文字、附件或引用会切回发送。点击时重查当前会话、运行、实例与草稿，避免迟到的点击取消后继执行。

[停止请求][stop]合并同一运行的在途请求，用 `sessionStorage` 尽力保留会话、执行、运行实例身份和停止阶段，供本窗重载时恢复。注册前 404 或传输失败仍留待确认，新的运行快照或校准可触发重试。已受理仍等待终态。收到 `409 run_finalizing` 后只查原执行，不重发停止。明确实例不匹配时丢弃旧请求。[排队中的定时请求][scheduled]单独查询与取消，按请求对应的执行 ID 操作。服务端行为见[执行生命周期][lifecycle]。

## 断线后，从哪里补回正在执行的内容？

桌面开发态与安装态都从[壳注入的端点][endpoints]直连本机服务。[REST 请求][http]在发出前向[主管核对服务就绪状态][runtime]，只合并同一服务在途的启动请求。主窗口还用 `/healthz` 探测连接。一次探测成功不能证明推送连续或执行已校准。

| 入口 | 处理方式 |
| --- | --- |
| [原生订阅][push]从 [Bridge][bridge] 读取 `/push/subscribe` | 按类型分发到对应窗口。连接断开后退避重连，成功后分别通知主窗口与气泡窗补查。 |
| [会话同步][sync]接收 `session://directory-changed` | 校验实例后合并提示，按各视图已应用的目录进度补读。翻页期间收到新提示仍须追平。跨页移动或进度失效时围绕锚点重取，连续变化不能无限推迟补读。 |
| `session://changed` | 按会话修订号合并刷新，当前详情通常等空闲再刷。只有旧列表兼容路径据此重取列表。审批模式单独比较修订号。运行中收到当前视图尚未覆盖的 `prepared_message` 内容变更会立即补查，保留尚未闭合的回复段。 |
| `session://run-event` 与 `session://run-changed` | 对话增量只给当前或已有缓存的视图。[增量队列][queue]按实例、会话、运行去重，批次成功写入视图才推进补读位置。终态先核对实例、归属和版本，过期终态不能清掉后继的审批。已知终态不能被迟到的运行中快照覆盖。 |
| [活动提示][activity]与审批 | [命令运行][commands]与[文件审批][filesystem]各自同步，离线标记断连，重连重新查询。按当前会话和活动运行匹配审批。[社交授权][auth]按消息引用的请求 ID 刷新。[展示顺序][primary]优先考虑待审批操作，历史卡片不能证明操作仍可审批。 |

**先查全局运行。** 启动、重新上线、推送重连和手动重试共用在途校准，空白首页也要查。`calibrateRuns` 核对[当前实例与启动代次][owner]、活动执行、近期终态、未确认收件和待停止项。列表请求发出后更新过的运行，不能仅凭旧响应缺项清掉。自动重试耗尽时进入 `degraded`，在线时可在聊天窗口点「重新核对」。

**再补会话内容。** 选中会话、恢复连接或运行事件跳号时，`reattachSessionRuntimeForSync` 通过[运行接口][runs]读快照，暂存期间到达的运行推送。按[运行日志的游标和缺口][bridge]补读尚未结束的执行，再按序合入暂存推送。有缺口时，当前会话先应用持久历史再续接。实例更换会废弃所有会话的旧补读、事件游标和分页读取，迟到的旧回复也不能写回后台缓存。持久历史未必包含每个流式片段，能还原的正文、阶段与来源标注见[助手回复与展示][display]。

纯浏览器开发没有原生订阅，[普通输入观察器][transport]改为逐运行轮询快照与事件，遇到 404、实例或会话不符、连续失败达到上限时停止该次观察。

## 为什么搜索命中后还需要翻页？

[历史接口][session-api]首次按轮取最近一页，遇 `history_changed` 重读一次。[详情读取][detail]合并同会话在途请求，期间有变化时本批最多追读一次，保留后续刷新机会。例如先打开甲再切到乙，即使甲的历史最后返回，也不会覆盖乙的消息。`openSession` 按打开序号、当前会话和实例代次排除旧响应，同一会话已有更高修订号的缓存时，保留较新的内容。`refreshCurrentSession` 另核对后台刷新序号，失败时保留已显示的消息。

- 向前翻页时带上[历史游标与世代][access]，运行忙时暂停。[历史页缓存][pages]只拼接同一代的历史。修订号不同则刷新当前详情。旧页按事件 UUID 去重后前插，刷新最新一页有重叠才保留已加载前缀。[消息列表][messages]维持前插前的阅读位置。
- [全局搜索][global-find]向服务查询标题与消息，忽略旧查询结果。[会话内查找][find]取该会话的 `search-text`，在本窗按显示文本计算第几处命中。标题、消息、归档会话命中的差异见[历史搜索与读取权限][access]。
- `openMessage` 优先查当前或缓存视图，缺少锚点才连续补页。在运行校准期间等待，会话内查找还可等活动执行结束。抵达锚点、游标耗尽或重复、读取失败时结束本次查找。新导航使旧定位失效。虚拟列表还需核实实际渲染的目标，定位失败保留已读页面。引用跳转也逐页找来源，不回退到完整历史。

## 其他窗口如何知道当前会话？

[当前会话广播][active]用 `chat://active-session` 报告选择。跨窗请求先完成订阅，按请求 ID 匹配回复。[拨号][voice-call]需要取得原会话 ID 与创建时间，或明确的新建意图。没收到回复不能推断用户选择了新建。判断消息是否在前台出现还要看[桌面在场与曝光采样][presence]，采样中切换会话就放弃该次结果。

选中会话、重连和浏览不持续占用执行资源。用户[实际编辑草稿][draft-activity]时，窗口用[独立的 SSE 连接][usage]申请短期驻留，并可申请预热。持续输入时两次续期至少相隔 30 秒。静默 60 秒、失焦、隐藏、切换目标或离线时，只释放本窗口的凭据。语音沿用通话期间的使用凭据。

[客户端提示][sessions] `sessions://changed` 来自改名、归档、绑定变更或通话结束等操作，同来源事件会被忽略。IM 标记另行加载，普通内容变化无需重查全部绑定。这个提示和 Bridge 发来的[目录与详情事件][directory-sync-tests]都不传递窗口内的草稿、滚动位置或待确认请求。

## 从哪些回归核对？

- 首屏与跨窗检查[设置读取竞态][settings-test]、[侧栏缺项][sidebar-test]、[通话命令归属][voice-test]、[编辑和静默][activity-test]和[多窗口独立使用连接][usage-test]。
- 发送与停止检查[启动目标切换][startup-test]、[推送先于回执与插话归属][input-test]、[发送和停止切换][composer-test]及[停止早于注册][stop-test]。
- 重连与历史检查[实时增量与补读重叠][sync-test]、[过期响应及跨页定位][conversation-test]、[历史改写][page-test]和[滚动、引用、单轮计时与折叠][messages-test]。这些用例覆盖状态和组件行为，真实窗口间传递是否成功仍需结合相应运行实例核对。

[desktop]: desktop-runtime.md
[entries]: ../../../frontend/vite.config.ts
[windows]: ../../../frontend/src-tauri/tauri.conf.json
[setup-window]: ../../../frontend/src-tauri/src/onboarding/window.rs
[chat]: ../../../frontend/src/pages/chat/App.tsx
[setup]: ../../../frontend/src/pages/onboarding/main.tsx
[voice-main]: ../../../frontend/src/pages/voice-call/main.tsx
[voice]: ../../../frontend/src/stores/voice.ts
[dictation]: ../../../frontend/src/stores/voiceInput.ts
[pet]: pet.md
[notification]: ../../../frontend/src/stores/notifications.ts
[nav]: ../../../frontend/src/lib/workspace/navigation.ts
[nav-test]: ../../../frontend/src/lib/workspace/navigation.test.ts
[config]: configuration.md
[bootstrap]: ../../../frontend/src/pages/chat/main.tsx
[settings-listen]: ../../../frontend/src/lib/settings/listen.ts
[settings]: ../../../frontend/src/lib/settings/index.ts
[pointer]: ../../../frontend/src/lib/persistence/chatUi.ts
[ui-state]: ../../../frontend/src-tauri/src/ui_state.rs
[conversation]: ../../../frontend/src/stores/conversation.ts
[todos]: ../../../frontend/src/pages/todos/App.tsx
[tasks]: ../../../frontend/src/pages/scheduled-tasks/App.tsx
[im]: ../../../frontend/src/components/im/IMConnectPanel.tsx
[inspector]: ../../../frontend/src/pages/memory-inspector/App.tsx
[restore]: ../../../frontend/src/pages/chat/useStartupChatRestore.ts
[restore-test]: ../../../frontend/src/pages/chat/useStartupChatRestore.test.ts
[sidebar]: ../../../frontend/src/pages/chat/components/HistorySidebar.tsx
[sessions]: ../../../frontend/src/stores/sessions.ts
[directory-window]: ../../../frontend/src/stores/sessionDirectory/window.ts
[directory-readers]: ../../../frontend/src/stores/sessionDirectory/index.ts
[directory-window-tests]: ../../../frontend/src/stores/sessionDirectory/window.test.ts
[directory-sync-tests]: ../../../frontend/src/stores/sessionDirectorySync.test.ts
[virtual-list]: ../../../frontend/src/components/session-directory/SessionWindow.tsx
[virtual-tests]: ../../../frontend/src/components/session-directory/SessionWindow.test.ts
[persistence]: session-persistence.md
[surface]: ../../../frontend/src/pages/chat/components/ChatContentSurface.tsx
[composer-session]: ../../../frontend/src/stores/composerSession.ts
[composer]: ../../../frontend/src/pages/chat/components/Composer.tsx
[draft]: ../../../frontend/src/stores/drafts.ts
[startup]: ../../../frontend/src/stores/startupText.ts
[cost]: data-access-performance.md
[input-api]: ../../../frontend/src/services/api/chatInputs.ts
[delivery]: ../../../frontend/src/stores/chatInputDelivery.ts
[timeline]: ../../../frontend/src/stores/chatTimeline.ts
[py:ConversationInputs.resume]: ../../../agent/src/agent/steering/conversation.py
[input-history]: ../../../agent/src/agent/sessions/business_index/pages.py
[meaning]: session-semantics.md
[transport]: ../../../frontend/src/stores/chatInputTransport.ts
[stream]: ../../../frontend/src/services/stream.ts
[presentation]: ../../../frontend/src/stores/runPresentation.ts
[stop]: ../../../frontend/src/stores/runCancellation.ts
[lifecycle]: execution-lifecycle.md
[endpoints]: ../../../frontend/src/constants/index.ts
[http]: ../../../frontend/src/services/http.ts
[runtime]: ../../../frontend/src/services/runtime.ts
[push]: ../../../frontend/src-tauri/src/push_subscriber.rs
[bridge]: bridge.md
[sync]: ../../../frontend/src/stores/sessionSync.ts
[owner]: ../../../frontend/src/stores/sessionSync/bridgeOwner.ts
[queue]: ../../../frontend/src/stores/sessionSync/runEventQueue.ts
[draft-activity]: ../../../frontend/src/pages/chat/components/composerActivity.ts
[activity-test]: ../../../frontend/src/pages/chat/components/composerActivity.test.ts
[activity]: ../../../frontend/src/pages/chat/components/activity/usePrimaryActivity.ts
[commands]: ../../../frontend/src/stores/commandRuntime.ts
[filesystem]: ../../../frontend/src/stores/filesystemApprovals.ts
[auth]: ../../../frontend/src/stores/socialAuthRequests.ts
[runs]: ../../../frontend/src/services/api/runs.ts
[session-api]: ../../../frontend/src/services/api/sessions.ts
[detail]: ../../../frontend/src/stores/sessionDetailReads.ts
[pages]: ../../../frontend/src/stores/sessionHistoryPages.ts
[messages]: ../../../frontend/src/pages/chat/components/MessageList.tsx
[global-find]: ../../../frontend/src/pages/chat/components/GlobalConversationSearch.tsx
[find]: ../../../frontend/src/pages/chat/components/ConversationFind.tsx
[active]: ../../../frontend/src/lib/active-chat-session.ts
[usage]: ../../../frontend/src/services/sessionUsage.ts
[presence]: ../../../frontend/src/lib/desktop-presence/index.ts
[settings-test]: ../../../frontend/src/lib/settings/listen.test.ts
[sidebar-test]: ../../../frontend/src/pages/chat/components/HistorySidebar.test.ts
[voice-test]: ../../../frontend/src/stores/voice.test.ts
[usage-test]: ../../../frontend/src/services/sessionUsage.test.ts
[startup-test]: ../../../frontend/src/stores/startupText.test.ts
[input-test]: ../../../frontend/src/stores/conversation.acceptance.test.ts
[composer-test]: ../../../frontend/src/pages/chat/components/Composer.interjection.test.ts
[stop-test]: ../../../frontend/src/stores/runCancellation.test.ts
[sync-test]: ../../../frontend/src/stores/sessionSync.test.ts
[conversation-test]: ../../../frontend/src/stores/conversation.test.ts
[page-test]: ../../../frontend/src/stores/sessionHistoryPages.test.ts
[messages-test]: ../../../frontend/src/pages/chat/components/MessageList.scroll.test.ts
[scheduled]: ../../../frontend/src/pages/chat/components/PendingRequests.tsx
[primary]: ../../../frontend/src/pages/chat/components/activity/primaryActivity.ts
[catalog]: ../../../frontend/src/lib/model-config/index.ts
[credentials]: ../../../frontend/src/stores/runtimeCredentials.ts
[credential-test]: ../../../frontend/src/stores/runtimeCredentials.test.ts
[notification-receipt]: notifications.md
[voice-call]: voice.md
[access]: history-access.md
[display]: reply-display.md
