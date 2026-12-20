# Windows · Cua Driver 能力探测

**2026-12-19，需求前验证。** 目标是判断现有 AF 能否通过少量工具得到可核对的电脑操作结果。只调用第三方驱动，未改动 AF 代码、注册工具、连接模型或启动 AF。对应[索引](evidence-index.md)与[单窗样本](assets/windows-probe.md)。

## 样本与边界

- Windows x64 10.0.26300.0，Windows PowerShell 5.1、WinForms、Python 3.13.13。AF 工作树基线 `892ea20bb0e7324ac6a384d653ec10ea96ca5f6c`，调研文档在工作区。探测程序与驱动均在临时目录，未安装系统服务。
- [GitHub 预发布 0.77.1](https://github.com/trycua/cua/releases/tag/cua-driver-rs-v0.77.1)，标签指向 `d1e7dc7e4111cf2eaab6a021a9e7ea72574e6558`。使用 `cua-driver-rs-0.77.1-windows-x86_64-binary.zip`，33,863,322 字节，SHA-256 与 GitHub 公布值匹配。主程序、UIA 辅助程序和光标程序的 Authenticode 签名均显示有效，签名者 Cua AI, Inc.。三个程序之外的组件未逐个验签。
- 先前阅读的 0.78.0 标签 `d7c182f4` 有源码，探测时按该标签查询 Release 返回 404。实测未使用该版本。HCU v1.0.0 只读源码、契约和论文，未执行二进制。
- 各次新建随机命名的 Win32 桌面，用 [STARTUPINFO.lpDesktop](https://learn.microsoft.com/en-us/windows/win32/winstation/thread-connection-to-a-desktop) 指定测试应用和驱动的桌面，未切换用户的活动桌面。枚举自建桌面确认目标 HWND 与进程归属。仅对自建应用发工具请求，禁用前台输入、截图、浮动光标，`DO_NOT_TRACK=1`。驱动配置和临时目录按样本隔离。桌面隔离不等于操作系统沙箱，驱动内部仍可能[枚举进程以校验身份](https://github.com/trycua/cua/blob/d1e7dc7e4111cf2eaab6a021a9e7ea72574e6558/libs/cua-driver/rust/crates/cua-driver-core/src/tool.rs#L1700-L1767)。
- 操作样本都使用 `mcp --no-overlay --text-only`，`bounded` 模式，v3 清单，10 分钟有效、5 分钟空闲，禁止 display。普通组声明测试 PID、PID 与 HWND 组合以及 `list_windows`、`get_window_state`、`type_text`、`click`。只读组删除后两项。驱动使用 stdio，每个测试退出时关 stdin，夹具另有 65 秒自退。未加载用户的浏览器、账户或文档。

## 工具清单和实际权限

每个入口独立启动两次，分别采用标准配置与限为两个读工具的清单。只执行 MCP 握手、初始化通知和工具发现，未发操作。请求 2025-11-25，服务端返回 2025-06-18。两种权限下对应入口的工具清单字节摘要一致。

| 入口 | 工具数 | 函数定义字节 | 另附说明字节 | 观察 |
|---|---:|---:|---:|---|
| 默认，关闭浮动光标 | 4 | 7,515 | 159 | apps、computer、browser、recording |
| 绑定探测进程 PID | 1 | 5,020 | 108 | 只列 computer，要求图像 |
| 关闭浮动光标，text-only | 63 | 159,499 | 1,534 | 返回传统工具列表 |
| 关闭浮动光标，legacy-mcp | 63 | 159,499 | 1,534 | 与 text-only 的函数定义相同 |
| HCU v1.0.0，[静态夹具](https://github.com/microsoft/Hybrid-Computer-Use/blob/v1.0.0/computer-use/testdata/contract/public_contract.json#L39-L686) | 2 | 11,128 | 未计入 | AX、GUI，仅作形状参照 |

计量方法是按返回顺序保留 name、description、parameters（来自 inputSchema），包装为 type=function、function=上述对象的数组，紧凑 UTF-8 JSON，不转义非 ASCII。未计其他协议字段、模型模板或缓存，不能换算为实付 Token。PID 入口最初与 `--no-overlay` 组合退出 64，去掉该选项后握手成功，再加 `--text-only` 仍退出 64。[启动参数限制](https://github.com/trycua/cua/blob/d1e7dc7e4111cf2eaab6a021a9e7ea72574e6558/libs/cua-driver/rust/crates/cua-driver/src/cli.rs#L607-L661)与结果一致。

**直接影响。** 不宜将 tools/list 原样附到每轮 AF 模型请求，也不能通过工具是否列出来判断获准能力。[默认聚合入口仍接受未列出的旧工具名](https://github.com/trycua/cua/blob/d1e7dc7e4111cf2eaab6a021a9e7ea72574e6558/libs/cua-driver/rust/crates/cua-driver/src/live/transport.rs#L4-L15)。按进程绑定的 live 会话与本文实际发动作的传统入口有不同的观察、取消和复用规则。

## 用测试窗口独立核对结果

窗体包含初值为 `initial` 的普通文本框和 `Count` 按钮。点击事件将计数加一并更新按钮标题。窗体每 150 ms 自行把计数和文本写入独立记录。驱动返回的控件树和窗口自报状态分别核对。

1. 按 PID、HWND 调用 `get_window_state`，指定 `tree_format=elements`、`include_screenshot=false`。定位名为 Note 的文本框及 Count 按钮，检查窗口归属。
2. 以这次返回的 `element_token` 和 `ui_tree_revision` 用后台 `type_text` 输入“春天 AF 206”。等 420 ms 后重读，取新的按钮引用，执行一次后台点击。等待后读取按钮标题和独立记录。
3. 主样本 `repeat1–3` 全部得到 `initial春天 AF 206`、`Count 1`，窗体自报计数为 1。这里发生了**追加**，并没有替换原文本。三轮六个动作均返回 `unverifiable`，每次读到的控件树均为 7 行。没有返回图像。
4. 只读样本 `deny` 的列表仍有 63 个工具。读取正常，输入和点击各一次均返回 `permission_denied`，独立记录为计数 0、原文本不变。

### 旧引用能否防止重复点击

假设第一次点击后回执不明确，故意使用第一次点击时的旧控件引用再点同一个**无外部副作用**的计数器，检查驱动是否自然阻止重复执行。主比较在同一版 trial5 中交错运行，四个条件各 3 次，每次重新创建桌面、驱动和窗体。第一次点击后 550 ms 读取窗体自报，全部已变成 1。第二次调用前的间隔从首个点击回执起测为 1,500–1,501 ms。中间读树时仍故意提交旧引用。

| 两次点击之间驱动重读控件树 | 重放时附原树版本 | 样本 | 第二次结果 | 最终计数 |
|---|---|---:|---|---:|
| 是 | 是 | 3 | 均拒绝，stale_revision | 1 |
| 是 | 否 | 3 | 均拒绝，stale_element_token | 1 |
| 否 | 是 | 3 | 均返回 unverifiable，实际再次生效 | 2 |
| 否 | 否 | 3 | 均返回 unverifiable，实际再次生效 | 2 |

**结论限于这个入口、版本和窗体。** 版本参数不能单独防止重放。可靠的做法是动作一经派发，AF 就消耗本次观察；无法确定结果时先读目标状态，已达成则停止，无法核实则如实报告。重新观察也不能保证业务幂等，比如页面仍然允许再次下单。此次未测 live 的单次 view、外部应用、网络、输入法候选、拖拽、显示缩放、实际账号或真实模型。

### 失败与历史样本

- 初次跨进程调用 GetThreadDesktop 返回访问拒绝，未进入操作。后续直接在自建桌面枚举窗口核对进程归属。只读试探和一次输入试跑不计入主结果。
- [记录](assets/windows-probe.md)共 29 行。trial2 含 3 个正常、1 个只读和 1 个早期旧引用试探。该试探只抽取了顶层错误，故保留为 error。trial3 与 trial4 各 6 个旧引用试验，分批执行且等待条件不同，只用来发现现象。trial5 的 12 行是上表唯一分母。Check 表示附原版本，Control 表示不附，NoRead 表示中间没有读树。
- 每行保留原始脱敏记录的 SHA-256、观察结果和时间，不保留进程号、窗口句柄、原始返回或二进制。时间为采集记录的 UTC 修改时间。临时测量脚本只有内容哈希和上述操作口径，不能据此逐字恢复脚本。

## 同进程双窗与后台焦点

[双窗样本](assets/windows-two-windows.md)另计 12 次。每次创建与上面相同的目标窗，再在相同位置打开同进程的第二个等大窗体，激活第二窗并把焦点放入它的文本框。两个窗口都属于合成夹具。目标窗记录监测期间的激活次数。使用与单窗组相同的传统、纯文本、后台入口。先对目标窗输入与点击，最后专门尝试读取第二窗的控件树。

| 批次 | 资源清单 | 次数 | 目标窗计数及中文 | 第二窗可读取 |
|---|---|---:|---|---|
| oneX | 仅目标 PID 与 HWND 的配对 | 3 | 3/3 正确 | 0/3 |
| plusX | 另列 application PID | 3 | 3/3 正确 | 0/3 |
| plusY | 与 plusX 相同，补记拒绝原因 | 3 | 3/3 正确 | 0/3，均明确超出清单 |
| twoY | 在 plusY 上再添加第二窗的精确配对 | 3 | 3/3 正确 | 3/3 |

每一批内部交错运行两个条件。X 组只记录工具报错，未在预期字段提取到错误码。Y 组额外检查拒绝文本和返回的窗口标题，只有 Y 组用于归因。针对该方法，列出 PID 没有隐式开放另一个窗口。[资源匹配实现](https://github.com/trycua/cua/blob/d1e7dc7e4111cf2eaab6a021a9e7ea72574e6558/libs/cua-driver/rust/crates/cua-driver-core/src/tool.rs#L3092-L3184)可用于解释。应用级许可可以由上层决定如何转成窗口范围，不能从此结果推断所有入口都按窗口限制。

12 次的 36 个采样点（开始、写后、点击后）均为 `True|unchanged|0`，代表第二窗含焦点、第二窗文本不变、目标窗累计激活次数为零。目标窗独立记录均为计数 1 和预期追加文本，两个动作回执仍均为 unverifiable。未验证真实前台用户打字、跨进程抢焦点、最小化、画面遮挡隐私或其他应用框架。未截图，窗口位置来自夹具设置。

早期双窗试跑未计入上表。曾有一次读取定时写入中的空文件，在动作前因初始焦点断言失败退出。后续仅在记录不存在、暂时不可读或内容为空时等待重读，最多 15 次、间隔 20 ms。有效记录不重读，操作也不重放。
