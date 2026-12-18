# 语音输入与通话

| 用户操作 | 谁持有进行中的状态 | 什么进入会话历史 |
| --- | --- | --- |
| 点[聊天输入框][composer]的麦克风 | 聊天窗口持有录音和当前草稿，Voice Bridge 负责语音识别（ASR） | 识别结果先留在草稿，用户提交后按[普通发送或编辑重发][persistence]处理 |
| 从[桌宠工具栏][actions]拨号 | 独立通话窗口持有实时音视频（RTC）客户端，Voice Bridge 维护通话与会话的绑定 | Agent Bridge 管理会话通道，接收云端转来的对话请求。会话保存输入和回复事件 |

桌宠入口标有“功能已陈旧”。通话所需的公网回调、RTC 与模型服务都独立于输入框转写。[QQ 私聊语音][py:QQVoiceMessageResolver.resolve]优先使用平台提供的转写文本 `asr_refer_text`。该字段缺失或为空时，Agent Bridge 才尝试下载音频并请求 Voice Bridge [单次转写][py:VoiceBridgeTranscriptionClient.transcribe_wav]。这两条路径都不使用桌面麦克风。识别失败时能否继续收件取决于[原消息有无随附文字][im]。

## 哪些条件满足后才能开始

[桌面外壳][shell]在启动 Agent Bridge 后默认也尝试启动本地 Voice Bridge，`AGENT_FRIEND_DEV_VOICE_MODE=off` 时跳过这次启动。[语音进程][py:create_app]装配[服务客户端和进程内通话表][py:build_runtime]。本地服务就绪后，仍要分别确认录音权限、外部服务可用性与通话状态。

- **麦克风。** 两个入口都通过[权限快照][permissions]检查 `granted`。缺少授权时保留本次操作，等待[统一权限流程][guard]完成并复核。用户取消后，迟到的授权结果不会重新启动该请求。录音连接中或录音中检测到权限撤销会取消录音，正在进行的通话会触发挂断。
- **平台。** [Windows 适配器][windows]综合系统访问状态与当前来源的 WebView 麦克风授权。其他平台的[原生适配器][platform]返回 `unsupported`，无法通过上述授权检查。即使已授权，录音仍依赖 WebView 的媒体采集与音频处理能力，拨号还要通过 [RTC 设备预检][rtc]。
- **服务配置。** 普通转写的[外部连接][py:build_volc_headers]可使用语音 API Key，或语音应用 ID 和访问令牌。拨号前还会检查[火山云、RTC 和语音应用的凭据组合][py:VoiceCredentialConfig.missing_names]与[对话模型所需的配置][py:missing_chat_credential_names]。仅有转写用的 API Key 无法满足通话检查。

## 识别出来的字什么时候会发送

1. **预热。** [输入框][composer]在聊天服务在线、窗口可见、输入框可用且未录音时可提前预热，聚焦或指针移入也可续期。[预热][py:VolcAsrProvider.prewarm]可能在麦克风授权前就连接外部 ASR 服务，此时不采集或发送音频。连接有时限，正式识别时由[识别服务][py:VolcAsrProvider.start]取用。用户主动点麦克风时，[录音状态管理][input]在授权后另查一次可用性，预热接口报告禁用、不可用或错误时不会开始录音。
2. **采集与转写。** [录音器][recorder]生成 16 kHz 单声道 PCM16。连接[本地 WebSocket][input-api] `/voice/transcriptions/stream` 期间前端先暂存音频，连上后发送 `start` 和音频块。[转写路由][py:register_transcription_routes]等待 ASR 就绪时也能接收音频，缓存满时会丢弃最早的块。看到音量变化只说明本地有采集。识别服务返回的 `partial` 和 `final` 才能更新文字。
3. **编辑。** [一次录音的草稿][draft]按工作区、识别请求和事件序号筛掉迟到或重复的结果。用户手改或移动光标后，只续写能可靠分开的新内容。输入法组字期间暂缓更新。无法对齐时，[草稿绑定][draft-hook]保留手改内容并停止识别。切到其他工作区会关闭原录音的写入入口。
4. **停止与提交。** 手动停止时，已连接的录音会请求结束识别，仍可接收末尾结果。未收到结束确认时，由[录音状态管理][input]在等待超时后释放资源并回到空闲。录音中直接发送时，输入框先取当前可见文字并关闭该草稿的语音写入，再请求停止并提交，迟到的终稿不会补发。录音进行中不能走启动期的纯文字排队路径。

## 拨号后谁负责连接与会话

[桌宠][pet]拨号前向聊天窗口查询[当前选择][active-session]，只接受本次请求的答复。已有会话须有 ID 和创建时间，只有明确选择新建才创建会话。超时、缺少身份或等待期间切换会话均不能改投其他目标。外壳暂存本次请求并打开[通话窗口][window]，由该窗口取走请求并负责拨号、静音和挂断。已有通话时再次点击桌宠入口会聚焦原窗口。

[跨窗状态][voice-sync]先订阅再请求快照，聚焦时重新核对。通话窗口重载后，其他窗口用本次查询的答复确认新发布者，再按修订号接收变化。跨窗控制核对原拨号跟踪 ID 与通话 ID。[聊天窗口][chat]按[通话阶段与会话身份][phases]限制文字输入。同名会话的创建时间已确认不同时不互相阻挡，缺少创建时间时仍防冲突。关闭[受管理窗口][placement]只会隐藏它，挂断要走通话控制。

1. **准备公网回调。** 通过麦克风检查后，通话窗口读取已确认的设置 `voiceTunnelConsentAccepted`，未确认时在[确认框][consent]等待用户选择。确认后 [Rust 进程管理器][supervisor]通过 `prepare_voice_runtime` 复核原服务并为本次拨号准备[隧道][tunnel]。首次建立时先停本地语音服务，启动 `cloudflared` 转发至语音服务端口，再把公网地址传给重启的 Voice Bridge。源码模式从启动环境定位程序，Windows 安装版使用随包程序。隧道启动失败时尝试恢复本地模式。
2. **绑定会话。** 桌面通过[通话接口][call-api]请求 `POST /voice/calls/targeted`，传入语音实例身份和 `defer_start=true`。[控制路由][py:register_control_routes]先向[通话表][py:CallRegistry]预留拨号，再交给 [Agent Bridge][py:register_voice_session_routes] 新建语音会话或按原创建时间[切到语音通道][py:Conversation.switch_channel]。Bridge 仅在本实例内记录[当前通话归属][py:VoiceCallOwners]，重启后不能从历史通道推定原通话继续有效。Voice Bridge 保存通话、会话创建时间和房间等信息，返回入房凭据，此时通话仍为 `pending`。旧入口 `/voice/calls` 保留兼容，桌面不会在新路由不可用时退回旧入口。
3. **接通。** 桌面入房后并行发起 `start-agent` 和麦克风采集、发布。Voice Bridge 按[云端通话配置][py:build_scenes]以 `call_id` 作为任务 ID 启动云端识别、合成及对话回调。云端启动成功后服务端记为 `active`。桌面还要等音频发布成功才开始计时。静音停止本地采集，保留通话。

### 有字幕、听到回复和写入历史分别能证明什么

| 链路 | 能核对的事实 |
| --- | --- |
| 媒体和状态 | 音频由 RTC 客户端与云端传输。Voice Bridge 在日志中记录状态和字幕回调的原始载荷，经[内存事件队列][py:VoiceCallEventHub.publish]向窗口发送阶段、说话者、文字长度等信息。队列满会丢事件。播放提示由字幕等信号推断，确认客户端收到对方音频还要看 RTC 远端音频帧与音量 |
| 对话请求 | [语音代理][py:register_llm_proxy_routes]按 `call_id` 查原绑定。新通话携带保存的会话创建时间，经 `/v1/voice/chat/completions` 复核通话归属。旧绑定仍走 `/v1/chat/completions`。[回环 HTTP 请求][py:create_http_client]不继承环境代理。跟踪 ID 和递增序号用于追踪，不能用作输入去重凭据 |
| 持久化 | [Agent Bridge][py:register_routes]检查指定会话是否存在，取本次用户输入，经[持久会话绑定][py:SessionBridge.bind_persistent]复用本地历史。完整的语音跟踪头决定本次请求使用 `voice` 与 `voice_call`。由[运行时][py:AgentRuntime.submit]调度后，[会话流][py:Conversation.stream]写入 `user_message`，有回复时记录 `assistant_message`。字幕回调本身不写入会话 |
| 返回与失败 | [流式编码][py:encode_streaming]将回复文字传回云端，流中出错时可发送可朗读的错误提示。听到提示仍需核对对应执行的终态和已保存事件。代理遇到上游 HTTP 错误时会把错误正文写入返回流，外层 HTTP 成功也不足以确认本轮完成 |

## 挂断以后还能重试什么

**桌面先结束显示。** [通话状态管理][call]先分离[本次拨号的资源][resources]并广播 `ended`，再释放其计时器、订阅和原 RTC 客户端。若挂断时创建请求仍在途，返回的原通话 ID 仍需停止。主管只允许原请求清理其持有的隧道。后继已接手时，旧回调不得关闭后继资源。语音进程的[正常停机检查][py:VoiceLifecycleController.quiesce]会被预留的拨号、`pending` 或 `active` 通话阻止，普通转写流不在这个清单内。重启语音服务可能打断转写，进程内的通话绑定也会丢失。[服务恢复][desktop]不会重新拨号。

**服务端按通话 ID 收尾。** 仅对活动通话请求云端停止。持有创建时间的绑定先尝试有条件地清理空会话。原会话仍需保留时，请求 Bridge 核实当前通话与创建时间后切回 `text`。云端停止、切换通道或清理失败可能只留下日志。未知或已停止的 ID 再次挂断直接返回 `stopped`，不会重新执行清理。重新拨号会产生新的通话 ID。

### 哪些空会话可以删除

1. 只有本次通话新建且拿到原创建身份的会话才进入[判空查询][py:AgentBridgeClient.has_dialog]。[原始历史][py:SessionRead.has_dialog_history]中出现过 `user_input_received`、`user_message` 或 `assistant_message` 就保留，包含失活事件。旧版 Bridge 未返回创建身份或判空失败时跳过清理。
2. 初查为空后，[清理请求][py:AgentBridgeClient.cleanup_empty_voice]携带原创建身份和以 `call_id` 为值的操作 ID。[删除路由][py:register_delete_routes]预留会话且不取消排队任务。新入口还核对原创建时间和通话归属，旧条件清理不能接管仍被通话持有的会话。[删除执行器][py:SessionDeletions.run]在写入保护内复核原目标和历史。初查后新增收件、同名重建或解析出错都会阻止误删。旧语音客户端若直接调用普通删除，服务端无法区分它和手动删除，桌面主管因此要求语音服务具备按目标拨号能力。
3. 清理仅在收到 `deleted=true` 且操作 ID 一致时确认。响应丢失或关联清理未完成时，可按原操作 ID 查 `GET /v1/session-deletions/{operation_id}`，按[原删除进度][persistence]核对。条件清理重试仍须使用原操作、原创建身份和同一会话。重复挂断无法代替这一步。

## 复验入口

| 观察点 | 可复查的用例 |
| --- | --- |
| 预热与录音 | [预热只连接][py:test_provider_prewarm_connects_without_starting_recognition]、[服务未就绪时接收音频][py:test_transcription_stream_queues_audio_before_provider_ready]、[授权撤销与停止超时][input-tests]、[切换草稿与手改冲突][draft-tests] |
| QQ 语音 | [平台转写优先、服务回退与失败时保留随附文字][qq-tests]、[语音不作为普通附件导入][py:test_resolver_keeps_voice_out_of_general_attachment_pipeline] |
| 通话与窗口换代 | [跨窗快照与目标][voice-sync-test]、[拨号预留与停收][py:test_dial_reservation_precedes_session_creation]、[原通话挂断与后继交接][py:test_voice_old_call_cannot_switch_delete_or_answer_after_handoff] |
| 通话时序与失败 | [拨号授权、并行启动和挂断][call-tests]、[重复挂断][py:TestAC2CallStop.test_stop_is_idempotent]、[请求转发][py:TestAC4LLMProxySessionInject.test_proxy_injects_session_header_and_streams]、[语音请求通道][py:TestSessionIdHeader.test_voice_headers_use_voice_prompt_for_this_turn]、[流式错误提示][py:TestStreamingError.test_voice_stream_error_returns_spoken_fallback]、[活动通话阻止停机][py:test_pending_and_active_calls_block_shutdown] |
| 临时会话去留 | [两个本地服务联测判空与迟到收件][py:test_voice_hangup_checks_saved_dialog]、[原身份重试][py:TestDeleteSessionEndpoint.test_voice_cleanup_retry_is_scoped_to_its_condition_and_creation]、[保留排队执行][py:TestDeleteSessionEndpoint.test_voice_cleanup_preserves_queued_run] |

这些用例通过进程内请求、模拟设备或外部服务替身检查交接行为。系统实际授权、公网回调可达性、真实收音与播放仍需对应环境的独立证据。

[composer]: ../../../frontend/src/pages/chat/components/Composer.tsx
[actions]: ../../../frontend/src/pages/pet/ActionBar.tsx
[persistence]: session-persistence.md
[py:QQVoiceMessageResolver.resolve]: ../../../agent_bridge/src/agent_bridge/protocols/im/voice.py
[py:VoiceBridgeTranscriptionClient.transcribe_wav]: ../../../agent_bridge/src/agent_bridge/protocols/im/voice_bridge_client.py
[shell]: ../../../frontend/src-tauri/src/lib.rs
[py:create_app]: ../../../voice_bridge/src/voice_bridge/app.py
[py:build_runtime]: ../../../voice_bridge/src/voice_bridge/assembly.py
[permissions]: ../../../frontend/src/lib/permissions/index.ts
[guard]: ../../../frontend/src/lib/permissions/featureGuard.ts
[windows]: ../../../frontend/src-tauri/src/permissions/platform/windows.rs
[platform]: ../../../frontend/src-tauri/src/permissions/platform/mod.rs
[rtc]: ../../../frontend/src/services/voice/rtcClient.ts
[py:build_volc_headers]: ../../../voice_bridge/src/voice_bridge/asr/volc.py
[py:VoiceCredentialConfig.missing_names]: ../../../runtime_config/src/runtime_config/credentials.py
[py:missing_chat_credential_names]: ../../../voice_bridge/src/voice_bridge/runtime_config.py
[py:VolcAsrProvider.prewarm]: ../../../voice_bridge/src/voice_bridge/asr/volc.py
[py:VolcAsrProvider.start]: ../../../voice_bridge/src/voice_bridge/asr/volc.py
[input]: ../../../frontend/src/stores/voiceInput.ts
[recorder]: ../../../frontend/src/services/voiceInput/recorder.ts
[input-api]: ../../../frontend/src/services/api/voiceInput.ts
[py:register_transcription_routes]: ../../../voice_bridge/src/voice_bridge/routes/transcription.py
[draft]: ../../../frontend/src/services/voiceInput/draftSession.ts
[draft-hook]: ../../../frontend/src/pages/chat/components/useVoiceDraft.ts
[pet]: ../../../frontend/src/pages/pet/App.tsx
[window]: ../../../frontend/src/pages/voice-call/main.tsx
[call]: ../../../frontend/src/stores/voice.ts
[resources]: ../../../frontend/src/stores/voiceCallResources.ts
[voice-sync]: ../../../frontend/src/stores/voiceSync.ts
[voice-sync-test]: ../../../frontend/src/stores/voiceSync.test.ts
[desktop]: desktop-runtime.md
[active-session]: ../../../frontend/src/lib/active-chat-session.ts
[chat]: ../../../frontend/src/pages/chat/components/ChatContentSurface.tsx
[phases]: ../../../frontend/src/stores/voiceStateMachine.ts
[placement]: ../../../frontend/src-tauri/src/window_placement.rs
[supervisor]: ../../../frontend/src-tauri/src/runtime_services/supervisor.rs
[tunnel]: ../../../frontend/src-tauri/src/runtime_services/supervisor/voice.rs
[consent]: ../../../frontend/src/components/voice/VoiceTunnelConsentDialog.tsx
[call-api]: ../../../frontend/src/services/api/voice.ts
[py:register_control_routes]: ../../../voice_bridge/src/voice_bridge/routes/control.py
[py:register_voice_session_routes]: ../../../agent_bridge/src/agent_bridge/routes/voice_sessions.py
[py:VoiceCallOwners]: ../../../agent_bridge/src/agent_bridge/voice_calls.py
[py:Conversation.switch_channel]: ../../../agent/src/agent/conversation.py
[py:CallRegistry]: ../../../voice_bridge/src/voice_bridge/calls/registry.py
[py:build_scenes]: ../../../voice_bridge/src/voice_bridge/rtc/scenes.py
[py:VoiceCallEventHub.publish]: ../../../voice_bridge/src/voice_bridge/calls/events.py
[py:register_llm_proxy_routes]: ../../../voice_bridge/src/voice_bridge/routes/llm_proxy.py
[py:create_http_client]: ../../../voice_bridge/src/voice_bridge/network.py
[py:register_routes]: ../../../agent_bridge/src/agent_bridge/protocols/openai/routes.py
[py:SessionBridge.bind_persistent]: ../../../agent_bridge/src/agent_bridge/session_bridge.py
[py:AgentRuntime.submit]: ../../../agent/src/agent/runtime/__init__.py
[py:Conversation.stream]: ../../../agent/src/agent/conversation.py
[py:encode_streaming]: ../../../agent_bridge/src/agent_bridge/protocols/openai/encoders.py
[py:VoiceLifecycleController.quiesce]: ../../../voice_bridge/src/voice_bridge/lifecycle.py
[py:AgentBridgeClient.has_dialog]: ../../../voice_bridge/src/voice_bridge/clients/agent_bridge.py
[py:SessionRead.has_dialog_history]: ../../../agent/src/agent/sessions/reading/snapshot.py
[py:AgentBridgeClient.cleanup_empty_voice]: ../../../voice_bridge/src/voice_bridge/clients/agent_bridge.py
[py:register_delete_routes]: ../../../agent_bridge/src/agent_bridge/session_deletion.py
[py:SessionDeletions.run]: ../../../agent/src/agent/sessions/deletion.py
[py:test_provider_prewarm_connects_without_starting_recognition]: ../../../voice_bridge/tests/unit/test_volc_asr.py
[py:test_transcription_stream_queues_audio_before_provider_ready]: ../../../voice_bridge/tests/unit/test_transcription_route.py
[input-tests]: ../../../frontend/src/stores/voiceInput.test.ts
[draft-tests]: ../../../frontend/src/pages/chat/components/useVoiceDraft.integration.test.ts
[call-tests]: ../../../frontend/src/stores/voice.test.ts
[py:test_dial_reservation_precedes_session_creation]: ../../../voice_bridge/tests/integration/test_acceptance_criteria.py
[py:test_voice_old_call_cannot_switch_delete_or_answer_after_handoff]: ../../../agent_bridge/tests/test_meta_channel_routes.py
[py:TestAC2CallStop.test_stop_is_idempotent]: ../../../voice_bridge/tests/integration/test_acceptance_criteria.py
[py:TestAC4LLMProxySessionInject.test_proxy_injects_session_header_and_streams]: ../../../voice_bridge/tests/integration/test_acceptance_criteria.py
[py:TestSessionIdHeader.test_voice_headers_use_voice_prompt_for_this_turn]: ../../../agent_bridge/tests/test_openai_routes.py
[py:TestStreamingError.test_voice_stream_error_returns_spoken_fallback]: ../../../agent_bridge/tests/test_openai_routes.py
[py:test_pending_and_active_calls_block_shutdown]: ../../../voice_bridge/tests/unit/test_voice_lifecycle.py
[py:test_voice_hangup_checks_saved_dialog]: ../../../agent_bridge/tests/test_meta_channel_routes.py
[py:TestDeleteSessionEndpoint.test_voice_cleanup_retry_is_scoped_to_its_condition_and_creation]: ../../../agent_bridge/tests/test_meta_channel_routes.py
[py:TestDeleteSessionEndpoint.test_voice_cleanup_preserves_queued_run]: ../../../agent_bridge/tests/test_meta_channel_routes.py
[im]: im.md
[qq-tests]: ../../../agent_bridge/tests/test_im_voice.py
[py:test_resolver_keeps_voice_out_of_general_attachment_pipeline]: ../../../agent_bridge/tests/test_im_attachments.py
