# 桌宠、操作栏与气泡

桌宠附近有两个[独立的原生窗口][windows]。`pet` 用透明画布显示形象，操作栏在同一个 WebView 内。`bubble` 单独承载通知和旧式气泡。**形象在哪里由桌宠窗口提供，气泡要多大由气泡窗口测量，实际显示在哪里由原生窗口确认。**

## 跨屏拖动时，哪个坐标算数？

[桌面壳][shell]先请求鼠标穿透，再把隐藏的桌宠窗铺到全部有效显示器的物理外接矩形，最后显示窗口。这个矩形可以从负坐标开始，也可能包含屏幕之间的空隙。窗口透明、置顶并跳过任务栏。macOS 还会设置 Accessory 模式并尝试将桌宠窗转成 NSPanel。窗口生命周期见[桌面运行时][desktop]。

| 问题 | 计算依据 |
| --- | --- |
| 系统改了分辨率、缩放或任务栏位置 | Rust 通过窗口事件和定期检查核对[显示器范围与工作区][topology]。拓扑变化或强制刷新时发布新一代 `pet://display-topology-changed`。只有窗口边界漂移时，等待边界稳定再纠正 |
| WebView 该调整什么 | [拓扑监听][topology-ui]丢弃旧代事件。即使屏幕几何相同，新一代仍会使旧气泡布局过期。几何变化时，[桌宠页面][app]用变化前的屏幕和形象位置求相对锚点，等新视口尺寸就绪后重新定位 |
| 形象横跨两屏或落在空隙 | [屏幕映射][monitors]按形象矩形与各屏的重叠面积选择交互区域，落在空隙时取最近显示器。操作栏与气泡另按该形象的锚点选择显示器，布局受当前工作区限制 |
| 鼠标指针在画布哪里 | 壳从物理光标位置减去桌宠窗原点，再除以该 WebView 上报的设备像素比（DPR），得到视口 CSS 坐标。Spine 读像素时还要减去当前局部画布原点。尚未上报 DPR 时才用原生窗口比例。前端[定期同步和补报][dpr]，Rust [按页面和序号拒绝旧值][dpr-native] |

[位置与朝向][ui-state]分别保存，更新一项时保留另一项。重开优先恢复屏幕内的相对锚点，按尺寸、缩放和位置近似匹配当前显示器。原屏消失时可落到剩余屏幕。没有可恢复锚点时才取光标所在屏的中心。恢复失败时，[位置保存条件][placement]阻止启动默认位置覆盖原记录。用户主动拖动后可以重新保存，迟到的初始定位不能盖过手动移动。

[大小与贴边][profile]把模型缩放和模式缩放相乘。从正常切到迷你时就近贴到当前屏幕左缘或右缘，恢复正常时收回到可见范围。拖动中、仍有待应用定位或尚未完成初始定位时不会保存过渡位置。

## 透明处能点到桌面，为什么还能把桌宠拖回来？

打开穿透后 WebView 收不到常规鼠标移动。[原生光标采样][shell]仅在桌宠可绘制时持续把 `pet://cursor` 发给桌宠窗口。[命中判断][hit]按以下次序决定是否切换整个窗口的输入状态。

1. 拖动中保持可交互，途经透明像素也继续接收移动。平时先检测操作栏等标记了 `data-hit` 的 DOM 元素。
2. 光标在形象矩形外时直接穿透。矩形内由当前渲染器检查[画布像素透明度][framebuffer]。已有形象边界但尚无命中函数，或连续取不到有效轮廓且渲染器放弃扫描时，退回矩形命中。
3. 目标状态变化时才调用[原生穿透命令][native-hit]，该命令只接受 `pet` 窗口。Windows 在可交互和穿透两种状态下都保留工具窗口样式。页面清理时主动恢复穿透。原生调用失败会记录警告，同一目标状态不会逐帧重试。

两种渲染器都只用[主指针的主按键][pointer]开始和结束交互。短按且移动很少触发点击，移动越过阈值才进入拖动。松开时即使指针已离开形象也能结束拖动。右键菜单走独立路径。悬停在形象或操作栏上、拖动、打开原生菜单时，[操作栏][app]保持显示，离开后短暂延迟收起。

## 模型放进目录后，何时能被选中？

[资源路径][paths]位于用户数据目录的 `avatar-models` 下。[原生模型管理器][models]负责内置副本、用户扫描和已验证目录。设置保存模型 ID 和缩放，资源可用性由目录决定。

- **内置模型**放在 `builtin`。已有副本与构建时摘要匹配、用户模型目录可用时，读取可复用本地资源。需要安装或修复时，通过[运行环境校验][supervisor]取得资源来源，核验后只修复内置文件。迁移未收尾会阻止常规资源读取。
- **用户模型**从 `user/spine38` 的一级子目录扫描，每个目录代表一个模型。启动、目录变化和主动重扫会触发检查。要求恰好一组同名 `.skel` 和 `.atlas`、模型目录内完整的贴图页，以及 3.8.x 骨骼版本，排除 3.8.75。`agent-friend.model.json` 保存稳定 ID 和显示名。重复 ID 的后一个目录会尝试分配新 ID，无法回写时记录诊断并跳过。
- **候选验证**由桌宠窗口的[导入协调器][import]按模型 ID 和资源修订串行送入 [Worker][worker]。修订来自骨骼、图集和贴图的路径与内容。Worker 解码贴图、构造图集、解析骨骼并选取默认动画。Rust 只接受仍匹配当前扫描结果的返回值。通过验证且有默认动画的条目写入目录，失败条目移出并记录原因。扫描结果变化和可选目录变化分别发出通知。

[已安装目录][catalog]把内置元数据与可用资源合并，过滤开发夹具和后端不匹配的条目。选定 ID 不可用时，回退到目录中已安装的默认 Live2D 形象 Hiyori。桌面版遇到暂时空目录会有限重试。最终仍无可选形象时，页面保留空状态并记录错误，可从托盘打开设置。

## Live2D 和 Spine 如何共享交互？

[桌宠页面][app]按模型 ID 和资源修订挂载渲染器，切换时将已有形象中心交给新渲染器。[共同接口][runtime]提供就绪状态、能力、阶段、动作与命中判断。两种后端共用[绘制时钟](../../../frontend/src/pet/renderClock/index.ts)和常规帧率上限（默认 60 FPS）。拖动时临时跟随窗口的动画帧回调，松手或停住后恢复最新上限，不写设置。隐藏、锁屏或息屏时暂停，恢复时跳过暂停期间的帧。各后端自行管理画布、轮廓和动画资源。

| 后端 | 如何绘制和响应 | 失败时 |
| --- | --- | --- |
| [Live2D][live2d] | [画布容器][slot]缓存可见轮廓相对位置，拖动时跟随容器。[交互参数][interactions]叠加视线、点击、拖动和口型，拖动时暂停视线跟随。口型依据文本节奏驱动 | [模型加载][live-load]失败时进入错误状态并绘制替代形象。缺少对应动作组时跳过该动作 |
| [Spine 3.8][spine] | [加载器][spine-load]复用解析资源并为每个形象创建实例。拖动方向驱动转身。[绘制范围](../../../frontend/src/pet/avatarRuntime/spine38/spine38Canvas.ts)按当前姿态确定，无法测量时保留全幅。模型布局与可见轮廓分开，DPR 改变时保留已确认的模型局部边界，等待稳定样本再更新 | [动作映射][actions]找不到指定动作时尝试默认、待机或其他可用动画，无可用动画时跳过。加载失败会记录错误并保持未就绪 |

[推送][bridge]中的同一份 `agent_turn` 可同时到达两个窗口。[形象状态策略][phase-policy]独立解释文本、工具和完成事件。文本优先触发说话，工具事件可触发思考，完成事件可触发回到空闲。若同一批事件既含文字又含完成信号，[形象状态][phase]在切入说话状态时按文本长度安排收尾。形象回到空闲时通知仍可留在屏幕上。

## 气泡何时算真正展示？

[气泡入口][bubble]订阅[通知账本][ledger]与旧式推送。[卡片列表][rows]优先安排账本通知，剩余位置才显示旧式气泡。[旧式气泡策略][legacy]只拼接允许展示的 `agent_turn` 文本，跳过 `conversation`、`none` 和没有可见文字的消息。

```mermaid
flowchart TD
    Queue["选择可见队列并准备通知"] --> Measure["气泡窗测量内容"]
    Measure --> Plan["桌宠窗按形象锚点和工作区安排操作栏及气泡"]
    Plan -->|没有可读空间| Wait["保留队列，等待新布局"]
    Plan -->|有空间| Apply["原生层核对版本并应用物理边界"]
    Apply --> Settle["气泡窗核对实际窗口和动画后的可见区域"]
    Settle -->|本窗口持有本次投递| Receipt["提交展示正文与截断标记"]
```

- [通知状态][notifications]在快照就绪后为入选的待展示项申请投递。窗口更换时，布局就绪仍不能证明本窗口有权确认。队列上限、投递归属和重试见[通知账本][ledger]。提示音由[原生推送订阅者][push]单独处理。
- [桌宠布局协调器][layout]在操作栏隐藏时仍存在。根据[布局规则][geometry]为操作栏留出位置，再将气泡排在外侧。空间不足时换方向或限制高度，仍放不下可读内容时暂不显示。[原生气泡窗][native-bubble]只接受当前布局所有者、当前显示器代次、匹配的内容测量版本和递增的布局版本。
- [呈现逻辑][presentation]在卡片退出动画期间保留旧边界。需要扩展窗口时，先补偿现有卡片的位置，再确认对应的扩展计划。拖动或显示环境变化会使旧布局失效。最后一张卡片退场并移除后才隐藏窗口。
- 收到推送、进入队列或完成测量都不足以确认展示。[呈现条件与回执][ledger]还依赖实际可见区域和本窗口持有的投递尝试。关闭请求失败时，仍有效的通知可重新出现。

## 为什么唤醒后桌宠仍可能隐藏？

Windows 的[显示和锁屏监听][display]将系统事件交给[显示恢复逻辑][recovery]。用户期待的显隐状态与系统当前显示状态分开记录。锁屏会暂停恢复，解锁后还要等已知的屏幕状态允许显示。用户主动隐藏会取消待恢复动作，过期回调不能重新显示或隐藏新一代窗口。

关闭显示恢复保护时执行一次短暂的隐藏与刷新。开启时先等待显示环境稳定，再检查隐藏时的基线和显示后的画面，无法安全恢复时保持隐藏。WebView2 的 GPU 进程退出有独立的恢复流程，普通解锁或关闭显示保护不会解除它。GPU 恢复失败时可请求重启整个应用，受开关和[重启冷却记录][recovery]限制。记录损坏或仍在冷却期时保持隐藏。用户解锁后可通过托盘显式恢复显示。

## 从哪里复核？

| 现象 | 可复查入口 |
| --- | --- |
| 拔屏后跑偏、拖动断开或空白区域挡住桌面 | [多屏定位][monitor-test]、[DPR 乱序][dpr-test]、[穿透与原生调用失败][hit-test]、[点击和拖动分流][slot-test] |
| 模型未出现、缩放后只剩局部轮廓 | [原生扫描与内置修复][models]、[目录合并和回退][catalog-test]、[Spine 边界稳定性][bounds-test] |
| 气泡挤住操作栏、卡片尚未出现却已确认 | [边缘布局][layout-test]、[原生窗口版本与尺寸][native-bubble]、[动画和可见性][presentation-test]、[通知投递归属][notification-test] |
| 恢复后隐藏、画面异常 | [锁屏与 GPU 恢复测试][recovery]。结合[诊断记录][diagnostics]区分光标与穿透请求、实际原生窗口变化和渲染采样。跨屏、系统点击穿透及唤醒后的实际画面要在对应桌面环境核对 |

[windows]: ../../../frontend/src-tauri/tauri.conf.json
[shell]: ../../../frontend/src-tauri/src/lib.rs
[desktop]: desktop-runtime.md
[topology]: ../../../frontend/src-tauri/src/pet_display_topology.rs
[topology-ui]: ../../../frontend/src/pages/pet/petDisplayTopology.ts
[app]: ../../../frontend/src/pages/pet/App.tsx
[monitors]: ../../../frontend/src/pages/pet/petMonitorViewport.ts
[dpr]: ../../../frontend/src/pages/pet/dprSync.ts
[dpr-native]: ../../../frontend/src-tauri/src/pet_input_evidence/integration.rs
[ui-state]: ../../../frontend/src-tauri/src/ui_state.rs
[placement]: ../../../frontend/src/pages/pet/petPlacementPersistence.ts
[profile]: ../../../frontend/src/pages/pet/petDisplayProfile.ts
[hit]: ../../../frontend/src/pages/pet/usePetPassthrough.ts
[framebuffer]: ../../../frontend/src/pet/avatarRuntime/framebuffer.ts
[native-hit]: ../../../frontend/src-tauri/src/pet_cursor_passthrough.rs
[pointer]: ../../../frontend/src/pet/pointerInput.ts
[paths]: ../../../frontend/src-tauri/src/paths.rs
[models]: ../../../frontend/src-tauri/src/avatar_models.rs
[supervisor]: ../../../frontend/src-tauri/src/runtime_services/supervisor.rs
[import]: ../../../frontend/src/avatar-models/import/useSpine38ImportCoordinator.ts
[worker]: ../../../frontend/src/avatar-models/import/spine38Import.worker.ts
[catalog]: ../../../frontend/src/avatar-models/installed.ts
[runtime]: ../../../frontend/src/pet/avatarRuntime/types.ts
[live2d]: ../../../frontend/src/pet/avatarRuntime/live2d/Live2DAvatarSurface.tsx
[slot]: ../../../frontend/src/pages/pet/usePixiAvatarSlot.ts
[interactions]: ../../../frontend/src/pages/pet/usePetInteractions.ts
[live-load]: ../../../frontend/src/pet/usePetLive2D.ts
[spine]: ../../../frontend/src/pet/avatarRuntime/spine38/Spine38AvatarSurface.tsx
[spine-load]: ../../../frontend/src/pet/avatarRuntime/spine38/spine38Loader.ts
[actions]: ../../../frontend/src/pet/avatarRuntime/actionMapping.ts
[bridge]: bridge.md
[phase]: ../../../frontend/src/stores/petState.ts
[phase-policy]: ../../../frontend/src/stores/petStatePolicy.ts
[bubble]: ../../../frontend/src/pages/bubble/App.tsx
[ledger]: notifications.md
[rows]: ../../../frontend/src/components/pet/PetBubble.tsx
[legacy]: ../../../frontend/src/stores/petBubblePolicy.ts
[notifications]: ../../../frontend/src/stores/notifications.ts
[layout]: ../../../frontend/src/pet/accessoryLayout/usePetAccessoryLayout.ts
[geometry]: ../../../frontend/src/pet/accessoryLayout/geometry.ts
[native-bubble]: ../../../frontend/src-tauri/src/bubble_window.rs
[presentation]: ../../../frontend/src/components/pet/useBubblePresentation.ts
[push]: ../../../frontend/src-tauri/src/push_subscriber.rs
[display]: ../../../frontend/src-tauri/src/windows_display_state.rs
[recovery]: ../../../frontend/src-tauri/src/pet_display_recovery.rs
[monitor-test]: ../../../frontend/src/pages/pet/petMonitorViewport.test.ts
[dpr-test]: ../../../frontend/src/pages/pet/dprSync.test.ts
[hit-test]: ../../../frontend/src/pages/pet/usePetPassthrough.test.ts
[slot-test]: ../../../frontend/src/pages/pet/usePixiAvatarSlot.test.tsx
[catalog-test]: ../../../frontend/src/avatar-models/installed.test.ts
[bounds-test]: ../../../frontend/src/pet/avatarRuntime/spine38/spine38VisibleBoundsStability.test.ts
[layout-test]: ../../../frontend/src/pet/accessoryLayout/geometry.test.ts
[presentation-test]: ../../../frontend/src/components/pet/useBubblePresentation.test.ts
[notification-test]: ../../../frontend/src/stores/notifications.test.ts
[diagnostics]: diagnostics.md
