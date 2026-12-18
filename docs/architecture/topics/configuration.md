# 首次设置、配置来源与生效时机

## 改了设置，为什么当前窗口、另一窗口和下一次请求看起来不同？

[桌面设置][settings]由 Rust 持有当前快照并写入 `settings.json`。窗口缓存、磁盘上的值和运行中的服务各有读取时机。核对某次请求时，先查使用该设置的消费者，再看它上一次成功读取的内容。

| 观察到的现象 | 核对入口与生效边界 |
| --- | --- |
| 点击后控件立即改变 | [前端设置接口][client]把待保存的值叠加在本窗已确认快照上。授权等判断使用已确认值。仅当前写入可撤销自己的预览。请求失败时通过 `get_setting` 核对，保留其他窗口的更新，明确的拒绝仍返回调用方。 |
| 设置已保存，但另一个窗口尚未同步 | 普通 `set_setting` 先校验并保存整份设置，再更新 Rust 快照、广播 `settings://changed` 并处理相应的本机操作。保存回执包含快照、广播结果及本机应用失败标记。广播失败不撤销保存，也不跳过电源策略刷新等步骤。 |
| 重载或重新显示窗口后短暂出现旧值 | 初始化脚本注入首帧设置。[窗口监听][listener]先订阅再读，聚焦或重新可见时补读。同一壳内按 `settingsRevision` 接受新快照，忽略迟到的旧版本。兼容无修订号的旧事件时，读取期间收到变更才重读，最多尝试三次。读失败保留已知值。 |
| 新建对话用新模型，原草稿仍用旧模型 | [新草稿][draft]创建时取 `chatModel`。模型设置页[先校验再保存][selection]，不重启 Bridge。已打开的草稿与既有会话各有自己的选择。省略模型直接请求 Bridge 时另用服务默认值。详见[模型切换与执行快照][providers]。 |
| 同一会话的通知或记忆用了另一模型 | [生成通知文案][py:NotificationGenerator.generate]时从磁盘读取 `chatModel`，兼容旧选择。记忆模型由[运行配置工厂][py:resolve_bridge_runtime_config]解析，下一次[抽取][py:Extractor.extract]绑定执行时重读 `memoryModel` 和推理档位，已绑定的抽取继续使用原模型。 |

[Python 桌面设置读取器][py:DesktopSettingsReader.read]兼容顶层对象和 `settings` 包装。有效空对象允许走默认值，文件缺失、普通读盘错误、JSON 解析失败或对象结构不符返回 `None`。遇到读取失败，[提醒模式][py:DesktopReminderNotificationModeProvider.__call__]沿用最近有效值，初值为智能模式。通知文案生成会报错。[自定义连接目录][py:ConnectionRuntime.directory]允许新安装还没有设置文件，已有文件无法读取时拒绝把连接目录当空处理。

## 第一次连接模型，两个默认值从哪里来？

[桌面启动][desktop]时，只有 Bridge 启动成功、此次未接收设置助手命令且首次默认值检查成功，才判断是否自动打开助手。[后台重试][defaults]只修复默认值，不再次弹窗。[开窗判断][offer]还会排除本次已展示、此前已完成或主动关闭的情况。读取目录期间若配置改变，以新操作为准。目录或凭据读取失败时不据此弹出缺配置提示。

- [可用模型][setup]从 Bridge 目录中选取符合引导条件的内置模型和自定义模型。内置组要看配置完整性、校验结论和当前操作进度。具备凭据校验能力也不保证能出现在助手中，例如引导流程会跳过 OpenRouter。自定义连接要看对应版本的系统凭据及是否有待应用操作。助手的可选状态不能证明一次远端生成必然成功。
- [首次默认值检查][defaults]先记录变更前是否已有可用连接和模型，已完成引导或已有配置时保留选择。空安装等到首批模型可用，优先匹配原对话默认值，否则取可用列表首项，一次补齐对话和记忆两项。匹配同一模型的已有推理档位保留。落盘前复核原阶段、连接目录和两项选择，避免迟到的检查覆盖手工修改。
- [引导页][wizard]分别保存对话和记忆选择，记忆步骤重新确认两者可用后写入 `onboardingCompleted`。主动关闭提示保存 `onboardingDismissed`。开始聊天时 Rust 再检查两项，带着选定模型打开新对话。桌面 `--af-setup` 的查询、打开助手和选模共用这些入口，密钥由用户在应用内填写。

## 同一台电脑上，服务实际读哪份配置？

| 归属 | 位置和来源 |
| --- | --- |
| 会话、记忆、人格、附件等用户数据 | [Python 路径入口][py:user_data_dir]按平台解析，桌面通过 [Rust 路径入口][paths]找到同一数据根。生产命名空间为 `agent-friend`。Windows 使用 Roaming，macOS 使用 Application Support，Linux 使用 XDG 数据目录。 |
| 窗口设置和界面状态 | 系统配置目录下，生产命名空间为 `com.agentfriend.desktop`。Windows 的正式设置在 Roaming，只有文件缺失才查旧 Local 位置。启动先只读预览，读错可用默认值显示首帧。[迁移核对][migration]后重读，确认有效再做兼容写回。仍无法读取或写回时阻止普通启动，保留原文件。最近会话等界面状态由 [UI 状态存储][ui]另存。 |
| 日志和隔离 | [日志根][py:log_dir]独立于用户数据。Windows 使用 Local 下的日志目录。测试或回放可分别覆盖 `AGENT_FRIEND_DATA_DIR` 和 `AGENT_FRIEND_LOG_DIR`。更换数据根并不会同步切换设置命名空间、系统凭据服务或桌面实例域。 |
| 服务进程参数 | [BridgeSettings][py:BridgeSettings] 与 [VoiceBridgeSettings][py:VoiceBridgeSettings]在启动时分别读取 `AGENT_BRIDGE_`、`VOICE_BRIDGE_` 前缀的设置。Bridge 某些存储路径可被单项覆盖，排查时还要核对实际注入的路径。 |

[源码启动][source]从工作树根运行 Python 服务，开发脚本默认使用 `desktop`。不同工作树默认可以指向同一用户数据。[安装版服务启动][supervisor]显式传入 `desktop`，按[安装配置][profile]指定端口、数据根、日志根、设置命名空间与 keyring 服务名。区分两种运行态时还要核对[实例与服务身份][desktop]。

[Python 凭据来源策略][py:credential_source_for_mode]按名称依次查找首个有效值。默认 `desktop` 先查进程环境，再查[桌面非密钥字段][py:SettingsFileSource.get]，最后查系统凭据库。桌面字段只投影记忆选择、推理档位及旧模型字段，`chatModel` 不会改写 Bridge 的缺省对话模型。`legacy-dotenv` 额外把旧 `.env` 作为末级来源，`env-only` 的凭据链仅查进程环境。直接读取桌面文件的消费者仍可读设置。

排查 `.env` 时要区分三处读取。[Rust 凭据状态][secrets]可显示检测到的旧文件，启动迁移也会查找旧记忆模型值。Python 的显式来源链由上述模式决定。另有 [LiteLLM 开发模式的导入路径][py:_needs_eager_client]，可在读取服务参数之前把文件中的值带入进程环境，见[离线启动回归][py:test_dev_dotenv_is_loaded_before_bridge_settings]。

## 密钥已保存，为什么还提示等待应用？

**内置服务及工具凭据**由 [Rust 按组处理][groups]。候选值暂存到系统凭据库，按操作 ID 关联。[Bridge 校验入口][py:register_runtime_credential_routes]核对调用方和暂存操作。[支持在线校验的组][groups]在明确无效时保留原值，校验无法完成时等待用户确认。其他组检查所需字段。校验状态文件记录版本、结论、检查时间与状态码，不保存密钥。各组可并行校验，写共享文件时串行读改和替换。只有文件缺失可按空处理，读取失败、格式损坏或版本不支持时保留原文件。

正式保存后，`persisted` 表示已写入，`applied` 表示服务应用步骤成功。环境变量覆盖可阻止新值生效。模型及工具组请求重启 Bridge，火山语音组请求重启 Voice。服务有活动任务或重启失败时，已保存的值仍在，解除阻塞后可重试应用。核对服务实际使用的值时仍须看来源优先级。

**自定义连接**由[连接保存命令][connections]核对目录版本，再向 [Bridge 申请变更][py:register_routes]。新密钥按连接 ID 和凭据版本单独写入 keyring，设置内保存目录、版本和两项默认选择。待清理清单记录凭据名称，清理时保留现有目录仍引用的项。Bridge 重新读取提交后的目录，成功后才放开新绑定。应用响应丢失可沿原操作重试完成，清理结果另看 `cleanupComplete`。执行中的连接保护见[模型专题][providers]，换机时的凭据范围见[数据迁移][migration]。

## 从哪里验证这些分界？

- 窗口侧核对[订阅与快照竞态][listener-test]、[漏收广播与待保存值][setting-test]、[引导完成和关闭][wizard-test]及[更改模型默认值的作用域][selection-test]。原生侧对照[设置读取与保存后广播失败][settings]和[校验状态文件保护][groups]。
- 服务侧对照[来源优先级与旧凭据][sources-test]、[桌面默认值和 Bridge 缺省值][py:test_desktop_chat_model_setting_does_not_change_bridge_fallback]及[提醒设置读取失败][py:test_reminder_notification_mode_reads_all_and_keeps_last_valid]。
- 凭据更新覆盖[过期操作与缺字段][py:test_missing_required_field_and_stale_operation_are_rejected_safely]、[提交后目录无效时的阻塞][py:test_invalid_committed_configuration_keeps_admission_blocked]和[更换地址前后的执行][py:test_execution_keeps_old_endpoint_while_next_execution_reads_edit]。

[desktop]: desktop-runtime.md
[providers]: providers.md
[migration]: migration.md
[settings]: ../../../frontend/src-tauri/src/settings.rs
[client]: ../../../frontend/src/lib/settings/index.ts
[listener]: ../../../frontend/src/lib/settings/listen.ts
[draft]: ../../../frontend/src/stores/conversation.ts
[selection]: ../../../frontend/src/pages/settings/components/modelSettingPersistence.ts
[py:NotificationGenerator.generate]: ../../../agent_bridge/src/agent_bridge/notifications/generation.py
[py:resolve_bridge_runtime_config]: ../../../agent_bridge/src/agent_bridge/runtime_config.py
[py:Extractor.extract]: ../../../memory/src/memory/extraction/extractor.py
[py:DesktopSettingsReader.read]: ../../../runtime_config/src/runtime_config/sources.py
[py:DesktopReminderNotificationModeProvider.__call__]: ../../../agent_bridge/src/agent_bridge/reminder_settings.py
[py:ConnectionRuntime.directory]: ../../../agent_bridge/src/agent_bridge/model_connections/runtime.py
[offer]: ../../../frontend/src-tauri/src/onboarding/window.rs
[setup]: ../../../frontend/src-tauri/src/onboarding.rs
[defaults]: ../../../frontend/src-tauri/src/onboarding/defaults.rs
[wizard]: ../../../frontend/src/pages/onboarding/Onboarding.tsx
[py:user_data_dir]: ../../../agent/src/agent/paths.py
[paths]: ../../../frontend/src-tauri/src/paths.rs
[ui]: ../../../frontend/src-tauri/src/ui_state.rs
[py:log_dir]: ../../../agent/src/agent/paths.py
[py:BridgeSettings]: ../../../agent_bridge/src/agent_bridge/settings.py
[py:VoiceBridgeSettings]: ../../../voice_bridge/src/voice_bridge/settings.py
[source]: ../../../frontend/src-tauri/src/runtime_services/source.rs
[supervisor]: ../../../frontend/src-tauri/src/runtime_services/supervisor.rs
[profile]: ../../../frontend/src-tauri/src/install_contract.rs
[py:credential_source_for_mode]: ../../../runtime_config/src/runtime_config/policy.py
[py:SettingsFileSource.get]: ../../../runtime_config/src/runtime_config/sources.py
[secrets]: ../../../frontend/src-tauri/src/runtime_config.rs
[py:_needs_eager_client]: ../../../llm_providers/src/llm_providers/__init__.py
[py:test_dev_dotenv_is_loaded_before_bridge_settings]: ../../../agent_bridge/tests/test_startup_imports.py
[groups]: ../../../frontend/src-tauri/src/runtime_credentials/mod.rs
[py:register_runtime_credential_routes]: ../../../agent_bridge/src/agent_bridge/runtime_credentials.py
[connections]: ../../../frontend/src-tauri/src/model_connections.rs
[py:register_routes]: ../../../agent_bridge/src/agent_bridge/model_connections/routes.py
[listener-test]: ../../../frontend/src/lib/settings/listen.test.ts
[setting-test]: ../../../frontend/src/lib/settings/useSetting.test.ts
[wizard-test]: ../../../frontend/src/pages/onboarding/Onboarding.test.ts
[selection-test]: ../../../frontend/src/pages/settings/components/modelSettingPersistence.test.ts
[sources-test]: ../../../runtime_config/tests/test_sources.py
[py:test_desktop_chat_model_setting_does_not_change_bridge_fallback]: ../../../agent_bridge/tests/test_assembly.py
[py:test_reminder_notification_mode_reads_all_and_keeps_last_valid]: ../../../agent_bridge/tests/test_reminder_settings.py
[py:test_missing_required_field_and_stale_operation_are_rejected_safely]: ../../../agent_bridge/tests/test_runtime_credentials.py
[py:test_invalid_committed_configuration_keeps_admission_blocked]: ../../../agent_bridge/tests/test_model_connections.py
[py:test_execution_keeps_old_endpoint_while_next_execution_reads_edit]: ../../../agent_bridge/tests/test_model_connections.py
