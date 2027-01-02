# scripts/

上下文用量、长会话恢复和会话延迟实验的源码摘要同时覆盖 `agent/src/agent/conversation.py` 与 `agent/src/agent/conversation_engine/` 下的引擎实现。复查结果时请核对对应源码，尤其是存在本地未提交修改的情况。

在 Windows 导入或恢复数据期间，普通 Bridge、直接访问本机数据的 CLI、凭据写入和写入会话的桌面夹具会核对维护状态。遇到正在维护或未完成的替换时，先在原桌面窗口核对恢复结果。保留迁移日志和备份，不要通过删除锁文件继续写入。隔离测试应使用独立数据目录。

Windows 本地测试包和安装矩阵由 `package/run.*` 在独立源码工作树和 Python 环境内运行，包含调用方未提交内容。需要桌面的安装验收在已登录的用户会话中执行。

冻结运行时的 `capability:responses_websocket` 检查通过正式模型客户端向本机回环服务发出两轮 Responses 请求。服务端核对两轮复用同一连接，第二轮只收到新增输入和上一响应引用。退回 HTTP 或重传旧输入均会使这项检查失败。使用模拟回复，不访问外部服务或消耗模型额度。

`package/run.*` 的 frozen doctor 包含产品版本只读查询、Release 区间与缓存恢复的离线 capability smoke；安装矩阵覆盖首次安装、旧版升级后修复和路径迁移的版本历史。旧版本场景使用隔离的、重新校验 manifest 的历史身份夹具，不冒充历史正式安装包；不访问 GitHub 或调用真实模型。

`package/run.* runtime-verify` 的自主陪伴 capability smoke 还验证消息展示独立存储、B 站凭据恢复/退出、二维码图像生成，以及固定评论端点与 UID 提及表单；使用假凭据与本地 HTTP transport，不访问平台或调用模型。

Windows 冻结 doctor 在既有受限后端验证会话工作区访问。打包的 Python 在一次性工作区创建两个私有文件和一个含独立清理样本的拒读目录。验证普通操作可进入原目录，冻结维护进程仅开放所选文件的读取，服务重开后原回执可核对。到会话清理时才按需申请枚举与删除权限。`capability:governed_command_runtime.restricted_workspace_maintenance` 记录相邻文件拒读、工作进程结清、回收结果、冻结 exe 的 SHA-256 和构建身份，可与同次构建的 `runtime-verification.json` 核对。

冻结运行时的 `doctor` 和 `build-identity` 使用 UTF-8 输出 JSON 和诊断信息，打包脚本可在不同 Windows 系统编码下读取完整的中文错误。

Windows 打包另将单用途原生工作区维护程序放入版本化载荷的 `runtime/workspace-maintenance/`，记录构建身份、映像 SHA-256 和 PE 依赖检查结果。编译桌面宿主前会核对载荷清单，并将该份 exe 交给宿主嵌入。

普通记忆维护 capability smoke 通过正式工具工厂，在临时数据库验证普通层库存、直接会话来源、整批审批、事务改写、重复请求回执、FTS 读回和内置维护 Skill；不访问真实用户记忆或调用模型。

`companionship-smoke/run.* --allow-llm --section exposure --output NEW_JSON` 使用当前 chatModel 对照完整展示、无展示记录、已分享、明确等待四种隔离自主唤醒，最多 20 次请求，无网络探索或真实 IM；仅观察行为，不将展示视为已读。

`companionship-smoke/run.* --allow-llm --section social-identity --output NEW_JSON` 使用当前设置的 memoryModel，在独立临时库观察 B 站 UID 的提供、外部评论转述、纠正与撤回，最多四个片段，每片段包含基础抽取及至多一次契约修复。不读取或写入用户记忆库、不发布平台内容，须获本轮真实调用授权；结果记录原始中文和实际核心身份变化。

`companionship-smoke/run.* --allow-llm --section memory-commit --output NEW_JSON` 通过实际 Core 同步入口观察提供、第三方引述、AI 转述、纠正和撤回；同时检查重复调用幂等及后续完整记忆提交。使用隔离库和当前 memoryModel，最多 10 次请求，不发布评论或 IM，须获真实调用授权；失败返回非零并保留中文输入、抽取尝试和提交回执。

| 名字 | 用途 | mac/linux 入口 | Windows 入口 |
|---|---|---|---|
| companionship-smoke | 有界真实模型观察：独立审批、记忆、自主情境及自然语言控制；合成历史和隔离状态，不读取真实聊天、不发送 IM，最多 50 次请求，须事先获得调用授权；`--case` 可重复指定样本。已授权的真实 Tauri 验收可用 `--desktop-stage open\|inspect\|reload\|verify\|preferences`，verify/preferences 后附新的证据目录，preferences 核验间隔自动保存并还原，使用预先暂停的隔离 fixture、不调用模型 | `./scripts/companionship-smoke/run.sh --allow-llm --output NEW_JSON [--section all\|review-memory\|behavior\|controls\|continuity\|compaction] [--case CASE]` | `.\scripts\companionship-smoke\run.ps1 --allow-llm --output NEW_JSON [--section all\|review-memory\|behavior\|controls\|continuity\|compaction] [--case CASE]` |
| screenshot-smoke | 现有 Windows 产品 Codex/PowerShell 的 64×64 截图、view_image 和源文件清理后资产保留验证；无 LLM、无沙箱初始化；报告与图片保留在系统临时目录。非 Windows 明确拒绝，不伪装跨平台实测。 | `./scripts/screenshot-smoke/run.sh --runtime-root PATH --codex-home PATH` | `.\scripts\screenshot-smoke\run.ps1 --runtime-root PATH --codex-home PATH` |
| pokemon/ocr-check | 仅对明确指定的本地截图样本清单做离线 OCR 试验，原尺寸与 3 倍放大比较；uv 临时环境安装固定 rapidocr-onnxruntime 1.4.4，不改产品依赖、不调用 LLM、不上传截图。samples JSON 为 name/path/crop/expected 对象数组；output 必须不存在。个人 Skill 的 wait 无按键等待战斗决策边界，方向操作按需附前图（可 --compare）；OCR 尚不参与游戏控制。 | `./scripts/pokemon/run.sh ocr-check --samples PRIVATE_JSON --output NEW_JSON` | `.\scripts\pokemon\run.ps1 ocr-check --samples PRIVATE_JSON --output NEW_JSON` |
| pokemon/verify-visual | 在已暂停实例上无 LLM 验证，finally 恢复原存档与玩家记录。`--movement` 检查短步/等待；`--inspection-workflow ID` 检查已录制查看流程；`--player-load` 验证玩家读档保留经验。报告与正式 AF 试玩分开，不计游戏进度。 | `./scripts/pokemon/run.sh verify-visual --movement` | `.\scripts\pokemon\run.ps1 verify-visual --player-load` |
| pokemon-loop | 启动一轮已授权的 AF 个人 Skill 试玩或查询该轮；start 需 --allow-llm、既有请求模板与轮号1–5，先布防1800秒观察器再提交，绝不自动开始下一轮或重发 POST。status 只读。 | `./scripts/pokemon-loop/run.sh start\|status --root INSTANCE --prefix loop-e-01 [--template REQUEST --round 1 --allow-llm]` | `.\scripts\pokemon-loop\run.ps1 start\|status --root INSTANCE --prefix loop-e-01 [--template REQUEST --round 1 --allow-llm]` |
| pokemon-report | 只读指定 AF run 的 snapshot/events，汇总命令、错误和最终回复，终态保留有限轮转日志中的本run延迟样本并校验图片/存档hash。`--saved` 只分析已保存终态，适用于API保留过期。源码差异是报告时checkout对比，不单独证明运行期间变化。不启动游戏或模型，不读取完整会话。 | `./scripts/pokemon-report/run.sh --root INSTANCE --run-id RUN --prefix loop-N` | `.\scripts\pokemon-report\run.ps1 --root INSTANCE --run-id RUN --prefix loop-N --saved` |
| pokemon/ocr-serve、ocr-stop | 可选本地截图 OCR 服务，uv 隔离固定 RapidOCR 1.4.4 依赖，最多 21600 秒；只处理绑定实例截图，不读取游戏内存、不写知识、不调用 LLM。个人 Skill 的 ocr 命令通过本地文件请求，8 秒内未完成则回退原图。任务结束用 ocr-stop 停止。 | `./scripts/pokemon/run.sh ocr-serve --max-seconds 14400` / `./scripts/pokemon/run.sh ocr-stop` | `.\scripts\pokemon\run.ps1 ocr-serve --max-seconds 14400` / `.\scripts\pokemon\run.ps1 ocr-stop` |

`session-latency/run.* cold-cache --fixture EXPLICIT_JSONL --operation query|history|execution --repeat 3 --output NEW_JSON`
在私有临时副本中分别测量无派生缓存、跨进程保留缓存及同 Store 重读，阻断网络且不构建 provider。
`--source-ref COMMIT` 测量冻结的可信 Git 源码；默认冻结当前源码并记录逐文件指纹，避免并发编辑污染实验。
原始文件全程只读，副本测量前后核验 SHA-256；OS 缓存未受控，同 Store 重读不等于执行态驻留，
发送前动态准备继续由 `offline` 探针测量。两个平台入口一致，不覆盖报告。

`session-latency/run.* desktop-fixture --synthetic-only --output NEW_DIR` 不读取用户数据，生成 2 轮
短会话和 65 轮长会话；最新一轮含 10 个同类工具、超过 8192 字节的完整正文，以及指向最早用户与
助手消息的两条持久文本引用。自检最新页及续页为 30/30/5 轮、工具配对同页、正文 hash 不变、引用
来源不在最新页但真实存在于旧页，并删除派生索引。旧的 `--fixture EXPLICIT_JSONL`
复制模式保留，但须另有明确读取授权；下面的桌面探针只接受 synthetic-only 身份清单。
不启动应用，不调用模型或工具。`cold-cache --operation history` 使用 `query_page(turn_limit=30)`
测量完整 `active_events/history_cursor/history_epoch`；旧基线没有该入口时明确标记 query 后切页。
按完整轮分页不承诺固定响应字节上限，也不截断同轮工具结果或大正文。

`session-latency/run.* desktop-history --cdp URL --identity FIXTURE_IDENTITY --output NEW_DIR` 只附着
已获授权的真实 Tauri chat WebView，先核对 lease、worktree、分支、源码新鲜度及隔离会话集合，
再做加载/切换/分页/正文/导航验收，保存完整 WebView 截图和无正文计数。它不启动/关闭应用，
不发送消息，不调用模型；截图不含原生标题栏，不能冒充整个原生桌面截图。
探针附着期间仅阻断无关的语音输入预热请求；复制前要求能够完整保全和恢复剪贴板，否则跳过。
`desktop-history --self-test-url-classification` 只做离线请求分类断言，不连接桌面。报告区分真实
bridge 历史请求与 Vite 模块读取。探针要求原界面完整正文、10 工具聚合、30 轮首屏、滚动至
65 轮；重新加载清除缓存后搜索最早一轮，核对续页请求。出现逐条加载按钮、`history/content`
接口或无 `turn_limit=30` 的全量详情请求会失败；不调用 `getFull`。`--focus long-tools` 可只观察长会话，
`--focus search` 单独观察跨页搜索，并在点击到完成期间记录无正文的导航/校准状态序列后解除订阅。
`--focus references` 分别从清空缓存后的最新 30 轮点击两条历史引用，要求真实续页依次为 30/5 轮、
来源自动定位可见且没有全量详情请求；探针不会代替产品滚动到来源。旧版无持久引用的夹具需重新生成。

Windows 隔离准备：identity 中的 `settings_backup.directory` 只是新建空目录，`files_copied=0`，
夹具脚本不读取实际 settings。`AGENT_FRIEND_DATA_DIR` 只隔离数据，不改变 Tauri settings 位置。
启动者应先按当前 install profile 的 `settings_namespace` 确认 `%APPDATA%/<namespace>/settings.json`
及 `ui-state.json`（以 `frontend/src-tauri/src/paths.rs` 为准），在该私有备份目录记录原文件是否存在并
原样备份；结束自己管理的 runtime 后恢复原文件，原先不存在而本次生成的文件按记录移除。
不要从窗口标题或仅凭 bundle ID 猜测 namespace，也不要覆盖用户仍在运行的实例设置。

`session-latency/run.* offline --source-ref COMMIT ...` 可固定可信 Git 基线，省略则冻结当前四个
产品 Python 包；报告以实际冻结 source fingerprint 为准。报告分别记录 open/start、来源验证、
执行所有权取得后验证、发送准备和终态缓存维护，以及三类派生缓存体积。`--reload-each` 仅
重建 manager/store，不能称为完整 Python 冷启动；真实供应商调用仍为零。

`session-latency/run.* offline` 的报告另含每轮召回派生库数量/总字节、查询投影类型及未跟踪源码摘要，便于比较持久投影候选；派生库只在临时副本中创建并随副本清理。

`session-latency/run.* offline --fixture A=/explicit/session.jsonl --sequence 'A,A' --output /private/new-report.json` 在临时副本上运行真实 SessionManager/Conversation 和历史召回，用 fake provider 完成轮次；阻断网络、不读取用户配置、不改原始会话。多样本可重复 `--fixture B=...` 并使用 `--sequence 'B,B,A,B,A,B'`（PowerShell 中必须保留引号）；`--reload-each` 每轮重建 runtime/store，不表示 OS 冷缓存。报告将首次加载与发送至 fake 请求边界分开，保留阶段、查询和文件观测；没有真实结构化记忆库、Skill、附件、桌面 IPC 或供应商 SDK，不能当作安装版完整 E2E。输出文件必须不存在。Windows：`./scripts/session-latency/run.ps1 offline ...`；mac/linux：`./scripts/session-latency/run.sh offline ...`。

`package/run.* runtime` 的 frozen doctor 还验证会话附件的持久发现、哈希校验、工作副本读取及只读输入清理；不访问网络或调用模型。

同一 frozen doctor 也验证自主陪伴状态、消息直读、无模型跨会话投递，以及独立审批者和活动提示词资源；全部采用临时数据与离线模型替身。

| 脚本 | 用途 | mac/linux | Windows |
|---|---|---|---|
| `crash-diagnostics/` | 私有本地转储元数据与离线栈还原；只读指定 dump 和不可变符号归档，校验 PE/PDB GUID-age、代码段及构建身份，拒绝错配；新建报告，不联网或自动上传。`inspect` 跨平台，`symbolize` 当前使用 Windows DbgHelp | `./scripts/crash-diagnostics/run.sh inspect --dump FILE` | `.\scripts\crash-diagnostics\run.ps1 inspect --dump FILE` 或 `symbolize --dump FILE --symbols ARCHIVE_DIR [--incident-image EXE] --output NEW_JSON` |
| `native-crash-smoke/` | Windows 原生异常与留证失败夹具；只接受 debug 桌面 EXE 的专用模式，使用独立临时目录，不启动真实桌面或调用模型；输出私有 dump/报告 | `./scripts/native-crash-smoke/run.sh --exe EXE`（非 Windows 明确不支持） | `.\scripts\native-crash-smoke\run.ps1 --exe EXE [--modes MODE ...]` |
| `tauri-runtime-regression/` | 校验固定 Tauri 补丁来源、默认/tracing 线程所有权单测和独立 Windows runtime clone/drop、关闭回归；无 provider 调用，构建目录必须在仓库外 | `./scripts/tauri-runtime-regression/run.sh check\|unit\|stress [--release] [--target-dir PATH]` | `.\scripts\tauri-runtime-regression\run.ps1 check\|unit\|stress [--release] [--target-dir PATH]` |
| pet-scale-probe | 本地桌宠尺寸取证与校准回归。默认只读日志，可选 `--settings` / `--desktop`（全桌面截图仅 Windows）；`--replay` 用合成 framebuffer 验证生产函数拒绝裁切样本；`--inspect-dev` 只读已核对身份的 Tauri CDP（含菜单与屏幕 DPI）；`--menu-replay` 临时挂载生产菜单并模拟两种 DPR，三轮验证横竖布局、tooltip 和指针命中，结束恢复；`--calibration-replay` 在现有 Spine38 开发版中临时移动角色并重置校准，三轮后恢复内存状态（含 8.5 秒持续裁切）。三个 dev 模式要求 Windows WebView2、localhost:1420、CDP 9222、Node 22.18+；双端入口报错行为一致。私有 React refs 不匹配时拒绝实验。不是物理锁屏复现；本地图片可能含桌面隐私，不提交或上传；输出目录须不存在，活跃日志不是原子快照。 | `./scripts/pet-scale-probe/run.sh --log-dir LOG_DIR --output NEW_DIR` 或 `--replay\|--inspect-dev\|--calibration-replay\|--menu-replay --output NEW_DIR` | `.\scripts\pet-scale-probe\run.ps1 --log-dir LOG_DIR --output NEW_DIR` 或 `--replay\|--inspect-dev\|--calibration-replay\|--menu-replay --output NEW_DIR` |
| link-navigation-desktop | 创建 152 合成持久会话、附件和链接文件用于真实桌面验收；输出目录须不存在，不调用模型。文件与会话保留供复验，截图和报告存输出目录；人工核对 runtime 身份后使用 CDP 与原生文件管理器验证 | `./scripts/link-navigation-desktop/run.sh NEW_OUTPUT_DIR` | `.\scripts\link-navigation-desktop\run.ps1 NEW_OUTPUT_DIR` |
| startup-profile | 149 启动测量：`build-helper --target-dir <仓库外目录> --output <新JSON>` 只编译 release 校验助手；`verify --helper <exe> --install-root <目录> [--helper-build-report <JSON>] --output <新JSON>` 只读采样（默认5次，首轮单列，缓存未知，不安装/重启/调用模型）；`report --log <runtime日志> --process-session-id <ID> --output <新JSON>` 输出阶段、嵌套关系所需起止值与缺口，不把窗口可见当作可交互。helper 构建依赖已生成的 frontend/dist；旧 helper 没有分段统计时明确标为 unavailable。Windows 专用 `installed-evidence --installer <受治理 installer-smoke 包> --artifacts <新目录> --output <新JSON>` 执行隔离安装、中断/正常启动、真实 WebView 输入与诊断导出后清理；拒绝已有隔离状态，绝不接受 production 制品，不调用模型。检查 native bootstrap、实际请求 origin、空会话、ZIP readiness 身份和启动 NetLog；不允许观察到生产端口请求。NetLog 强制结束的尾部缺口单独标记。 | `./scripts/startup-profile/run.sh build-helper\|verify\|report\|installed-evidence ...` | `.\scripts\startup-profile\run.ps1 build-helper\|verify\|report\|installed-evidence ...` |
| startup-profile first-chat | 195 首次文字对话安装态测量。指定隔离 installer-smoke 包、新制品目录及新 JSON。依次记录首次启动，以及每组的新建和恢复，默认各五次。启动后操作真实输入框，记录原目标收件、日志、执行和唯一的本地模型请求。另加 `--check-optimistic` 分别验证恢复会话和新建会话的即时消息气泡、单个等待回复提示以及就绪后的单次投递。`--check-recovery` 追加无备份旧迁移阻塞、重新核对、服务停用检查，退出后撤掉本次夹具，再启动检查原收件、服务快照和设置页。`--check-service-recovery` 追加本次隔离宿主的空闲进程退出测试，核对安装路径、父进程和端口后依次终止测试语音与 Bridge，观察同一宿主自动恢复并核实另一服务和原收件。`--check-migration` 包含恢复检查，仅在迁移阶段启用空 IM 凭据库与本地记忆索引。检查空闲通话窗收到主题广播并截图，不拨号。用本次隔离数据实跑导出、预检、导入和备份恢复，核对两次自动重启的原进程退出码、候选身份、撤窗与收尾日志和新实例的原收件与主题。自动重启不代发退出，2 秒后原窗口仍可见则立即中止，两次各最多等原进程 45 秒。临时包预检后移除，迁移码仅在窗口内传递。可选检查保留恢复页和设置页截图，另计结果。 | 仅 Windows 安装版 | `.\scripts\startup-profile\run.ps1 first-chat --installer <隔离包> --artifacts <新目录> --output <新JSON> [--repeats 5] [--check-optimistic] [--check-recovery] [--check-service-recovery] [--check-migration]` |
| voice-input-desktop | 向已核对身份的真实 Tauri 聊天 WebView 注入模拟转写，验证改字、光标与合成 IME 事件；恢复内存草稿、不发消息、不调用 ASR。先经 desktop-visual 启动并打开聊天窗口；需 CDP，当前主要用于 Windows/WebView2 | `./scripts/voice-input-desktop/run.sh NEW_OUTPUT_DIR [CDP_URL]` | `.\scripts\voice-input-desktop\run.ps1 NEW_OUTPUT_DIR [CDP_URL]` |
| session-memory | 对指定隔离会话副本做离线独立进程内存测量，不写输入、不调用模型；`--output` 必须新建，跨平台私有提交指标不可用时报告 null | `./scripts/session-memory/run.sh --directory PRIVATE_DIR --session-id ID --output NEW_JSON` | `.\scripts\session-memory\run.ps1 --directory PRIVATE_DIR --session-id ID --output NEW_JSON` |
| session-recovery | 在隔离副本核验旧版主动投递导致的提交断链或已压缩历史重新展开。默认只检查，`--apply` 保留原文件备份后原子替换。须关闭占用该会话的应用，拒绝未知损坏或无法验证的后续操作，不调用模型 | `./scripts/session-recovery/run.sh --directory DATA_DIR --session-id ID` | `.\scripts\session-recovery\run.ps1 --directory DATA_DIR --session-id ID` |
| execution-environment | Windows x64 开发依赖准备、校验和离线 smoke。包含 Cua Driver 的 stdio 握手与工具发现、PowerShell 7、Poppler 和预装 PDF/Office 库的只读 Python。保留固定 wheel 供会话安装隔离依赖，不含 Office 渲染或公式重算。缓存位于工作树外。dev 首次获取驱动失败时其余功能可用，联网重跑 prepare 后重启 dev。显式校验和发行构建必须取得已校验的驱动和许可声明，运行时不会下载或搜索 PATH。 | `./scripts/execution-environment/run.sh prepare\|verify\|smoke [--offline]` | `.\scripts\execution-environment\run.ps1 prepare\|verify\|smoke [--offline]` |
| desktop-application | 原生桌面启动助手构建、测试与 Job 隔离 smoke；smoke 只启动自有夹具，非 Windows 明确不支持 | `./scripts/desktop-application/run.sh build\|test\|smoke` | `.\scripts\desktop-application\run.ps1 build\|test\|smoke` |
| diagnostics-smoke | 合成长会话与原生 collector 性能对照（`--native-optimized`）；`--desktop-seed <新目录>` 准备隔离会话/日志，`--desktop-augment <目录>` 加入大会话/附件；`--desktop-check <目录> --desktop-action prepare/recent/cancel/all/materials/layout/focus` 连接已授权启动的真实 Tauri WebView（Windows CDP），`layout` 核对简化首屏、折叠与键盘操作并导出指定轮数，`focus` 核对焦点刷新时列表、选择和布局稳定；可用 `--desktop-pid` 采样资源；`--desktop-verify <目录> --output <JSON>` 核对实际 ZIP 并保存脱敏证据；不发起模型调用 | `./scripts/diagnostics-smoke/run.sh` | `.\scripts\diagnostics-smoke\run.ps1` |

`tauri-runtime-regression/run.* desktop-stress --installer <精确 installer-smoke 包> --candidate-build-id <ID> --artifacts <新目录> [--duration-seconds 1800]` 在受治理的隔离安装身份下执行有界真实 WebView 光标、monitor/window 请求、reload 与穿透状态回归，保存证据并清理自有运行态。退出时核对进程和窗口归属，先隐藏本实例全部可见窗口，确认无可见窗口后才发出 WM_QUIT，限时未确认则回到原有受控清理。仅 Windows。复用 package 生命周期锁，不能与 installer matrix 同时操作该 profile。物理鼠标穿透点击、实际 mixed-DPI 跨屏拖动和用户托盘 Quit 需另行核验，不以 IPC 成功冒充体验通过。

`session-memory/run.* --directory DATA_DIR --session-id ID --compact` 只验证增量编码维护候选；加 `--apply` 才替换原文件，并保留同目录 `*.backup` 原件。维护取得会话写者和文件维护锁，拒绝损坏历史或不等价结果。中断前未发布则原件仍有效；发布后保留新版文件与原件备份。对真实用户数据操作须单独授权并关闭使用该数据的应用；本需求验证只使用隔离副本，不自动删除备份。不要求旧版本读取维护后的格式。

同一入口的 `--variant compare --baseline-ref COMMIT --repeat 1 --output NEW_JSON` 对精确恢复样本比较指定 Git 版本恢复器与当前执行加载的完整结果哈希；两者共享当前 JSONL 解码器，不是旧安装包全栈验证。不归一化新生成 epoch，非 exact 样本需另行分析。`--python PATH` 可固定子进程解释器；测量模式和维护模式的输出均不含会话正文。

Windows `dev/run.*` 会通过 `desktop-application/run.* ensure` 构建并绑定当前 worktree 的启动助手；其他平台不装配该 Windows 能力。`package/run.* runtime` 将助手及身份清单纳入版本化 payload，frozen doctor 通过构建工作区内的专用短命夹具执行 Explorer 打开与参数、证据往返校验；不启动用户应用。

`desktop-application/run.* e2e --config PRIVATE_JSON --real-calls-authorized` 在已确认的 Windows Tauri dev 中创建独立会话、发送一次配置中的 message，只允许与 executable_path/arguments 完全匹配的应用审批，并保存审批/终态截图与真实 run 回执。mode 为 accept/deny/cancel；output 必须是新建的项目外报告。它实际调用模型并可能触发后台调用，必须取得当前验证的显式授权；不能将截图或包含私有路径的报告提交。

`package/run.* runtime` 的 frozen doctor 同时验证最近轮次读取、故障文件跨实例留存和修复关联，不执行真实沙箱初始化。Windows 上还会采集两份当前内核启动凭据，经本机 DPAPI 解密后确认属于同一次启动。凭据缺失或不一致会使自检失败。报告仅记录比较结果。

> `package/run.* runtime` 的 frozen doctor 会实际解码静态 PNG/JPEG/WebP 并验证图像资产快照往返；不访问网络或调用视觉模型。

> `package/run.* runtime` 校验 Codex 配套助手及 bin 哈希清单，旧缓存缺清单时重新从锁定官方归档准备；frozen doctor 额外以无参数启动 setup helper 验证可加载性，不执行初始化或修改系统状态。

> `session-latency/run.* prepare --session-id ID --directory PATH` 在新建的项目外副本中剖析 `manager.open` 与 `start_conversation`，随后测量三次驻留准备，保存不含消息正文的 cProfile 和分阶段耗时；`--source-root DATA_PATH` 可复用固定隔离夹具。关闭 memory/IM，不启动回合或应用后台任务，禁止 HTTPX 请求及非 loopback 连接。仅复制 JSONL/persona，不能替代真实执行验收；两个平台入口参数一致。

> `session-latency/run.* paging --title TITLE --output PRIVATE_FILE` 在已确认身份的真实 Tauri CDP 中打开长会话并点击加载旧页，记录消息数量及逐帧锚点位移；不发送模型请求。两个平台入口一致。
>
> `session-latency/run.* isolated serve` 默认仍限制4次；另行获得本次授权时才可显式传 `--max-requests 6`，输入保守上界仍为100万，重启不能重置计数。`long-runtime` 在匹配本次 run 的 `llm_stream_start` 后才开始切换，并检查运行期间切换及唯一 calculate=391 结果；不再将冷准备阶段的切换冒充执行期间验收。需求120此前两轮真实调用额度均已结束，以上能力不自动授予新额度。

> `responses-smoke` 通过公共 `LanguageModel.stream()` 验证 DeepSeek V4 Flash（默认思考档位）和 Kimi K3（low）的合成工具闭环；DeepSeek 额外断言 native reasoning_tokens=0 且无推理 state，防止“请求成功但关闭思考未生效”。每模型最多 2 次请求，总计最多 4 次；HTTP 护栏拒绝重试及其它 endpoint。需单次授权和 `--allow-llm --output <新文件路径>`，不覆盖已有证据、不读用户会话。它与 `prompt-cache-smoke` 的 completed-assistant 回放均保留原生多 item 与 phase。

> 离线 HTTPX 护栏：测试前设置 `PYTHONPATH` 指向 `scripts/test`，再给 `test/run.*` 或 `check/run.* --stage backend` 传 `-p no_external_http`。它禁止 HTTPX 的非 loopback 真实网络发送，允许 MockTransport；不替代其它网络库的 mock 或真实 LLM 授权。

> `prompt-cache-smoke --deepseek-tool-loop-ab` 执行 4 次真实 DeepSeek 强制工具请求，对比当前尾部重组与 completed provider assistant/tool + superseding host snapshot 的严格 transcript append；需授权并传 `--allow-llm`。

> `prompt-cache-smoke` 中的 `synthetic_message_extension` 只扩展 JSON 消息数组，不回填 provider 真实 assistant/tool 输出，不得将其当作 provider transcript ledger 验证。

> `prompt-cache-smoke --deepseek-shape-matrix` 执行 8 次真实 DeepSeek 短输出请求，用完全相同的 warm/probe 对隔离 2/184 条消息与 0/26 个 tools 对缓存命中的影响；需授权并传 `--allow-llm`。

> `prompt-cache-smoke --deepseek-cross-user-turn` 执行 2 次真实 DeepSeek 无工具用户回合，通过完整 `Conversation` 路径验证新用户回合首请求与上一用户回合 final-wire witness 的 lineage；输出仅含统一 observation，不保留 prompt 正文；需授权并传 `--allow-llm`。

> `prompt-cache-smoke --deepseek-rollout-recovery-dialogue --source-session-ref REF --switch-model MODEL` 在临时长会话副本上执行 5 次真实请求，分别覆盖 baseline、无重启连续会话、Bridge 重启、完整应用重启和显式模型切换；报告分开给出客户端 strict-extension 与 provider cache hit；需授权并传 `--allow-llm`。

本目录包含项目所有"非写代码"操作的脚本。**开发者只应该接触：写代码 + 跑这里的脚本**，不需要记忆任何具体的 `uv run python -m ...` 命令。

| 验收入口 | 用途 | mac / linux | windows |
| --- | --- | --- | --- |
| `context-recovery-smoke/` | CPA 隔离会话：默认 137 的 3 轮用量/编辑恢复；`--scenario long-session` 为 144 的任务内压缩、显式恢复与冷恢复，预计 6 请求、硬上限 8；须单次授权，不读写用户会话 | `./scripts/context-recovery-smoke/run.sh --allow-llm --model REF --output NEW_PATH [--scenario long-session]` | `.\scripts\context-recovery-smoke\run.ps1 --allow-llm --model REF --output NEW_PATH [--scenario long-session]` |
| `image-reading-visual/` | 已核验身份的真实 Tauri 空会话中注入仅 UI 的 read_image 授权夹具、截图并验证拒绝按钮，恢复原状态；不调用模型、不验证后端授权 | `./scripts/image-reading-visual/run.sh --output-dir NEW_DIR` | `.\scripts\image-reading-visual\run.ps1 --output-dir NEW_DIR` |
| `session-latency/` | 经授权附着真实 Tauri dev CDP，交替点击两个已有会话，记录首次内容与就绪时间、请求时间；不发送模型消息，报告拒绝覆盖 | `./scripts/session-latency/run.sh --title-a A --title-b B --output PATH` | `.\scripts\session-latency\run.ps1 --title-a A --title-b B --output PATH` |
| `notification-visual/` | 经授权连接已有 Tauri WebView2/CDP，检查通知几何、点击 ActionBar 调试按钮、拖动与截图；不启动/关闭桌面主程序、不调用 LLM。显式 `restart-bridge` 可经既有supervisor重载Python。Windows 额外同步系统光标以匹配桌宠穿透；其它平台只使用 CDP 输入，未提供原生光标适配。 | `./scripts/notification-visual/run.sh inspect\|hover\|action short\|action long\|action stack\|action clear\|drag X Y\|restart-bridge` | `.\scripts\notification-visual\run.ps1 inspect\|hover\|action short\|action long\|action stack\|action clear\|drag X Y\|restart-bridge` |

`session-latency/run.* restore --session-id ID --baseline-ref HEAD --output PATH` 只读加载一次本机会话，在同一输入上比较 Git 基线与当前 rollout 恢复，报告时间和完整恢复结果摘要；不执行回合、不调用模型。基线先跑且加载器统一使用当前版本，不能冒充独立随机实验；仅从可信项目 Git revision 加载基线代码。原始会话不写入报告。

`context-recovery-smoke/run.*` 的 `--connection-name NAME` 指定已核验的 CPA 连接显示名（默认 CPA）。Windows/WebView2 桌面验收另用 `--desktop-stage open MODEL_REF` 创建专用验收会话，后续 `inspect|oversize|edit-oversize|reload|evidence|recover|success SESSION_ID` 连接已核验的真实 Tauri CDP；必须在隔离数据目录启动 runtime。`recover` 另须 `--allow-llm`，产生 1 轮 CPA 对话，产品启用的通知/记忆可能产生配套调用，执行前须一并计入授权量。其它阶段不主动发起真实模型请求；不将本 runner 用于已有用户会话。桌面 JSON/截图写入系统临时目录，跨平台入口语义一致。长会话合成夹具在候选选择与最终准入中使用同一预算压力，避免两处判定不一致。

`context-recovery-smoke/run.* --scenario long-session --allow-llm --connection-name NAME --model REF --reasoning-preset effort:low --output NEW_PRIVATE_JSON` 运行 144 的三个合成场景，默认模式仍保持 137 行为。普通请求、摘要和冷恢复共享最多 8 次 provider 调用，禁用内部重试；预计 6 次，异常立即保留失败报告。逻辑窗口最多 20,000 token；首场景由夹具在真实工具事务闭合后强制压缩，报告标为 `synthetic_force_at_completed_tool_boundary`，用于观察真实摘要承接，不代表真实满窗或自动压力复现。唯一工具只增加内存计数，不执行外部动作；失败场景明确为合成的 provider 调用前失败。报告校验最新目标/约束、已完成/运行中/未知/待处理状态、无重复工具副作用和 checkpoint 冷复用，保留源码哈希、模型配置、实际请求数、合成摘要/回答；输出拒绝仓库内路径及覆盖，临时会话建于该项目外输出目录并在结束后清理。不启动 UI、后台记忆或通知，不凭 fake 测试宣称真实模型已通过；实际运行仍须获得本次真实调用授权。

144 首场景还注入合成预算压力，要求替换完整的 fixture 工具事务，并断言生成 v4 任务锚点；避免只压缩旧宿主前缀便误称验证了当前任务摘要。此压力不是真实 provider 用量，报告用 `synthetic_retained_fixture_result_over_threshold` 明确标记。自动 JSON 断言只核对最终回答，仍需人工检查保存的摘要是否混入宿主压缩指令、虚构用户原话或误写执行状态。

`session-latency/run.* config PATH` 经授权在当前已选的 kimi-k3/max 会话中点击切换推理与模型，最终恢复原配置；报告完成上界和 HTTP 关联 ID，不调用模型。`session-latency/run.* locks --session-id ID --output PATH` 在临时副本中并发读取大会话、追加合成事件、读写合成通知库，校验追加完整性和锁计时；不修改原会话、不调用模型。两者均支持同参数的 `.sh` / `.ps1` 入口；执行前避免其它测试负载，真实模型授权由调用方另行管理。

`session-latency/run.* scroll PATH` 通过真实 Tauri CDP 切换固定短／长会话并上翻 15 次，记录逐帧位置、消息锚点、scrollTo 调用和实际加载的虚拟列表版本。`geometryFlashes` 只标记偏移先改变超过 150px、容器高度未变、锚点错位并在 50ms 内恢复的已知特征；不是所有视觉抽动的检测器，正常高度补偿不算失败。报告及截图含私有会话标识，应输出到项目外；两个平台入口语义一致，不调用模型。

`session-latency/run.* real SESSION_ID PATH cancel|continue --background-calls-authorized` 仅用于单独授权的真实模型验收：固定选中的独立测试会话为 DeepSeek V4 Flash/off，发送一次且不重试，分别测试输出后取消或单次calculate后续聊。**包括取消在内的动作可能触发后台记忆抽取与通知模型调用，授权和预算必须包含这些调用；标志只确认调用方已取得授权，不是运行时额度限制。** 缺少标志在发送前拒绝。不能使用run终态的model_calls作为总API计数（取消时可能为0）；必须对账provider调用日志。报告保存测试文本和私有标识，不提交。需求120的真实调用额度已停止使用，不能直接复用当时授权运行。

CDP等待条件使用先await加载状态模块、再同步waitForFunction的方式。当前Playwright环境中异步谓词即使最终返回false也可提前通过；不得用它证明配置完成、首输出或终态。逐帧采样的Promise由page.evaluate明确等待，不依赖该谓词。

`session-latency/run.* lock-compare --session-id ID --baseline-ref HEAD --output PATH` 在同一大会话的两个临时副本中加载实际Git基线和当前store，用相同二进制读取暂停检验写锁隔离。保留原10秒写锁超时，检查新增结果和固定读快照；没有模型请求，不能冒充原事故自然复现或历史线程归属。

`session-latency/run.* isolated prepare|serve --session-id ID --directory PATH` 是本需求独立后端实验入口：prepare复制长会话、固定短会话和persona到项目外；serve在18820启动独立bridge，保留memory与notifications，关闭IM/bedtime/idle。它不是完整用户profile克隆（不复制附件、原记忆库与IM凭据）。serve必须另获覆盖后台调用的授权，不能自动续用需求120既有额度。HTTPX同步/异步transport统一限制4次外部POST，文本JSON按wire字节保守预留至多100万输入token上界，拒绝多模态，未使用部分不按估计实际消耗宣称；budget.json存在时拒绝重启重置额度。该上界与真实usage分别对账。

`session-latency/run.* responsiveness --output NEW_JSON [--repeats 20]` 离线生成固定最近 10 轮、增长历史前缀与 64 MiB 内部记录的隔离数据，比较尾部兼容和持久索引读取；禁止网络，不访问真实用户会话。报告只覆盖存储与 JSON 编码，不代表 HTTP 或桌面首屏时间。

`session-latency/run.* desktop-responsiveness --cdp http://127.0.0.1:9222 --identity FIXTURE_IDENTITY --output NEW_DIRECTORY` 仅附着身份与源码新鲜度匹配的真实 Tauri，要求独立的 `desktop-fixture --synthetic-only` 数据。测量实际点击到真实可见消息的时间，并通过单独延迟历史及准备响应检查输入、菜单、切换与草稿；不发送消息、不调用模型。报告区分正常链路和 UI 故障注入，不将 DOM 几何等同于 GPU 绘制。`desktop-history` 同步验证首屏 10 轮、续页 30 轮及引用导航。

`session-latency/run.* desktop-growth-fixture --identity SYNTHETIC_IDENTITY --prefix-turns 100000 --output NEW_DIRECTORY` 校验源合成数据 hash，只增加长会话的旧前缀，保留最近正文逐字节相同，生成无索引的独立数据供 `desktop-responsiveness` 比较。不接受真实数据，不启动运行态；新增前缀不在原 `expected.turns` 列表中，不能用作 `desktop-history` 的 65 轮夹具。

`desktop-responsiveness` 可加 `--invalidate-derived true`，仅在上述合成副本上更新 mtime、保持正文 hash 不变，逐次覆盖派生视图失效路径。异步 UI 条件通过宿主轮询后等待已解析的布尔值，避免 WebView 对 async predicate 提前返回。

`session-latency/run.* legacy-read --source JOURNAL --output NEW_JSON [--full-compare] [--repeats 3]` 在禁止联网的临时副本上分别记录首次补建和新 store 再次打开的耗时。`--full-compare` 逐事件核对完整业务投影经过相同公开过滤后的结果。

`desktop-responsiveness` 可加 `--legacy-source JOURNAL`，使用新建的临时 `agent-friend-172-*` 夹具和关闭了自主活动的桌面实例。探针独占创建日志副本，从短会话点击打开旧会话，分别记录首次和三次重新加载 WebView 后的可见耗时。只记录计数、源 hash 与时间，禁用截图并阻止页面外部资源请求。副本和派生数据仅用于本地验证，桌面实例停止后随临时夹具一起清理。

`session-latency/run.* desktop-send-smoke SYNTHETIC_IDENTITY NEW_DIRECTORY --background-calls-authorized` 需要本次明确 LLM 授权；在已校验身份的真实 Tauri 隔离运行态中创建一个测试会话，用当前配置模型发送两条短消息，核对界面与落盘，不自动重试发送。自主活动必须已关闭；正常记忆及通知钩子仍可能产生后台模型调用，授权预算必须包含它们。报告中的客户端 run 创建时间不是服务端接收耗时，所有 provider 调用须另从日志对账。

`session-latency/run.* long-runtime DIRECTORY [REPORT_NAME]` 必须在上述独立后端已授权且尚未消耗预算时使用。临时重定向当前真实Tauri chat WebView的REST/SSE至18820，核对runtime身份后发送一次calculate任务、切换长短会话并检查通知；结束恢复原路由并重载。检查报告terminal/outcome，失败不得算通过；测试结束显式清理仅属于本次启动的独立后端进程树，保留用户要求保留的原dev。两个平台wrapper参数一致，Windows后台启动应隐藏窗口。

`notification-visual` 先用 `dev/run.* status` 核对当前 worktree、源码新鲜度与 CDP 9222 运行态。`settings inspect/off/on` 进入“设置 → 通知”操作真实声音开关；`reload-pet`、`reload-bubble`、`reload-chat` 刷新指定 WebView；`expand ID`、`close ID` 通过真实按钮检查展开/关闭；`tooltip '按钮名称'` 悬停并记录朝向、边界及桌宠 WebView 截图，不点击该按钮。使用 `--help` 查看完整命令。报告和气泡截图默认位于系统临时目录的 `agent-friend-notification-visual-117/`，可用 `--output=<私有目录>` 指定；可能包含用户通知正文，不应提交。ActionBar 的四个调试按钮仅在 dev 提供，固定文案不调用模型、不写记忆，清空仅作用于调试来源。

`notification-visual/run.* trace-close ID` 通过同一真实点击入口关闭明确 ID，记录点击前及点击后约 1.5 秒的逐帧通知顺序、退出状态、局部/桌面物理几何、CSS transform、滚动视口和 native layout/move/resize 事件；窗口查询仅在起止点及最多 4 个合并事件点执行。摘要列出存续通知最大单帧位移、最终位移及新通知补位时间，兼容 Sonner 与受控气泡列表。此命令的 JSON 不含通知正文，最终气泡截图仍可能包含正文，保持私有。

可加 `--repeat=2..4`，首次点击后每隔约 35ms 用 Enter 关闭已转移焦点的下一条消息；`--duration=500..5000` 调整点击后的观察毫秒数。探针保留原始几何；DOM 与缓存原生尺寸不一致的帧标记 uncertain，不参与最大相邻位移，也不跨不确定区间拼接帧。滚动条宽度不当作原生窗口缩放。通知 HTTP 元数据仅记录路径、方法、状态和时间，不读取正文、请求头或凭据；用于区分队列准备等待与动画耗时。

`wheel DELTA_Y [DELTA_X] [--count=1..10]` 在 ActionBar 内发送真实滚轮事件，`away` 移出桌宠供验证 hover 卸载，随后 `hover` 或 `reload-pet` 检查分页恢复。报告包含 DOM 当前页与原生设置的 `petActionBarPage`；这些操作不生成通知或调用模型。

Python通知代码调整后可显式执行 `restart-bridge`，复用前端的 `restartLocalService` 和原生supervisor进行受控重启，遵守既有活跃任务阻止条件，不绕过检查或直接杀进程。该命令只返回重启时间，不采集截图或生成调试通知；桌面主程序和voice保持运行。执行前仍须核对当前runtime归属并具有重启授权。

## 新开发者起步（一键上手）

| 步骤 | mac / linux | windows |
|---|---|---|
| 1. 安装 uv（一次性） | `curl -LsSf https://astral.sh/uv/install.sh \| sh` | `powershell -c "irm https://astral.sh/uv/install.ps1 \| iex"` |
| 2. 拉代码 | `git clone <repo>` | 同左 |
| 3. **一键初始化环境**（后端 + 固定命令运行时 + 前端依赖；缺 node/pnpm/Rust 只提示不报错） | `./scripts/setup/run.sh` | `.\scripts\setup\run.ps1` |
| 4. 配置系统凭据 `DEEPSEEK_API_KEY` | `./scripts/credentials/run.sh set-bundle deepseek` | `.\scripts\credentials\run.ps1 set-bundle deepseek` |
| 5. 启动 CLI | `./scripts/cli/run.sh` | `.\scripts\cli\run.ps1` |
| 6.（试用桌面端）启动 Tauri 开发环境，由桌面宿主管理本机服务 | `./scripts/dev/run.sh` | `.\scripts\dev\run.ps1` |

`.env` 只保留给存量 CLI / eval / CI / 临时调试；bridge / voice / dev 默认不读取仓库 `.env`。需要历史行为时显式传 `--legacy-dotenv`。

> `package` 必须显式声明渠道：`--release` 生成无凭据稳定正式包；`--trusted-beta` 生成定向内测包；`--local-test` 生成不可分发的本机测试包，裸 `all` 会 fail closed。`--trusted-beta` 会从当前 Windows 用户的系统凭据库读取完整 provider 凭据，生成文件名带 `trusted-beta-SENSITIVE` 的敏感 installer。该安装包可被提取凭据，不得公开发布；如泄露，必须在各 provider 侧更换全部凭据并重新打包。

> 每次实际构建稳定版（`runtime`、`runtime-verify`、`installer`、`all` 加 `--release`）都先抓取 `origin/main`。调用工作树必须干净且 HEAD 与本次远端提交完全一致，允许 detached HEAD。源码、版本和内置 Guide 基线须已提交并推送到主干。构建在该提交的独立工作树内完成，不带本地改动；主干随后前进不更换本次输入。`--offline` 只限制依赖下载，不能跳过来源检查。`--reuse-build-id` 还要求本次提交与原运行时来源和 Guide 完全匹配。测试包、隔离安装验证和可信内测沿用各自的来源要求。

> `all` 或 `installer` 构建稳定版时传 `--release --release-notes PATH`，输入为按 [package-release](../.cursor/skills/package-release/SKILL.md) 核对的用户说明。实际构建宿主须设置 `AGENT_FRIEND_UPDATE_PUBLIC_KEY`（受信任的 Tauri Base64 公钥文本）与 `AGENT_FRIEND_UPDATE_PRIVATE_KEY_PATH`（工作树外私钥绝对路径），有密码时另设 `AGENT_FRIEND_UPDATE_PASSWORD_PATH`（工作树外单行 UTF-8 文件绝对路径）。限制文件访问权限，避免把密钥或密码写入命令、版本库、制品目录或日志。仅稳定版桌面程序内置公钥，签名步骤独立读取私钥。
>
> `version-status` 仅报告本地预检结果（`formal.ordinary.main_check=not-checked`）。新发布或替换已有稳定版二进制前，使用项目 Python 环境并从可信来源配置同一 `AGENT_FRIEND_UPDATE_PUBLIC_KEY`，运行 `./scripts/package/run.sh release-verify --path <制品目录> [--releases-dir <制品根>]` 或 `.\scripts\package\run.ps1 release-verify --path <制品目录> [--releases-dir <制品根>]`。该命令只读核对安装器、校验文件、符号归档和 `release.json` 的 `source.main_at_build` 与 `source.commit`，复核构建时保存的 `installer_smoke` 矩阵摘要与验证输入，并验证安装器、公开清单的签名和说明一致性。发布标签须指向该提交。使用 `app_update.body` 指定的 `release-notes.md` 作为发布正文，仅上传 `app_update.assets` 列出的安装器、校验文件、安装器签名、`latest.json` 和 `latest.json.sig`。历史制品仍可查询并占用版本，缺少构建时主干记录、矩阵证据或签名材料的制品不能新发布。

> `installer-smoke` 逐项输出场景开始、结果和耗时。常规单次安装器进程最多等待 600 秒，覆盖旧载荷核验、新载荷解压和安装校验；超时仍判失败并阻止矩阵通过。中断注入的 90 秒等待和进程退出的 10 秒断言独立执行。

> frozen runtime 的 doctor/capability smoke 包含 Scheduled Task 的 Agent 工具、SQLite 到期生成和提交后中断恢复路径；该 smoke 使用确定性本地数据，不调用 LLM 或外部服务。

> frozen runtime 的 doctor 还覆盖 QQ 授权详情/按钮序列化、可信 run、单次审批回调与旧按钮拒绝。它使用本地假传输，不发送 QQ 消息、不调用 LLM，也不替代真实 QQ 客户端联合验收。

> [构建存储管理](#构建存储管理)负责空间预检、安全回收和授权位置之间的自动切换。`package plan` 可预览各卷需求，实际构建会重新核对。`version-status` 查询稳定产品版本、本机最新有效正式制品和下一 trusted-beta 版本；准备安装到当前机器时先用 `production-install-plan` 读取真实 production 注册表、active receipt 与 build identity，实际构建再附带 `--for-current-install`，降级会在创建 build workspace 前被拒绝。`version-set <semver>` 显式同步稳定产品版本。每个开发周期用 `trusted-beta-configure <next-stable-semver>` 配置一次下一稳定版本，之后脚本自动生成 `<target>-beta.<UTC YYYYMMDD>.<sequence>`；`--trusted-beta --local-test` 沿用该下一 beta 版本，只把制品标记为不可发布。正式 release 与可分发 trusted-beta 都要求 clean worktree 且同一制品不可覆盖；验证未提交代码时使用 `--local-test`，产物会标记 `NOT-FOR-DISTRIBUTION`。

> 桌面端额外需要 **Node 22+ / pnpm（`corepack enable pnpm`）/ Rust（[rustup.rs](https://rustup.rs)）**；`setup` 会检测并提示，但不替你装系统级工具。只想跑后端 CLI 可忽略这三项。

> 自定义提示音使用 Rodio/CPAL。Linux 桌面构建还需 ALSA 开发文件（Debian/Ubuntu：`libasound2-dev`；Fedora：`alsa-lib-devel`）及 `pkg-config`；由开发者按发行版安装，项目脚本不会自动安装系统依赖。Windows 使用 WASAPI、macOS 使用 CoreAudio。

## 检查计划与架构维护

在仓库根目录运行 `./scripts/check/run.sh --plan` 或 `.\scripts\check\run.ps1 --plan`。默认基线为已刷新的 `origin/main`，可用 `--base REF` 指定可信祖先。命令只查找已安装的 Python 3.12，不安装依赖或启动测试。基线不可解析或尚未集成时拒绝自动分流。

- **检查范围**。核对 base/head、`changedPaths`、逐路径依据和 `localStages`。路径覆盖提交、暂存、未暂存、未跟踪、删除及重命名前后。纯前端实现通常只选 frontend，协议涉及的层一起检查，共享基础设施和未知路径选全量。语义影响超出计划时再补相关验证。
- **架构线索**。`architectureImpact` 在当前文档中查找引用。`symbolMatches` 比较基线与工作树的 Python 定义。`fileMatches` 保留同源文件其余引用页，解析失败的文件另列入 `fileOnlyFallback`。`moduleReadmes` 列出相关顶层目录说明。`unavailable` 表示本次无法反查。命中不强制改页，未命中仍须检查新消费者与间接调用。
- **制品证据**。`windowsPackageRequired` 指示合入前是否需要安装验证，计划不启动打包或重复验证。`contentOnlyPaths` 与 installer-contract 共用基线和内容判定，列出已核实的文本、说明注释和开发依赖变化。

实际执行时去掉 `--plan`。Codex 选中多个阶段时分别运行 `--stage backend`、`--stage frontend`、`--stage rust` 中需要的项。`--stage all` 是显式全量入口。Codex 单命令串联多个阶段需要另加 `--allow-long-running`。入参 `--affected-platform` 可按平台重复传入 `macos` 或 `windows`。pytest 参数只透传给已选中的 backend。

实际执行先检查[现行架构](../docs/architecture/README.md)的引用、导航和工作区声明依赖图。默认检查涉及架构文档、执行前端阶段或已有前端依赖时，还会离线解析 Mermaid 图表。缺少解析器时，按下表用 `frontend/install` 安装依赖并保留可选依赖。其余环境会提示跳过图表解析。纯文档变更可能没有产品阶段，仍需执行一次默认检查。

## 脚本清单

| 脚本 | 用途 | mac/linux | windows |
|---|---|---|---|
| `command-runtime/` 会话工作区原生验证 | Windows 用已校验的固定后端和已就绪的沙箱身份验证隔离样例。默认 `artifact` 验证私有产物的原身份维护。`--case safety` 验证对象和权限边界。`--case descendant` 验证子进程存活时的资源状态。`--case production` 用生产维护进程验证目录枚举权限、单文件内容授权和按句柄回收。`--case reliability` 在历史子目录持续拒读时实测原会话沙箱与宿主命令、附件、独立会话、重开和新产物，确认 Bridge 拒绝旧计量请求。宿主只运行固定的本地计数器。`--case reliability-capture` 额外采集桌面左上角 64×64 区域并通过 `view_image` 校验。这两项均不开启受管网络，不调用 MAA。`--case workflow` 覆盖持续拒读下的命令、附件、截图和 MAA 预检。截图需交互桌面。MAA 在禁网沙箱返回 10013 或 11001 时仅验证启动和退出。已有 Codex home 可能留下运行日志。不使用生产故障目录，不初始化或修复沙箱账号，不申请 UAC，不调用模型、刷新模型价格或执行真实业务。报告使用新 JSON 路径，保留夹具路径和未通过项。mac/linux 记录 `not_applicable` | `./scripts/command-runtime/run.sh workspace-probe [--case artifact\|safety\|descendant\|production\|workflow\|reliability\|reliability-capture] --report <新JSON路径>` | `.\scripts\command-runtime\run.ps1 workspace-probe [--case artifact\|safety\|descendant\|production\|workflow\|reliability\|reliability-capture] --report <新JSON路径>` |
| `command-runtime/` 管理员工作区恢复资格 | `preflight` 只读检查安装测试身份的路径和可选候选包。`pins` 用现有受限账户验证固定句柄。`prepare-install` 为明确验证的候选创建全新受保护的隔离安装。`prepare-fixture --capability count\|read\|delete` 创建隔离样本，状态和票据目录权限不合格时停止。两个准备入口均要求 `--smoke-build-report <报告> --release-sha256 <构建时登记的release.json SHA256>`，报告必须使用新路径。`count` 仅为桌面探针准备拒读目录。`run-fixture` 在写入票据前拒绝计量恢复。旧版 `read`、`delete` 资格入口缺少聊天窗口上下文，会返回 `workspace_admin_chat_required`，不能据此认定当前安装版已通过管理员验收。 | `./scripts/command-runtime/run.sh workspace-admin-probe --case preflight --report <新JSON>`（非 Windows 记录不适用） | `.\scripts\command-runtime\run.ps1 workspace-admin-probe --case preflight --report <新JSON>` |
| `command-runtime/` 隔离构建身份保护 | Windows 同机的离线 `installer-smoke-build` 专项。先用 `plan` 核对源码、Guide、已存在的构建状态目录和本机身份，取得计划摘要、nonce 与本轮私有短目录 `D:\af191-<完整128位随机标识的Base32编码>`。如需单独诊断已登记的同工作树失败构建，在两步中都加 `--doctor-build-id <构建ID>`，绑定原构建身份和关键文件哈希，先核验内嵌身份再运行该目录的冻结 doctor。原始输出分存 `doctor.stdout.bin` 与 `doctor.stderr.bin`，`originalNativeExit` 保留 doctor 原始退出码。仅诊断时可在两步同时加 `--capture-native`，只观测本轮 doctor 进程，异常证据写入 `doctor.native.json`。如获准留存私有转储，再加 `--capture-dump`，仅未处理的异常生成 `doctor.native.dmp`，不上传。诊断只代表原构建，不编译、不替代新候选验收。经用户明确批准本次两份身份副本后，保留三个路径及版本参数，改用 `--case run --nonce <32位随机标识> --approved-plan <64位摘要>`。只复制 `.sandbox/setup_marker.json` 和含本机沙箱账户凭据的 `.sandbox-secrets/sandbox_users.json`，锁定原件和副本，隔离构建数据、日志及临时目录，不经 Explorer 转发。拒绝意外的沙箱初始化或提权。结束后核对副本清理回执，异常保留现场，禁止递归删除或复用旧目录。后续安装验证单独使用隔离桌面身份保护入口。 | `./scripts/command-runtime/run.sh workspace-build-guard --help`（非 Windows 不构建） | `.\scripts\command-runtime\run.ps1 workspace-build-guard --case plan --guide-repo <Guide绝对路径> --guide-commit <40位提交> --state-dir <已有状态目录>` |
| `command-runtime/` 隔离桌面身份保护 | 仅限 Windows 同机且已经独立校验的 installer-smoke 候选。`plan` 核对候选、现有本机身份和对象元数据。须针对这次复制另获明确许可，才可把同一组参数改为 `--case hold --approved-plan <计划摘要>`。只复制 `.sandbox/setup_marker.json` 与含账号凭据的 `.sandbox-secrets/sandbox_users.json` 到全新测试 home，不解析、散列或输出其内容。持锁期间 AF 初始化和修复不可用，禁止运行其它沙箱配置程序。确认得到 `guarded` 后才可开始已获许可的桌面验收。核实测试实例、后代与本地模型替身全部退出后，另一次调用加 `--case cleanup --approved-plan <同一摘要> --consumers-closed` 请求定点清理。须以守护进程返回 `cleaned` 为准。守护进程异常退出时，先核实所有测试进程退出，再用相同构建参数与 `--case reconcile --approved-plan <同一摘要> --consumers-closed` 复核私有回执。只允许按句柄移除已登记且身份一致的副本，缺失回执时须保留现场，禁止递归清理或覆盖旧 home。 | `./scripts/command-runtime/run.sh workspace-identity-guard --help`（非 Windows 不操作身份） | `.\scripts\command-runtime\run.ps1 workspace-identity-guard --case plan --smoke-build-report <标准构建报告> --release-sha256 <构建时登记的release.json SHA256>` |
| `command-runtime/` 隔离桌面工作区验收 | 仅限受保护身份保持 `guarded` 期间和 `prepare-fixture --capability count` 的新回执。先 `prepare`，再用相同参数 `start` 常驻。按输出的地址、连接名称、模型和私有目录中 `loopback.json` 的临时测试密钥，在候选 GUI 配置本机 Chat Completions，禁止粘贴真实凭据。后续 `--case status\|seed\|restart\|stop --fixture-id <相同ID>`。`seed` 仅写该会话的一条新 `session_meta`。`start` 按本次 PID 和启动会话的载荷校验进度等待，启动总上限 300 秒，校验结束后等候本实例 CDP 最多 60 秒。启动出错时，控制器保留原始错误和所属 Windows Job 的清理回执。按 `prompts` 分别发送两个 `first`，各收到回执并执行一次后再分别发送 `retry`。两次续行均完成后，发送 `python_healthy`，用受管 `python` 导入 `pypdf`。宿主为每个阶段绑定独立空计数文件，业务命令仅追加自己的标记。`status` 的 `managedPython` 核对原始回执、退出码、受限身份、环境版本、五个计数各为 1 和 `privateDirectoryDenied` 仍为真。每阶段最多派发一次，最多 64 次本地请求。用户自行确认命令，无需修复目录权限。`restart` 仅重启受管测试 GUI，`stop` 等待所属进程和本地替身退出后报告 `closed`，再另行清理身份。无外部模型、MAA、账号初始化或数据删除。 | `./scripts/command-runtime/run.sh workspace-desktop-probe --help`（非 Windows 不启动） | `.\scripts\command-runtime\run.ps1 workspace-desktop-probe --case prepare --fixture-id <回执ID> --approved-plan <保护摘要> --smoke-build-report <标准构建报告> --release-sha256 <构建时的release.json摘要>` |
| `command-runtime/` 原生生命周期资格探针 | `lifecycle-probe` 使用已准备且校验通过的固定 payload、临时 HOME/CODEX_HOME 和独立 Windows Job，实测普通 RPC 长轮询下的终止请求、执行服务丢失和根进程退出后的后代存活；最后确认 Job 内进程归零。仅为宿主进程与协议证据，不初始化沙箱、不提权、不联网、不调用模型，不证明沙箱准备可取消。报告必须用新路径；mac/linux 返回 not_applicable，不运行 Windows 测试 | `./scripts/command-runtime/run.sh lifecycle-probe --report <新JSON路径>` | `.\scripts\command-runtime\run.ps1 lifecycle-probe --report <新JSON路径>` |
| `command-runtime/` 宿主命令与工作区预留 | `host-lifecycle-probe` 在 Windows 临时用户目录和独立 Job 中经真实宿主工具执行固定离线夹具，覆盖正常退出、非零退出、取消、超时、执行器丢失和根退出后仍存活的子进程。增加跨会话对照，在另一命令留下子进程时验证 12 次正常退出和一次超时。核对产品 Job、两类工作区预留、业务结果与下一条健康命令。执行器丢失用例显式关闭并重开隔离运行时。只使用已校验的本机固定后端，不读生产沙箱身份，不初始化沙箱，不提权，不请求模型。报告及同名 `.sources.zip` 必须使用新路径。mac/linux 返回 `not_applicable` | `./scripts/command-runtime/run.sh host-lifecycle-probe --report <新JSON路径>` | `.\scripts\command-runtime\run.ps1 host-lifecycle-probe --report <新JSON路径>` |
| `command-runtime/` 受限命令故障与受管 Python 验收 | Windows 仅在候选隔离 GUI 已关闭、同一 installer-smoke 身份仍为 `guarded` 时串行运行。默认 `--case lifecycle` 对两种工具各丢弃一次真实启动成功回复，保留后续退出通知，并验证受限命令的非零退出、取消、超时、执行器丢失、存活后代和重开后的健康调用。另用 `--case managed-recovery` 验证同一候选的受管 Python 准备、重建及后续执行。两个 case 各用新报告和独立临时目录，禁止生产身份、初始化、修复和提权。外层 Job 限时 480/900 秒，清场不计为业务结清。 | `./scripts/command-runtime/run.sh workspace-failure-lifecycle-probe --help`（非 Windows 不运行） | `.\scripts\command-runtime\run.ps1 workspace-failure-lifecycle-probe --case lifecycle --smoke-build-report <标准构建报告> --release-sha256 <构建时的release.json摘要> --approved-plan <保护摘要> --report <新JSON路径>` |
| `command-runtime/` 跨重启预留核对 | 只覆盖并恢复本脚本使用的三个环境变量，保留其它变量及 Windows 子进程继承的空值。Windows 下 `prepare` 创建合成的未知预留，输出 `fixture_id` 与 `receipt_sha256`。用户自行在同一机器选择“重新启动”后，以同一用户和同一份源码运行 `verify`，传入原始标识和摘要。脚本不会重启系统，不启动业务进程，不使用生产会话、沙箱或模型，不提权。测试目录通常为 `%LOCALAPPDATA%\agent-friend-reboot-probe-<ID>`，保留 `prepare.json` 和 `verified.json` 供复核，验收后可自行移除对应的测试目录。mac/linux 返回 `not_applicable` | `./scripts/command-runtime/run.sh workspace-reboot-probe --case prepare`，复验用 `--case verify --fixture-id <ID> --receipt-sha256 <摘要>` | `.\scripts\command-runtime\run.ps1 workspace-reboot-probe --case prepare`，复验用 `--case verify --fixture-id <ID> --receipt-sha256 <摘要>` |
| `build-storage/` | [配置首选与备选根、盘点、回收、复核固定与中断对象](#构建存储管理)。仅需已安装的 Python 3.12，不同步项目依赖 | `./scripts/build-storage/run.sh status\|inventory [--scan]\|configure --fallback-root PATH\|gc [--apply]` | `.\scripts\build-storage\run.ps1 status\|inventory [--scan]\|configure --fallback-root PATH\|gc [--apply]` |
| `setup/` | 一键环境初始化（检查 uv → `uv sync` → 准备固定命令运行时 → 提示配置系统凭据 → 尽力装前端依赖 → 检查 cargo（桌面开发）和 rustfmt（完整 Rust 检查）；命令运行时失败会阻止 setup，缺 node/pnpm/Rust 只提示不报错） | `./scripts/setup/run.sh [--clean]` | `.\scripts\setup\run.ps1 [--clean]` |
| `command-runtime/` | 准备、校验并输出产品固定版本的官方 Codex 命令运行时；`ensure` 使用按 vendor lock 内容寻址的用户级共享 cache，供 setup/dev/bridge 幂等调用并跨 worktree 复用，下载或完整性失败会阻止开发 runtime；`dev status/stop` 保持只读。`status` 检查产品隔离的 Windows 沙箱身份，`setup` 通过管理员流程初始化或修复，提权前由宿主准备目录；旧目录访问失败时只为当前用户补充明确产品目录的权限及 Codex home 内的继承权限，保留其它 ACE 与受保护子目录 ACL；已授权命令的有界自动恢复可进入同一流程；`home-smoke --home <已有沙箱目录> --report <JSON路径>` 是 Windows 专项，验证管理员新建配置的可读性，并用真实只读/可写命令验证宿主目录修复，禁止重新初始化共享沙箱账户，无网络、无真实 LLM；`smoke` 无网络、无真实 LLM 地验证 buffered、streaming、显式 host-user、模型可见精确终止、只读沙箱与直接 PowerShell argv；`network-smoke` 显式访问 GitHub API，验证公共 Tool 的 managed HTTPS 通道；`skill-install-smoke` 把公开测试 Skill 安装进隔离临时 catalog 并验证无重启发现 | `./scripts/command-runtime/run.sh ensure\|prepare\|doctor\|path\|status\|setup\|smoke\|network-smoke\|skill-install-smoke\|home-smoke` | `.\scripts\command-runtime\run.ps1 ensure\|prepare\|doctor\|path\|status\|setup\|smoke\|network-smoke\|skill-install-smoke\|home-smoke` |
| `agent-friend-guide/` | 准备并校验受管的公开 Guide checkout；`verify` 只读并在成功/失败时回显 checkout 身份，非默认 `--guide-repo` 必须配 `--guide-commit <预期完整 SHA>`，不联网确认最新版本或自动更新，dirty 状态表示校验工作树而非已提交快照；生成完整 Skill ZIP + 兼容 manifest，或通过 `gh` 以 draft-assets-publish 顺序创建并复核 immutable release；仅在桌面基线需要刷新时从已提交且 origin 可见的精确 commit 同步 builtin。包允许 references/scripts/assets 等任意正常资源，构建和更新均不执行包内脚本 | `./scripts/agent-friend-guide/run.sh prepare\|status\|verify ...` / `build-release\|publish-release --release-sequence N --min-product-version X --max-product-version-exclusive Y ...` / `sync --guide-commit SHA` | `.\scripts\agent-friend-guide\run.ps1 prepare\|status\|verify ...` / `build-release\|publish-release --release-sequence N --min-product-version X --max-product-version-exclusive Y ...` / `sync --guide-commit SHA` |
| `worktree-cleanup/` | 为项目级 `$clean-agent-friend-worktrees` 提供确定性盘点与删除门禁：区分 clean、主干已包含/patch-equivalent、分支独有提交、未引用 detached HEAD、dirty/untracked、活动进程和 dev runtime lease；删除前绑定 exact path + HEAD + dirty fingerprint，只移除 worktree、不删除分支；`--sizes` 按需执行完整体量扫描 | `./scripts/worktree-cleanup/run.sh inventory --json [--sizes]` | `.\scripts\worktree-cleanup\run.ps1 inventory --json [--sizes]` |
| `credentials/` | 管理本机系统凭据（status / set / delete / set-bundle；不打印明文 secret） | `./scripts/credentials/run.sh status` | `.\scripts\credentials\run.ps1 status` |
| `owner-tools/` | 管理本机 Owner Mode 的记忆 Inspector 能力文件；状态位于 production settings namespace，安装升级不会覆盖，修改后需重启应用 | `./scripts/owner-tools/run.sh enable-memory-inspector\|disable-memory-inspector\|status` | `.\scripts\owner-tools\run.ps1 enable-memory-inspector\|disable-memory-inspector\|status` |
| `social-platform-connectors/` | 准备并校验固定版本的小红书本地 connector（Windows 使用固定源码、便携 Go 与受控兼容补丁做可复现构建：禁用会被 Defender 隔离的 `Leakless` helper，并把搜索等待收窄到结果状态；macOS/Linux 下载官方制品），通过 `status/login --platform xiaohongshu\|bilibili` 查看脱敏状态或启动平台本地登录，显式运行最多两条只读真实平台 smoke，用 `quality --allow-platform-network --allow-web-network` 对冻结的 16 个公开目标运行生产平台搜索/读取与 `web_search` 对照评测（相邻 case 默认间隔 15 秒，并记录分阶段耗时；可显式调整间隔与小红书搜索专用实验超时；授权/访问/限流阻塞时提前停止），或用 `agent-smoke --allow-llm` 在受控平台 fixture 上复验真实模型的授权续跑；Bilibili 匿名优先，主动登录时二维码只在授权卡内展示、Credential 进入 system keyring；不接收 Cookie/密码，不修改杀毒软件，不提供远端服务 | `./scripts/social-platform-connectors/run.sh setup\|status\|login\|smoke\|quality\|agent-smoke [...]` | `.\scripts\social-platform-connectors\run.ps1 setup\|status\|login\|smoke\|quality\|agent-smoke [...]` |
| `agentic-research-replay/` | 073 自主研究回放：`fixture` 用 fake LLM/平台验证一次用户输入下的 creator search → works → 回答；`real-agent` 必须显式允许真实 LLM 与平台网络；`audit-session` 只读真实会话并输出脱敏工具序列、UID、作品 URL 与计数 | `./scripts/agentic-research-replay/run.sh fixture\|real-agent\|audit-session [...]` | `.\scripts\agentic-research-replay\run.ps1 fixture\|real-agent\|audit-session [...]` |
| `cli/` | 启动 CLI 调试 UI（默认 in-process；加 `--bridge URL` 连远端 bridge） | `./scripts/cli/run.sh [--bridge URL]` | `.\scripts\cli\run.ps1 [--bridge URL]` |
| `pokemon/` | 168 火红实验：安装 AF 个人 Skill、外置 mGBA 和有界控制，不加入安装包。`update` 校验旧文件清单并备份升级，保留实例绑定；`watch-desktop --session-id ID --max-seconds N --output NEW_JSON` 观察下一次用户从桌面启动的本会话运行，到时取消并暂停，不发消息/模型请求、不自动授权；日志按文件身份/偏移续读轮转，Windows共享删除，终态将逻辑调用数与API对账（HTTP重试单独保留）。个人脚本支持 `begin`/`finish`、有界 `dialogue`、稳定截图与近期尝试提示；exec_command.output_images 复用 read_image scope，同次返回最多 8 张图。`verify-visual` 仅对暂停实例做无 LLM 对话 smoke，先保存并在 finally 恢复原状态（会临时按 B）；报告在实例目录。`test`/`verify-emulator` 无真实 LLM；`play`/`continue-play` 必须获本次授权并传 `--allow-llm`、模型、推理档位及调用/时长上限；continue 保留原预算；`recover` 显式配对故障恢复。`emulator-prepare` 准备自制测试 ROM（Windows 可下载官方 mGBA，其他平台传 --emulator）；`verify-emulator --instance PATH` 仅操作测试实例；`fetch-candidate --url URL --source-page URL` 仅在明确要求时准备仓库外候选，不宣称来源许可或语言已验证 | `./scripts/pokemon/run.sh install\|update\|watch-desktop\|doctor\|prepare\|launch\|status\|observe\|act\|checkpoint\|pause\|resume\|play\|continue-play\|recover\|test\|emulator-prepare\|verify-emulator\|verify-visual\|refresh-test-adapter\|fetch-candidate` | `.\scripts\pokemon\run.ps1 install\|update\|watch-desktop\|doctor\|prepare\|launch\|status\|observe\|act\|checkpoint\|pause\|resume\|play\|continue-play\|recover\|test\|emulator-prepare\|verify-emulator\|verify-visual\|refresh-test-adapter\|fetch-candidate` |
| `bridge/` | 启动 agent-bridge HTTP SSE 服务（启动前幂等准备固定命令运行时，失败时不启动；默认 `127.0.0.1:18800`；默认系统凭据，不读 `.env`；存量 fallback 传 `--legacy-dotenv`） | `./scripts/bridge/run.sh [--legacy-dotenv]` | `.\scripts\bridge\run.ps1 [--legacy-dotenv]` |
| `dev/` | 桌面与 web 后台输出均走有界轮转，旧巨大日志保留 7 天； **一键启动桌面或 web 开发运行态**（真正启动前幂等准备固定命令运行时，失败时不获取 lease、不启动部分服务；`status/stop` 不下载。当前默认是“当前用户机器上单个 agent-friend dev runtime”：启动前获取用户级 lease，并检查 production/dev 共享的桌面 owner evidence；已运行的安装版或 dev 壳会明确拒绝新 dev，脚本不自动结束它。`status` 同时显示 lease、桌面 owner 及最近一次实例仲裁事件。lease 记录 owner PID / PID 启动标识 / worktree / repo / branch / mode / ports；未知端口占用永不自动结束；stale lease 会安全回收。默认 Tauri：脚本只准备配置/tunnel 并启动桌面壳，`agent_bridge` 与 `voice_bridge` 由 Tauri Core 作为唯一 owner 启停和清理；Tauri stdout/stderr 与退出码额外镜像到有界轮转的 `tauri.log.dev*`（默认最多 3 × 5 MiB）；`--web`：没有 Tauri Core，仍由脚本托管两个 bridge；Windows Tauri 默认暴露 WebView2 CDP 到 `127.0.0.1:9222`，可用 `--cdp-port <port>` 改端口或 `--no-cdp` 关闭；`--voice` 启动 cloudflared 并把临时 URL 注入本次 voice_bridge；`--no-voice` 显式跳过语音服务；默认系统凭据、不读 `.env`，存量 fallback 传 `--legacy-dotenv`；打包 sidecar 交付不属于当前 source/dev 托管能力。） | `./scripts/dev/run.sh [status\|stop\|takeover] [--web] [--voice] [--no-voice] [--cdp-port PORT] [--no-cdp] [--legacy-dotenv] [--config-mode=MODE] [前端参数]` | `.\scripts\dev\run.ps1 [status\|stop\|takeover] [--web] [--voice] [--no-voice] [--cdp-port PORT] [--no-cdp] [--legacy-dotenv] [--config-mode=MODE] [前端参数]` |
| `desktop-instance-matrix/` | 桌面实例身份的确定性源码矩阵：运行 Rust 身份/冷启动门禁/转发测试，以及 install profile、dev owner、诊断 producer-consumer 契约测试。默认明确报告真实 Windows 安装矩阵未执行；`--windows-real` 在没有受治理制品时 fail closed，不会把源码测试冒充安装验收。 | `./scripts/desktop-instance-matrix/run.sh [--windows-real]` | `.\scripts\desktop-instance-matrix\run.ps1 [--windows-real]` |
| `voice/run` | 启动 voice-bridge 控制平面 + LLM 入站代理（默认 `127.0.0.1:18900`；默认系统凭据，不读 `.env`；存量 fallback 传 `--legacy-dotenv`） | `./scripts/voice/run.sh [--legacy-dotenv]` | `.\scripts\voice\run.ps1 [--legacy-dotenv]` |
| `voice/tunnel` | 启动 cloudflared 公网穿透样例（仅 mac/linux；详见脚本头部注释；windows 自行起隧道） | `./scripts/voice/tunnel.sh` | （单端例外） |
| `voice-smoke/run` | **Windows 真机语音 smoke 一键启动**：拉起 agent_bridge、cloudflared、voice_bridge、本地 HTTP server，自动回填 `VOICE_BRIDGE_PUBLIC_URL`，然后访问 `voice_bridge/smoke/`。⚠️ 触发真实火山 RTC + DeepSeek 调用 | （单端例外：仅 Windows） | `.\scripts\voice-smoke\run.ps1` |
| `render-trace/` | 119：按需采集 PresentMon 进程/swapchain 呈现数据；doctor 不采集；capture 需 Windows 管理员权限、显式本地工具和 PID，限时限量、禁用输入跟踪、不自动下载/提权；summarize 可跨平台离线运行，原始数据不默认加入诊断包 | `./scripts/render-trace/run.sh doctor` | `.\scripts\render-trace\run.ps1 doctor` |
| `voice-latency-lab/` | 语音延迟实验自动化：`fixtures` 本地解码火山 callback fixture；`replay` 对运行中的 voice_bridge 仿真火山 callback + CustomLLM 流式请求（默认不调真实 LLM，需显式 `--allow-llm`）；`matrix` 自动拉起隔离的 agent_bridge / voice_bridge，按 baseline / short_reply / max_tokens_64 做真实 LLM A/B smoke（需授权并传 `--allow-llm`）；`live` 自动拉起隔离服务 + cloudflared + Chromium fake microphone（生成音频默认带 8s 前置静音），跑真实火山 RTC/ASR/TTS + LLM 短通话（需授权并传 `--allow-live`）；`summarize` 按 trace_id 汇总日志分段 | `./scripts/voice-latency-lab/run.sh live --allow-live` | `.\scripts\voice-latency-lab\run.ps1 live --allow-live` |
| `context-usage-smoke/` | 123 真实 usage 锚点 smoke：合成隔离会话、逻辑预算压力、真实工具续轮和 rollout 重载；预期 4 次请求、硬上限 5 次，需 `--allow-llm`；报告不可覆盖 | `./scripts/context-usage-smoke/run.sh --allow-llm --output <new-report.json>` | `.\scripts\context-usage-smoke\run.ps1 --allow-llm --output <new-report.json>` |
| `context-compaction-smoke/` | 063 上下文压缩真实 LLM 验收：在隔离临时会话中验证 usage 校准、长历史摘要质量、原始事件保留与进程重启后 checkpoint 复用；固定 1 次摘要 + 3 次对话调用，需授权并显式传 `--allow-llm` | `./scripts/context-compaction-smoke/run.sh --allow-llm` | `.\scripts\context-compaction-smoke\run.ps1 --allow-llm` |
| `deepseek-vision-smoke/` | DeepSeek 按需图像传输验证：合成 PNG/JPEG/WebP 工具结果，固定 3 次生成、无 Files API 上传；不覆盖 Agent 工具选择，需授权并显式传 `--allow-llm` | `./scripts/deepseek-vision-smoke/run.sh --allow-llm` | `.\scripts\deepseek-vision-smoke\run.ps1 --allow-llm` |
| `prompt-cache-smoke/` | Prompt cache 真实 A/B：Kimi 对比动态时间、动态 memory 与稳定 session cache key；DeepSeek 对比公共前缀、严格 append-only continuation、完整 Conversation 跨用户回合 lineage 与 rollout 重启恢复。可用 `--deepseek-production-shape` 加入 184 条前缀消息和 26 个稳定工具 schema，`--deepseek-long-session-dialogue --source-session-ref REF [--dialogue-turns 3]` 执行普通长会话，或 `--deepseek-rollout-recovery-dialogue --source-session-ref REF --switch-model MODEL` 覆盖无重启/Bridge 重启/应用重启/模型切换；单次模式最多 8 次短输出请求，不输出会话正文，需授权并显式传 `--allow-llm` | `./scripts/prompt-cache-smoke/run.sh --allow-llm` | `.\scripts\prompt-cache-smoke\run.ps1 --allow-llm` |
| `prompt-cache-report/` | 从现有 `agent_bridge.log*` 或显式日志文件聚合版本化 prompt-cache observation，输出 JSON / Markdown 的 token 加权比例、请求比例、read/write/other、coverage、时延、关键分段，以及按最早断点域互斥归因的跨用户回合 lost-prefix token 机会排序；只读，不调用 LLM | `./scripts/prompt-cache-report/run.sh [--input PATH] [--format json\|markdown] [--output PATH]` | `.\scripts\prompt-cache-report\run.ps1 [--input PATH] [--format json\|markdown] [--output PATH]` |
| `test/` | 跑 pytest（参数透传；可选 HTTPX 离线护栏见页首） | `./scripts/test/run.sh` | `.\scripts\test\run.ps1` |
| `session-query-benchmark/` | 118 合成长会话离线对照，比较固定旧 history adapter 与当前读取路径，检查正文/顺序/范围/截断并记录耗时及读取量；不读用户数据、不调用 LLM，输出必须为新文件 | `./scripts/session-query-benchmark/run.sh --output /tmp/query-report.json [--payload-mib 16 --repeats 3]` | `.\scripts\session-query-benchmark\run.ps1 --output .tmp/query-report.json [--payload-mib 16 --repeats 3]` |
| `responses-smoke/` | 原生 Responses 合成工具闭环（默认，每供应商最多 2 次）；`--custom` 走通用 Responses，`--custom-chat` 走通用 Chat（Kimi K2.6）或 `--scenario nonstream-json`（每供应商最多 1 次）；默认拒绝真实请求，不自动重试，只写脱敏证据 | `./scripts/responses-smoke/run.sh --allow-llm --provider both --output <new.json>` | `.\scripts\responses-smoke\run.ps1 --allow-llm --provider both --output <new.json>` |
| `model-connections-smoke/` | `--custom` 通过自定义目录装配通用协议； 隔离数据库中的真实记忆抽取/协调/落库、摘要续聊及通知；DeepSeek Responses、Kimi Responses/Chat，每路最多 10 次生成，不自动重试 | `./scripts/model-connections-smoke/run.sh --allow-llm --route all --output <new.json>` | `.\scripts\model-connections-smoke\run.ps1 --allow-llm --route all --output <new.json>` |
| `notification-smoke/` | 117 通知生成的三次有界真实 smoke：默认模型最低档、本地 persona 与只读复制的真实记忆快照；不写生产记忆、会话或通知、不发送 IM；`--prepare-only` 零调用预检，实际执行需授权及 `--allow-llm`。`--output` 必须为 Git checkout 外的新绝对路径；旁边 `<报告名>.inputs/` 保存最终 ModelRequest 与不含 headers/凭据值的 wire JSON，仍含私有人格/记忆，禁止提交或复制进文档；拒绝覆盖 | `./scripts/notification-smoke/run.sh --allow-llm --output <new.json>` | `.\scripts\notification-smoke\run.ps1 --allow-llm --output <new.json>` |
| `assistant-phase-smoke/` | 115 DeepSeek Flash 图片 → Agent → 产品事件/rollout 阶段闭环；需单次授权，最多两次生成（各 1024 输出 token），图像通过工具结果提供、无独立上传，拒绝重试；隔离数据且不覆盖证据 | `./scripts/assistant-phase-smoke/run.sh --allow-llm --output <new.json>` | `.\scripts\assistant-phase-smoke\run.ps1 --allow-llm --output <new.json>` |
| `assistant-phase-desktop/` | 115 已授权桌面验收用合成夹具：seed 只新建可识别会话；probe 连接真实 WebView2 CDP 检查折叠/历史用时、入口文字对齐/字号/细线/hover，以及发送排队→实际开始的计时头显隐、运行/中性停止/完成摘要、尾部活动时序/几何/终态去重，不调用模型，不覆盖报告。实时状态为 UI-only 合成注入，执行前核对 dev 实例；夹具不是模型 E2E，CDP 路径只适用于支持该端点的平台 | `./scripts/assistant-phase-desktop/run.sh seed --fixture <new.json>`；`probe --fixture <json> --output-dir <new-dir>` | `.\scripts\assistant-phase-desktop\run.ps1 seed --fixture <new.json>`；`probe --fixture <json> --output-dir <new-dir>` |
| `memory-eval/` | 可恢复的 memory 召回评测：首次 ingest 触发真实 LLM（需授权），逐 fragment 记录抽取状态 / 原始响应并持久化 case DB / checkpoint；`--replay` 在同一抽取产物上对照结构化或生产 unified 检索，0 次 LLM；`--stability-probe` 可重复固定小样本并断点续跑；hybrid 未 ready 时 fail-closed | `./scripts/memory-eval/run.sh --retrieval-mode keyword\|hybrid\|legacy-keyword\|unified-keyword\|unified-hybrid [--workspace DIR] [--resume\|--replay]` 或 `./scripts/memory-eval/run.sh --stability-probe --stability-fragments 30 --stability-repeats 3 [...]` | `.\scripts\memory-eval\run.ps1 [...]` |
| `memory-retrieval-benchmark/` | M48.0 本地检索底座 benchmark 与生产 ONNX 资产安装：默认验证 ONNXRuntime + 量化 BGE-small-zh + sqlite-vec；`--install-production-assets [DIR]` 只安装锁定 revision 的生产资产；**不调用外部 LLM**，首次运行会下载可选依赖和模型权重 | `./scripts/memory-retrieval-benchmark/run.sh [--install-production-assets [DIR]\|--corpus-size N]` | `.\scripts\memory-retrieval-benchmark\run.ps1 [...]` |
| `agent-eval/` | 跑 [Agent 行为契约评测](../agent_eval/README.md)（契约范围以目录与用例为准，支持用 `runtime_now` 固定跨日 case 的可信时钟，并用 `surface` 验证产品入口相关行为；⚠️ 触发**真实 LLM**，C2 可能触发 Tavily，部分契约使用 case-local fake tool；需授权；脚本强制 Python UTF-8 输出；凭据默认走 runtime_config / 系统凭据，存量 `.env` 需 `AGENT_FRIEND_CONFIG_MODE=legacy-dotenv`；默认写 `agent_eval/reports/`，加 `--baseline` 写 `agent_eval/baselines/`，不入 `check` 真实门禁） | `./scripts/agent-eval/run.sh [--contract ID] [--case C11-01] [--limit-cases N] [--baseline]` | `.\scripts\agent-eval\run.ps1 [...]` |
| `lint/` | lint 检查（`ruff check` + `ruff format --check`；任一子检查失败即返回非零退出码） | `./scripts/lint/run.sh` | `.\scripts\lint\run.ps1` |
| `fix/` | 自动修复（`ruff check --fix` + `ruff format`） | `./scripts/fix/run.sh` | `.\scripts\fix\run.ps1` |
| `typecheck/` | mypy 类型检查 | `./scripts/typecheck/run.sh` | `.\scripts\typecheck\run.ps1` |
| `check/` | [查看检查计划、反查架构资料并按影响范围验证](#检查计划与架构维护)。省略 `--plan` 执行检查，单阶段用 `--stage`。 | `./scripts/check/run.sh [--plan] [--base REF]` 或 `--stage affected\|backend\|frontend\|rust\|all` | `.\scripts\check\run.ps1 [--plan] [--base REF]` 或 `--stage affected\|backend\|frontend\|rust\|all` |
| `frontend/install` | 安装前端依赖（检查 node 22+ / pnpm → `pnpm install` @ frontend/） | `./scripts/frontend/install.sh` | `.\scripts\frontend\install.ps1` |
| `frontend/dev` | 单独启动 `pnpm tauri dev`，日常开发优先使用 `dev/` | `./scripts/frontend/dev.sh` | `.\scripts\frontend\dev.ps1` |
| `frontend/web` | 仅启动前端 web dev server（浏览器调试，不编译 Rust；访问 /pet.html、/chat.html） | `./scripts/frontend/web.sh` | `.\scripts\frontend\web.ps1` |
| `frontend/build` | 只构建生产前端静态资源（`pnpm run build`），用于暴露 dev/prod 编译差异；正式 Windows 安装包统一走 `package/` | `./scripts/frontend/build.sh` | `.\scripts\frontend\build.ps1` |
| `rust-check/` | Tauri Core rustfmt 检查 + 测试 + release profile 编译检查；Windows 通过 SDK mt.exe 为受治理 target 内的测试程序补 Common Controls v6 manifest，产品资源不变 | `./scripts/rust-check/run.sh` | `.\scripts\rust-check\run.ps1` |
| `power-policy-smoke/` | Windows 真机电源请求 smoke：需在管理员 PowerShell 中运行；运行受控 ignored Rust test，并用 `powercfg /requests` 验证 system request 可见且结束后释放；不调用 LLM/IM provider。**单端例外：需求 057 仅要求 Windows 真机，macOS 无对应验证设备。** | （单端例外：仅 Windows） | `.\scripts\power-policy-smoke\run.ps1` |
| `package/` | 唯一完整 Windows 安装包入口。Windows 临时打包及发布检出的清理仅对该次 Git 命令开启长路径支持，不修改持久 Git 配置。冻结 Skill 命令检查失败时附带现有脱敏运行时诊断事实。frozen doctor 也在临时目录执行实际沙箱修复自检，核对可写/只读隔离与执行身份，并验证 Windows 读取 ACL 准备与复用；同时验证定时任务固定会话绑定、公共请求 SQLite 接收记录与重启中断，不访问真实模型。实际构建以及会重算 package input 的 installer smoke / verify 必须传受管 Guide checkout 与精确 origin-visible commit；local-test / installer smoke 临时应用该 baseline 并在成功或失败后恢复进入前 Git 状态，可分发构建只接受已提交 baseline，不匹配时在构建前返回 `baseline-update-required`。`installer-contract` 与非稳定版构建以已刷新、已集成的 `origin/main` 为基线，稳定版固定当次远端提交。按 `impact.packageRequired` 和 `impact.minimumVerificationLevel` 规划最终验收，开发迭代优先源码测试与 dev。一级 `standard` 默认不强制产包；二级 `package-sensitive` 在合入前构建 frozen candidate 并跑 doctor/capability smoke；三级 `full-matrix` 构建隔离 candidate 并跑升级/修复/降级拒绝/目录迁移/进程占用/失败恢复/身份错配完整矩阵。`production-install-plan` 在构建前读取本机真实安装身份，`--for-current-install` 在 production 构建入口重复门禁并提前拒绝降级。用户可用 `--verification-level` 升档，不能降低代码或 release floor；stable `--release` 自动三级。默认 `installer-smoke-build` 只构建一次 candidate 并复用其受校验 fixture，显式 `--smoke-baseline-build-id ID` 时复用历史 baseline。v2 的 `packageInputSha256` 标识构建输入，`verificationProtocolSha256` 标识矩阵程序。仅矩阵程序变化且原候选、构建报告和夹具完整时，用 `installer-smoke --smoke-build-report PATH` 重验，在 `installer-smoke-verify` 指定新报告。直接复用报告须双摘要、Guide、候选身份和必需场景全部匹配。v1 仅用于既有正式制品的历史核验。隔离 profile 不触碰 production。裸 `all` 拒绝执行；稳定正式包用 `--release`，可信内测用 `--trusted-beta`，本机测试用 `--local-test`。可分发构建要求 clean 且不可覆盖；真实 production 覆盖升级仍需单独授权。当前只支持 Windows x64 | `./scripts/package/run.sh version-status\|production-install-plan --local-test [--trusted-beta]\|workspace-status\|workspace-gc [--apply]\|version-set SEMVER\|trusted-beta-configure NEXT_SEMVER\|all --release --release-notes PATH --guide-repo PATH --guide-commit SHA --smoke-report PATH\|all --local-test --guide-repo PATH --guide-commit SHA [--for-current-install] [--verification-level LEVEL]\|installer-contract\|installer-smoke-build --guide-repo PATH --guide-commit SHA [...]\|installer-smoke --guide-repo PATH --guide-commit SHA [...]\|installer-smoke-verify --guide-repo PATH --guide-commit SHA [...]` | `.\scripts\package\run.ps1 version-status\|production-install-plan --local-test [--trusted-beta]\|workspace-status\|workspace-gc [--apply]\|version-set SEMVER\|trusted-beta-configure NEXT_SEMVER\|all --release --release-notes PATH --guide-repo PATH --guide-commit SHA --smoke-report PATH\|all --local-test --guide-repo PATH --guide-commit SHA [--for-current-install] [--verification-level LEVEL]\|installer-contract\|installer-smoke-build --guide-repo PATH --guide-commit SHA [...]\|installer-smoke --guide-repo PATH --guide-commit SHA [...]\|installer-smoke-verify --guide-repo PATH --guide-commit SHA [...]` |
| `package/trusted-beta` | `package/` 的敏感可分发内测渠道：每个开发周期先运行一次 `trusted-beta-configure <next-stable-semver>`，以后 `all --trusted-beta` 自动分配 `<target>-beta.<UTC YYYYMMDD>.<sequence>`，从当前 Windows 用户 keyring 读取完整托管凭据注册表并生成带 `SENSITIVE` 标识的安装包；任一运行必需凭据缺失即失败，可选鉴权字段允许未配置。`--local-test --trusted-beta` 只验证未提交代码或凭据封装，产物同时标记 sensitive 与不可分发，不能发送给测试者。安装后用 `installed-smoke --expect-trusted-credentials` 仅检查运行必需凭据齐全，不调用 provider | `./scripts/package/run.sh trusted-beta-configure NEXT_SEMVER`，之后 `./scripts/package/run.sh all --trusted-beta` | `.\scripts\package\run.ps1 trusted-beta-configure NEXT_SEMVER`，之后 `.\scripts\package\run.ps1 all --trusted-beta` |
| `scheduled-request-desktop/` | 定时请求与插话的真实 Tauri 验收：隔离数据，使用本地模型替身。`model-double.jsonl` 记录每次采样的用户输入列表；最近一条含 `STEERING-STREAM` 时先输出可见片段，含 `QUEUE-HOLD` 时等待最多 45 秒，创建数据目录内 `release-model` 可放行。用 dev stop 清理 | `./scripts/scheduled-request-desktop/run.sh [--data-dir PATH]` | `.\scripts\scheduled-request-desktop\run.ps1 [--data-dir PATH]` |
| `desktop-visual/` | coding-agent 桌面端视觉 / DOM 观察 harness：启动真实 Tauri 桌面、macOS Accessibility + CoreGraphics 窗口枚举、macOS 窗口截图 / 明确标注的全屏 fallback（`--fallback-full-screen`、`--metadata`）、Windows/WebView2 CDP + Playwright DOM dump；Windows-only `pair-capture` 在同一目标时刻抓 WebView2 内部 CDP 画面与全虚拟桌面像素，并写 `capture.json` 时间差/哈希，用于区分 renderer 内容与 Windows 呈现链路；它会捕获完整桌面隐私，不自动加入诊断包。Windows 下 `start` 会沿用 dev 脚本默认 CDP `127.0.0.1:9222` | `./scripts/desktop-visual/run.sh doctor\|start\|list-windows\|screenshot [--fallback-full-screen] [--metadata PATH]\|dom`（`pair-capture` 不适用：macOS 无 WebView2） | `.\scripts\desktop-visual\run.ps1 doctor\|start\|dom\|pair-capture [--url-contains pet.html] [--output-dir DIR]` |
| `dev-push-subscribe/` | 014 起：订阅 bridge `/push/subscribe` SSE，美化打印 envelope（dev / 测试用；默认连本机 `127.0.0.1:18800`，按 `--kinds` 过滤；详见 `docs/requirements/014-engine-main-loop-and-bridge-push/`） | `./scripts/dev-push-subscribe/run.sh [--url URL] [--kinds K] [--verbose]` | `.\scripts\dev-push-subscribe\run.ps1 [...]` |
| `pet-input-evidence-smoke/` | 已运行 Tauri dev 的有界留证验收：`inspect` 只读唯一 loopback:1420 pet WebView 的缩放/几何/有限命中事实；`inspect-animation` 间隔 2 秒只读两次现有 ticker 数值和 canvas SHA-256，不保存图像/正文，不注册 rAF 或调用 ticker/render；私有 React Fiber 读取路径及采样局限随报告说明。`export` 在 chat 工作区真实点击设置→帮助与反馈→生成，拒绝已选会话、说明和手选附件/截图，不新增截图；既有自动事故截图随产品规则纳包并标记。**禁止复用脚本禁用/恢复干预：已观察到其使 rAF 链丢失，撤销 CDP 开关不保证动画恢复；旧 `--disable-pet-scripts` 参数已移除并拒绝。** 不自动 reload/恢复、不改 DPR/ignore。只写新 JSON，不启动/停止运行态或操作安装版；先另核对 dev lease/源码新鲜度。需要 Chromium CDP，macOS WKWebView 无此入口时明确不支持。 | `./scripts/pet-input-evidence-smoke/run.sh inspect\|inspect-animation\|export --output <new.json> [--cdp http://127.0.0.1:9222]` | `.\scripts\pet-input-evidence-smoke\run.ps1 inspect\|inspect-animation\|export --output <new.json> [--cdp http://127.0.0.1:9222]` |
| `dev-fire-source/` | 014 起：立即触发 bridge 上指定 EventSource 的 `fire_now`（如 `cron:bedtime` / `idle_reflection`）。**仅当 bridge 配置 `AGENT_BRIDGE_DEV_MODE=true` 时可用**；生产环境永不开 | `./scripts/dev-fire-source/run.sh <source_name> [bridge_url]` | `.\scripts\dev-fire-source\run.ps1 <source_name> [bridge_url]` |
| `dev-session-mock/` | 046 验收工具：通过仅 dev_mode 挂载的 bridge 端点直接持久化 mock session 消息并触发正式 session_changed 链路；`--offline` 可模拟 bridge 断线期间写入；`streaming on\|off` 可通过真实 WebView CDP 切换 mock streaming；不调用 LLM/provider | `./scripts/dev-session-mock/run.sh "content" [...]` | `.\scripts\dev-session-mock\run.ps1 "content" [...]` |
| `dev-pet-bubble-demo/` | 015 端到端 demo orchestrator：串起 `dev-fire-source` 触发 bedtime + idle_reflection、引导人工核对桌宠气泡 / chat 窗 / 跨 Space 浮动等现象（**需 bridge dev_mode + frontend 已起**；触发真 LLM，参 `.cursor/rules/llm-api-confirm`） | `./scripts/dev-pet-bubble-demo/run.sh [bridge_url]` | `.\scripts\dev-pet-bubble-demo\run.ps1 [bridge_url]` |
| `dev-bubble-spotcheck/` | 016 bubble window dev spot-check：**不依赖 bridge / 真 LLM**，起 `pnpm tauri dev` 后从 webview devtools console 调 `invoke('show_bubble' / 'hide_bubble' / 'set_bubble_size', ...)` 快速调试 bubble 窗 size / 位置 / 翻转；与 015 dev-pet-bubble-demo 互补（端到端真跑用那个） | `./scripts/dev-bubble-spotcheck/run.sh` | `.\scripts\dev-bubble-spotcheck\run.ps1` |
| `im-smoke/` | 默认 022/067 本机 fake e2e，使用临时用户目录、不接真 QQ、不调用 LLM。155 实际平台验收：加 `--live-qq --bind-ref <sha256前12位> --preflight` 只检查绑定；停止已有 QQ owner 后，加 `--allow-send --output <新报告路径>` 接管网关，手机发送 AF155-A/B/C（`--cases B` 可只复验 B）。合成回合覆盖整理提示、旧流封口后的追加、取消；无 LLM 或会话写入，B 会主动封口真实测试流。默认等待 600 秒，完成/退出释放锁，原运行环境需恢复。不入 `./scripts/check` | `./scripts/im-smoke/run.sh` | `.\scripts\im-smoke\run.ps1` |
| `todo-presence-smoke/` | 070 Reminder 路由真机诊断：连接已启动的 Tauri/Bridge，读取脱敏 presence 心跳新鲜度、窗口资格、idle 诊断桶和单目的地预判；idle 不再单独否决桌面资格，不采集输入内容，不调用 LLM/IM provider | `./scripts/todo-presence-smoke/run.sh [--samples N] [--interval S]` | `.\scripts\todo-presence-smoke\run.ps1 [--samples N] [--interval S]` |
| `im-smoke/` QQ 图文投递验收 | `--live-qq-media --preflight` 检查当前唯一 QQ owner 绑定；`--allow-send --output <新报告路径>` 通过真实主动投递服务、IMRuntime 和 QQ HTTP adapter 发一条测试配文与一张合成图片。会话、附件和投递账本隔离，在线状态为测试夹具；不启动网关、桌面或 LLM，不改正式会话。记录两个发送回执和重入不重复发送；客户端显示仍需人工确认。多绑定需 `--bind-ref`。 | `./scripts/im-smoke/run.sh --live-qq-media [...]` | `.\scripts\im-smoke\run.ps1 --live-qq-media [...]` |
| `im-smoke/` QQ 授权验收 | 163：`--live-qq-approvals --preflight` 只列绑定摘要；停止既有 QQ owner 后，使用 `--allow-send --output <新报告路径>` 主动发送隔离授权菜单，接收真实按钮回调。`--case modes`（默认）切入免授权再切回每次授权；`--case files` 通过真实文件工具依次验证允许写入与拒绝零写入，仅操作自动回收的临时目录。`--case commands --codex-executable <command-runtime ensure 返回路径>` 通过真实命令工具验证默认沙箱固定 echo 的允许与拒绝（不修改文件或联网），复用已就绪产品沙箱，禁止探针初始化/修复系统沙箱，并先运行本地 echo 预检。`--case pending` 验证待审批切免授权后的文件续跑、命令自动授权、切回每次授权及旧按钮（也需 codex-executable）；每步等待有界。`--case preview` 仅发送无执行能力的当前显示候选，用于客户端排版核对。真实适配器与授权服务，不启动桌面、不调用 LLM、不改正式会话；30 条消息上限，菜单最长 900 秒、每次文件审批最长 300 秒。退出释放锁，报告不含凭据或按钮 token，仍需用户确认客户端显示。多绑定需 `--bind-ref` | `./scripts/im-smoke/run.sh --live-qq-approvals [...]` | `.\scripts\im-smoke\run.ps1 --live-qq-approvals [...]` |
| `im-add-binding/` | 向运行中的 bridge 安全追加 QQ Bot：扫码结果若与现有绑定冲突，会在凭证落盘和旧 Provider 停止前拒绝；新绑定则立即并行启动，可选 `--session-id` 绑定测试会话 | `./scripts/im-add-binding/run.sh [--url URL] [--session-id ID]` | `.\scripts\im-add-binding\run.ps1 [--url URL] [--session-id ID]` |
| `showcase-snapshot/` | 模块 README 指向仅在完整仓库中提供的架构专题时，快照保留行内链接的文字，不导出架构目录。个人用户名默认从当前 home 目录获取；可通过 `SHOWCASE_PRIVATE_USER` / `SHOWCASE_PRIVATE_DISPLAY_NAME` 指定私有用户名和显示名，源码不保存维护者身份。快照携带根 LICENSE / NOTICE / THIRD_PARTY_NOTICES.md 和 licenses/，并保留第三方许可。生成 sanitized public showcase snapshot：allowlist-first 复制源码 / harness → 规则化替换公开版文档 → secret/privacy scan → 输出 `SHOWCASE-SCAN-REPORT.md`。默认写到仓库旁边 `agent-friend-showcase-snapshot/`；`--sync-checkout PATH` 在构建前和覆盖前拒绝 dirty 目标，扫描 0 error 后镜像到已有 showcase Git 根，保留 `.git` / `.venv` / `node_modules` / `.env` / 本地运行目录。独立入口 `--verify-checkout PATH` 只读扫描当前 tracked 与非 ignored untracked 文件，不生成快照或报告、允许 dirty；入口复用已有 Python，不同步项目依赖或下载解释器，不执行真实 LLM/API | `./scripts/showcase-snapshot/run.sh [--output PATH] [--replace] [--init-git] [--sync-checkout PATH]` 或 `./scripts/showcase-snapshot/run.sh --verify-checkout PATH` | `.\scripts\showcase-snapshot\run.ps1 [--output PATH] [--replace] [--init-git] [--sync-checkout PATH]` 或 `.\scripts\showcase-snapshot\run.ps1 --verify-checkout PATH` |
| `frontend/lint` | 前端 lint（ESLint，含 `forbid-elements` 原生交互件门禁）+ 颜色门禁（`color-guard`：禁硬编码色板类/#hex/rgb()）+ 类型检查（tsc）；已并入 `check/` | `./scripts/frontend/lint.sh` | `.\scripts\frontend\lint.ps1` |
| `frontend/test` | 前端单测（vitest，跑核心逻辑：AG-UI 事件投影 / 历史投影）；已并入 `check/` | `./scripts/frontend/test.sh` | `.\scripts\frontend\test.ps1` |
| `codex-adapters/` | 校验 / 同步项目级 Codex adapter：`.Codex/skills/*` 软链与 `AGENTS.md` rules/skills lookup 表，防止 `.cursor/rules` / `.cursor/skills` 漂移 | `./scripts/codex-adapters/run.sh [doctor\|sync]` | `.\scripts\codex-adapters\run.ps1 [doctor\|sync]` |
| `codex-adapters/` | 从项目 skill 同步安装版 AF 的记忆维护包并校验 manifest 摘要 | `./scripts/codex-adapters/run.sh sync-builtin\|verify-builtin` | `.\scripts\codex-adapters\run.ps1 sync-builtin\|verify-builtin` |

打包沿用 `dev-workflow` 的可信主干基线和源码验证结果，只补新增变化的检查，不因构建安装包重跑三层全量测试。经 diff 确认的既有内置 Skill / Guide 纯内容同步按 `frozen-runtime-packaging` 执行 validator、摘要与来源一致性、catalog / loader / builtin 专项；该专项替代通用后端阶段，不能仅凭 builtin 路径判断。新制品的完整性与冻结启动检查照常执行；完整安装矩阵可复用已由 package 门禁确认匹配的报告，缺少匹配报告时仍须执行。

Windows x64 打包按 [Cua Driver 锁文件](package/vendor/cua_driver.lock.json) 校验官方归档、MIT 许可和第三方声明。仅将固定的驱动主程序、声明和锁文件放入 `runtime/vendor/cua-driver`，不注册系统服务。冻结 doctor 在本地启动该程序，验证 MCP 握手、版本和必需工具清单，不读取用户窗口或发出桌面输入。

验证 Windows 实际投递时，先将 `AGENT_FRIEND_EXECUTION_ENVIRONMENT_ROOT` 指向 `execution-environment` 准备好的根目录。以下开关相互独立，限本次测试进程使用。

- 后台专项设 `AGENT_FRIEND_RUN_COMPUTER_SMOKE=1`，运行 `.\scripts\test\run.ps1 agent/tests/test_computer_windows_smoke.py`。使用非活动私有桌面。
- 前台专项设 `AGENT_FRIEND_RUN_COMPUTER_FOREGROUND_SMOKE=1`，运行 `.\scripts\test\run.ps1 agent/tests/test_computer_foreground_smoke.py`。会移动真实鼠标、发送按键并切换测试窗口。只在获准使用的空闲、已解锁桌面上单独执行。

## ⚠️ Windows PowerShell 第一次运行

`package/` 的 runtime doctor 同时执行离线沙箱恢复故障注入，验证有界续接与未知启动结果不重放；该注入本身不提权、不调用 LLM。

Windows 默认禁止运行未签名的 `.ps1`（execution policy）。第一次跑可能报错：

```
xxx.ps1 cannot be loaded because running scripts is disabled on this system.
```

**解决**（仅当前用户范围、一次性，不影响系统）：在 PowerShell 中跑一次：

```powershell
Set-ExecutionPolicy RemoteSigned -Scope CurrentUser
```

之后所有 `.ps1` 都能正常跑。

## 跨平台约定

Windows 安装包发布前会把桌面 EXE、匹配的 PDB 和 `symbols.json` 保存到 releases 根的私有 `_symbols/windows-x64/<profile>/<build-id>/`。该归档独立于工作区/增量缓存清理，不可覆盖；release manifest 绑定归档 hash。匹配失败或归档失败会拒绝发布。符号不进入安装包和诊断 ZIP；trusted-beta 的归档包含敏感 EXE，同样不得公开。

每个脚本同时提供 `run.sh`（mac/linux）和 `run.ps1`（windows）两个版本，**两端语义一致、输出格式尽量一致**。新增脚本必须遵循同样规范，详见 `.cursor/rules/cross-platform-dev.mdc`。

自定义后台 smoke 使用 100,000 token 夹具窗口，并将触发比例设为 0.03，以少量合成历史触发压缩，同时保留正常摘要输出预算 4,096；这不是满窗口压力测试。未传 `--custom` 时沿用 3,000 窗口、512 摘要预算的内置模型夹具。

本机 CPA 验证：`scripts/model-connections-smoke/run.* cpa --allow-llm --output <new.json>`。只连接 `http://127.0.0.1:8317/v1`，从本机 CPA config.yaml 的 api-keys 安全读取访问密钥，使用精确模型 `gpt-5.6-luna`；先检查模型发现，再复用工具闭环、非流式 JSON、记忆/协调/压缩/通知场景。常规约 9 次生成，网关鉴权/网络失败立即跳过剩余场景，不自动重启 CPA。该命令不做 UI/系统 keyring 保存操作。

运行 `scripts/model-connections-smoke/run.* inspect --allow-llm --target deepseek|kimi|cpa|all --output <new.json>`，通过 owner API 验证保存前的模型发现、生成和工具回传。脚本对 Responses 显式选择“仅 HTTP”，每目标最多 1 次列表 GET 与 3 次生成 POST。使用隔离设置路径，证明草稿不落盘，不操作桌面 UI，不停止 CPA。自动传输与回退的离线验证见 `agent_bridge/tests/test_model_connection_transport.py`。

自定义能力边界验证：`scripts/model-connections-smoke/run.* capabilities --allow-llm --output <new.json>`，CPA/Luna 默认 Responses（可传 `--protocol chat_completions`）最多 2 次生成请求，验证显式 low 与合成图片工具结果；PDF 只做确定性文件引用检查。输出脱敏 wire 元数据，不保存密钥或用户附件。

`capabilities --extended` 最多 3 次生成验证：服务默认不传强度、JPEG/WebP 工具结果；扫描 PDF、TXT 只做确定性文件引用检查；`cpa --effort <value>` 对工具/记忆/压缩/通知矩阵使用显式自定义强度，调用数量仍约 9 次。两端 run 包装透传这些参数。

安装矩阵从 Windows Shell 获取安装默认目录、开始菜单与桌面位置，检查和清理共用同一来源。不要通过覆盖 `APPDATA` / `LOCALAPPDATA` 迁移测试目录。标准 package 入口在构建和安装验证前检测目录重定向；从 Codex 等打包桌面宿主启动时，自动借助同用户、同桌面会话的 Explorer 启动隐藏的普通进程，并回传日志和退出码，不提升权限。新进程重新执行原有目录、Guide、空间、指纹和隔离检查；环境变量不一致不会触发自动重试。日志、启动与完成回执保存在输出的 `host-runs` 目录；调用中断或缺少完成回执时先检查该目录及记录的进程，不得直接重复启动。默认目录安装 case 始终保留，迁移 case 继续显式指定安装目标。

NSIS 模板适配对受控 payload 的规范绝对路径使用 Windows 扩展长度前缀，允许完整 PowerShell 发行包从较深的构建目录读入；已有相对资源路径仍保留普通读取语义。资源目录创建、文件写入和卸载也使用扩展路径，避免深层 DLL 被跳过；安装根、receipt 和注册表仍保存普通路径。矩阵的过长迁移失败夹具使程序根本身超过传统路径限制，不再依赖某个资源偶然跨过限制。


151 附件文件化后，`deepseek-vision-smoke/run.* --allow-llm` 改为三种静态图片的合成工具结果协议验证（最多 3 次生成、无 Files API 上传）；它不验证 Agent 工具选择。`assistant-phase-smoke/run.*` 的 lookup_fixture 返回图像与值，保留两次生成上限，不再上传用户附件。`model-connections-smoke/run.* capabilities` 的图片用工具结果投递，PDF/TXT 仅做确定性文件引用检查，不再验证原生文档输入；普通最多 2 次生成，extended 最多 3 次生成。三者均继续要求单次真实 LLM 授权。

## 构建存储管理

管理命令需要本机已有 Python 3.12，缺少时提示安装，不自动下载解释器或创建 `.venv`。下面以 Windows 为例，macOS/Linux 使用对应 `run.sh`。

### 查看状态与构建计划

```powershell
.\scripts\build-storage\run.ps1 status
.\scripts\build-storage\run.ps1 inventory --root D:\agent-friend-packaging
.\scripts\package\run.ps1 plan --purpose all
```

`status` 和 `inventory` 默认只读，合并已登记目录、首选与备选根、历史已知根（包括 `~/.cache/agent-friend`）。`--root` 可重复传入，只增加发现范围，不授权换盘或接管。查看 `coverage`、`discoveryErrors` 和 `summary.sizeComplete` 区分已覆盖范围和实际测量完整性。快速盘点只枚举有限层级，未知或过期体积不能当作零。`inventory --scan` 递归测量并刷新已登记对象的统计记录。`package workspace-status` 复用统一盘点。

`package run.* plan --purpose runtime-verify|runtime|installer|all|installer-smoke-build` 只预览。`storage.locations` 列出各处的空间需求，`paths.state` 和 `paths.work` 展示本次预览选中的位置。顶层 `allowed` 综合各卷可用量、并发预留和缓存预算，不预支 `storage.candidates` 可能释放的空间。即使预览选中备选盘，实际构建仍会先在首选盘尝试回收并复核。预览不能代替 Guide、冻结及安装验证。

### 本机配置与自动回收

没有配置备选根的机器继续使用原位置。以下命令会立即保存本机配置，按需单独执行。示例保留当前首选根，授权 D 盘的一个仓库外目录承接新构建。

```powershell
.\scripts\build-storage\run.ps1 configure --fallback-root D:\agent-friend-builds
.\scripts\build-storage\run.ps1 configure --budget-gib 80 --low-water-gib 60 --reclaim-target-gib 80
```

`--build-root <PATH>` 设置首选根。一次 `configure` 中可重复传入 `--fallback-root <绝对路径>`，按顺序替换整个备选列表。`configure --clear-fallback-roots` 清空备选列表。设置仅影响后续选址，不搬迁已有目录。标准入口在仓库外按用途、仓库和工作树隔离可再生成的构建目录。为兼容旧工作树，备选根和回收目标单独保存在 `config.json` 同目录的 `placement.json` 中，统一通过 `configure` 管理。

| 约束 | 默认值 | 行为 |
|---|---|---|
| 各盘剩余空间低水位 | 60 GiB | 结合已有预留与本次写入估算剩余量，低于水位时尝试安全回收。 |
| 各盘回收目标 | 80 GiB | 达标后停止额外回收。未达目标但满足实际空间与预算要求时提示压力并继续。 |
| 本仓库受管缓存预算 | 80 GiB | 跨根统计逻辑占用，受保护对象仍计入。切换位置不会重置预算。 |
| 闲置缓存及失败现场 | 7 天、48 小时 | 失败和待续跑工作区默认保护 48 小时。到期不自动解除人工固定。 |

标准入口先在首选位置按需回收，以实测空间复核。仍不足时依次评估授权备选位置，必要时也在备选盘回收。仅当所有允许的安排都不满足空间要求时，才需要用户处理容量问题。按报告核对每个卷的可用量、固定写入、回收结果和缺口，权限、锁或身份冲突单独处理。

任务触发的空间维护无需打开 `--automatic`。`configure --automatic on --category package-cache --category package-build` 额外启用指定类别的建后维护，处理闲置过期等对象。`configure --automatic off` 关闭该项，默认关闭。可选类别还有 `dev`、`rust-check` 和 `runtime-regression`。

### 固定位置与跨盘续跑

- 打包使用 `--state-dir` 或 `AGENT_FRIEND_PACKAGE_STATE_DIR` 时，限定本次构建位置。`--releases-dir` 或 `AGENT_FRIEND_RELEASES_DIR` 指定制品库。临时切换只影响新工作文件，不改写首选配置。制品、符号、临时文件和安装验证仍需满足实际写入卷的空间要求。
- 在 `plan --purpose installer` 中用 `--reuse-build-id <ID>` 指定已保留的 runtime，在 `plan --purpose installer-smoke-build` 中用 `--smoke-baseline-build-id <ID>` 指定历史基线。执行时沿用精确身份，隔离安装验证传入原 `--smoke-build-report`。即使首选盘恢复可用，也不猜测新路径或替换候选。
- Windows 开发准备要检查命令运行时、执行环境等固定目录。启动助手按 `dev` 类别登记，使用独立的 `desktop-launcher` 编译目录，运行期间保留程序及匹配的身份清单。Tauri 开发、Rust 检查与原生专项使用受管 target。`CARGO_TARGET_DIR` 可限定这些 target，Rust 检查两阶段共用该值，不接受单阶段 `--target-dir`。运行时回归的 `unit` 和 `stress` 以显式 `--target-dir` 优先。启动助手不继承该覆盖。

### 历史接管与人工维护

`build-storage run.* gc` 预览回收候选。`package run.* workspace-gc` 限定在打包类别。显式清理需加 `--apply`。仅处理归属明确、已登记且未被活动任务、锁、固定或保留期保护的对象。安装包、manifest、符号、必要证据、共享下载缓存和用户资产不随缓存回收。仓库内旧 target、虚拟环境及全局依赖缓存不自动接管。

`build-storage run.* pin --object-id <ID> --reason <原因>` 固定对象。验收结束后查看 `status` 的 `pinReview`，按对象、原工作树及理由复核。确认依赖已结束且获准解除时才用 `unpin --object-id <ID>`。

旧打包目录先执行 `package run.* workspace-adopt --path <ABSOLUTE_PATH>` 预览，核实目标并获准后加 `--apply`。接管后默认 pin，确认旧构建进程及其后代全部退出再 unpin。未知目录、错误身份、链接或 junction 都拒绝接管删除。

原 workspace receipt 缺失时，纯 `build-cache/cargo-target` 可用 `workspace-adopt --path <PATH> --cargo-evidence` 预览。脚本校验固定目录布局、当前仓库身份、Cargo 标记及有限 `.d` 记录中的唯一源码根，并要求源码路径哈希匹配 worktree ID；有效归属证据先保存到稳定控制目录，再允许显式 `--apply` 登记。该参数不回退损坏的既有 receipt，不表示进程已停止；解除 pin 前仍须确认使用者。build-storage 的 `adopt` 同样支持此参数。

`build-storage run.* gc --only-object-id <ID> [--only-object-id <ID> ...]` 仅预览指定对象中的策略候选。加 `--apply` 后执行标准回收，不能绕过固定、保留期或运行保护。对象未登记时报错，已登记但受保护的对象不会成为候选。

纯冻结验证使用 `package run.* runtime-verify --local-test` 并传既有必需的 Guide/verification 参数；成功后归档报告并回收工作区。`runtime` 保持分步续跑用途，后续仍必须提供精确 `--reuse-build-id`。完整安装包及 symbols 保留在 release 根。

运行中对象按已有体积与所属操作的预留增长量保守估算，每个操作的预留只计一次。无法估算时保留保护并报告。`build-storage run.* benchmark` 仅在隔离夹具中比较快速盘点和递归计数，不扫描或清理真实缓存。

Windows 源码与构建根分属不同卷时，Tauri 封装使用源码卷上的临时 junction 读取资源，实际 payload 仍留在受管构建卷；正常结束只移除已核实的链接，不递归删除其目标。通用接管和缓存删除仍拒绝链接。

异常退出后，运行记录和空间预留可能继续受保护。只有人工确认整个子进程树已停止，才能执行 `build-storage run.* reconcile --operation-id <ID> --confirm-stopped --reason <核实依据> [--outcome stopped|cancelled|failed]`，默认 failed。重复对账不会重新续期。dev 标准入口关联精确 operation，stop 在确认捕获的进程身份退出后自动记录 stopped；不能确认时保留保护。命令不会杀进程，也不会直接删除现场。

### 本地测试安装包保留

`package run.* artifact-status` 查看制品及保护原因。`artifact-configure --automatic on --keep-count 3 --keep-days 14` 默认预览策略影响，加 `--apply` 才保存；自动维护只在成功构建后执行。默认关闭，按 platform/distribution/profile 分组，最近 3 份或 14 天内均保留（数量是保底，不是硬上限）。

历史包通过 `artifact-adopt --path <精确制品目录>` 预览，显式 `--apply` 登记。新生成 local-test 由发布入口登记。未登记、损坏和未知制品不自动删除。`artifact-pin --path <目录> --reason <原因>` 保护人工验收或验证依赖，`artifact-unpin --path <目录>` 解除人工固定。

`installer-smoke` 包默认保持验证保护，矩阵通过后仍可能用于复验、基线或发布。用以下命令预览单个包的收尾条件。

```powershell
.\scripts\package\run.ps1 artifact-close-validation --path <精确制品目录> --smoke-build-report <构建报告> --smoke-report <矩阵报告>
```

仅在验收与复用全部结束、有明确依据并获准收尾时追加 `--reason <依据> --confirm-no-dependencies --apply`。脚本核对登记、固定状态、候选与基线依赖、报告及制品身份。收尾保存验证证据，让该包进入独立数量和期限策略，不直接删除。再次使用时恢复保护。

`artifact-gc` 预览，`artifact-gc --apply` 执行显式清理，无需启用自动策略。执行时复用 release-root 锁并复核最新身份与保留状态。正式包及 `_symbols` 不进入目标。删除日志持久化在稳定控制目录，部分失败用 `artifact-retry --path <精确目录> --apply` 复核后续删，未知新增内容阻止重试。以上命令均支持 `--releases-dir`，不加载构建依赖。Windows 用 `.\scripts\package\run.ps1`，macOS/Linux 用 `./scripts/package/run.sh`。

Windows 安装器的隔离矩阵还会在复制主程序前强制结束一个测试安装进程，再运行同一安装器，检查两次日志独立、阶段起止时间完整。导出诊断压缩包时可在 `install/attempts/index.json` 查看最近五次安装尝试。
