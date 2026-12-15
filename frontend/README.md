# frontend

桌面应用的 React 窗口和 Tauri 原生宿主都在这里。先从[系统全景](../docs/architecture/system-map.md)看进程关系，再按下面的入口定位代码。

## 启动与检查

命令在仓库根目录执行。Node 和 pnpm 的版本要求见 [package.json](package.json)，编译桌面宿主还需要 Rust 工具链。全项目初始化会尝试安装前端依赖，缺少合适的 Node 或 pnpm 时可能跳过这一步。

| 操作 | macOS、Linux | Windows |
| --- | --- | --- |
| 全项目初始化 | `./scripts/setup/run.sh` | `.\scripts\setup\run.ps1` |
| 单独安装前端依赖 | `./scripts/frontend/install.sh` | `.\scripts\frontend\install.ps1` |
| 启动桌面开发环境 | `./scripts/dev/run.sh` | `.\scripts\dev\run.ps1` |
| 核对当前开发实例 | `./scripts/dev/run.sh status` | `.\scripts\dev\run.ps1 status` |
| 浏览器联调 | `./scripts/dev/run.sh --web` | `.\scripts\dev\run.ps1 --web` |
| 前端单测 | `./scripts/frontend/test.sh` | `.\scripts\frontend\test.ps1` |
| 完整前端检查 | `./scripts/check/run.sh --stage frontend` | `.\scripts\check\run.ps1 --stage frontend` |
| 构建前端静态资源 | `./scripts/frontend/build.sh` | `.\scripts\frontend\build.ps1` |

日常开发使用 `scripts/dev`。只启动 Vite 时可用 `./scripts/frontend/web.sh` 或 `.\scripts\frontend\web.ps1`。浏览器与桌面端的服务启动方式和通信路径见[开发运行环境](../docs/architecture/topics/development.md)。完整安装包另走[桌面构建与安装流程](../docs/architecture/topics/packaging.md)。

## 按问题找代码

| 问题 | 实现入口 | 跨模块说明 |
| --- | --- | --- |
| 窗口从哪里打开，谁管理本机服务？ | [Rust 宿主](src-tauri/src/lib.rs)、[窗口配置](src-tauri/tauri.conf.json)、[首次引导窗](src-tauri/src/onboarding/window.rs)、[多页构建](vite.config.ts) | [桌面运行时](../docs/architecture/topics/desktop-runtime.md) |
| 切换会话、设置或其他面板后，哪些状态还在？ | [主窗口](src/pages/chat/App.tsx)、[各页面](src/pages/)、[Zustand 状态](src/stores/) | [前端状态与多窗口](../docs/architecture/topics/frontend-state.md) |
| 发送后如何确认收件和接收进度？ | [普通与指定目标的输入请求](src/services/api/chatInputs.ts)、[回执核对](src/stores/chatInputTransport.ts)、[桌面推送订阅](src-tauri/src/push_subscriber.rs) | [Bridge 协议与推送](../docs/architecture/topics/bridge.md) |
| 为什么某段回复被收起或替换？ | [事件归并](src/stores/conversationReducer.ts)、[阶段判断](src/stores/assistantPhase.ts)、[聊天组件](src/pages/chat/components/) | [助手回复与执行过程](../docs/architecture/topics/reply-display.md) |
| 桌宠、气泡和通话窗口怎样协作？ | [桌宠](src/pages/pet/)、[气泡](src/pages/bubble/)、[通话](src/pages/voice-call/) | [桌宠与气泡](../docs/architecture/topics/pet.md)、[语音输入与通话](../docs/architecture/topics/voice.md) |

通用交互优先查[已有组件](src/components/ui/)，主题变量在 [styles/theme](src/styles/theme/)。对话核心组件、通用控件与样式的选用范围见[前端 UI 规范](../.cursor/rules/frontend-ui-conventions.mdc)。
