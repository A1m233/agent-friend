# 附件、文字引用与图片交付

用户引用上一条回复，附上一张图问“这两处一样吗”。**核实图片是否送入模型，要看具体请求里的图片内容。** 输入框的缩略图只展示预览。收件记录能证明这条输入带了哪个文件，还需核对工具是否读图、提供方是否接受了带图请求。

## 文件传到哪一步了？

| 要核对的事实 | 入口与边界 |
| --- | --- |
| 桌面上传完成 | [上传服务][upload]把文件流交给 [Bridge 草稿接口][routes]。[导入][py:AttachmentStore.import_stream]按字节计算 SHA-256 作为 `asset_id`。相同内容可共用原件，每次上传各有 `draftId`、展示名和到期时间。按文件头识别 PNG、JPEG、WebP 图片，GIF 作为文档保存。此时未解析正文。 |
| 能否附带文件 | [模型目录][catalog]给出 `attachmentInputs`。[文件处理能力][py:BridgeRuntime.session_files_available]要求附件库、可用命令环境及 `session_files`、`exec_command`，模型还须支持工具调用。[服务端校验][py:prepare_attachment_input]复核草稿类型或已有原件的元数据，按[应用限制][py:AttachmentInputPolicy.validate]分别检查本次输入的附件数、单件大小与合计大小。单个草稿上传成功不保证整批能发送。 |
| 哪些入口接受附件 | 普通桌面输入的 [AG-UI 解码][py:decode_run_agent_input]只从本机托管的草稿地址取附件标识，同一草稿不能重复出现。带原目标校验的普通输入允许仅发附件或引用。启动等待中的首发只收普通文字。Bridge 的 [OpenAI 兼容入口][py:decode_chat_completion_request]从内容数组中只取文本，图片字段不会导入附件库。 |
| 会话如何找到原件 | [会话索引][index]按消息事件 ID 与附件序号派生 `file_ref`。[会话文件查询][py:SessionRead.attachments]只列当前会话活动消息的附件。同名的不同文件和多次发送的同一文件都能按来源区分。 |

[普通收件][py:SessionRequestService.receive_human]先查原消息。新请求把有序的草稿 ID 和类型纳入请求指纹，解析后把附件引用写入 `user_input_received`。[消费草稿][py:AttachmentStore.consume_drafts]保留原到期时间。响应丢失时，按[原请求核对回执][persistence]。即使草稿已释放，也可从已确认的收件记录还原附件引用。确认未收件且草稿已过期时，需重新添加文件。见[释放草稿与丢回执交错][py:test_input_receipts_survive_lost_ack_and_expired_draft]和[换代后核对带附件的原请求][py:test_rich_input_replay_after_bridge_restart_and_draft_expiry]。

[定时任务保存][py:_task_inputs]可组合已有附件与新草稿。保存时先核对文件处理能力，再把解析后的引用写入任务选项，引用保护持续到任务写入完成。任务触发后，各次执行快照可以独立保留原件。

## 引用的一句话算谁说的？

- [桌面选区][selection]保存同一可引用文本块内的引文快照、消息 ID、文本块 ID、渲染文本的 UTF-16 区间。重新定位时先核对区间内的文本，失配时只接受唯一匹配。[服务端][py:validate_reference_sources]在当前会话核对消息与文本块事件，按事件确定来源角色。此校验不逐字还原前端选区。
- [QQ 整条引用][py:QQReferenceResolver.resolve]由[渠道侧核实来源][im]。外部引用即使带有原文，也不能认定是当前会话中的真人发言。尤其要核对[聚合消息部分失活][py:test_aggregate_quote_restores_all_source_items_and_fails_closed_if_inactive]时传给模型的角色与可用性。
- [提交给模型][py:render_user_content_for_model]时按顺序带上角色、可用性和可用引文，单列本次正文。定位坐标和平台键留在应用内。[记忆检索][py:render_retrieval_query]可使用带来源的引文，[记忆抽取输入][py:render_memory_user_text]只保留引用关系和用户本次正文。见[仅引用、顺序与来源回归][quote-tests]。

## 模型拿到了文件名、正文还是画面？

普通输入在首次模型请求前[逐件准备附件][py:SessionFileInputs.prepare]，插话在采纳时准备。[创建只读副本][py:SessionFileService.prepare]先核对当前会话的活动引用，再校验原件大小和摘要。原件损坏时即使有同名文件或旧副本也会失败。普通输入准备失败时保留已保存的消息，停止本次模型调用。见[准备失败与投影回归][file-tests]和[工作区的副本与发布保护][workspace]。

[消息投影][py:project_file_message]给出来源、名称、类型、大小和摘要。匹配当前准备结果时附上 `file_ref`、来源消息和相对路径。历史文件可用 `session_files list` 找回引用，再用 `prepare` 恢复副本。正文要看工具实际读了哪些页或片段。会话压缩不改变文件归属，见[跨轮、重开、失活与同名文件][session-file-tests]。

| 用户操作 | 画面的来源和限制 |
| --- | --- |
| 让助手看图 | [看图工具][py:ViewImageTool.invoke]用当前会话 `file_ref` 直接读取原件，或凭本轮 `read_image` 授权读取指定范围内的文件。[静态解码][py:validate_image]另查文件格式、单图字节数、像素总量和单边长度。已上传的图也可能因尺寸超限而无法查看。 |
| 用命令产生截图或分析图 | 沙箱缓冲命令显式申请 `output_images`，在执行前检查读图权限和模型能力。[结果收集][py:CommandImageOutput.collect]按标准输出中的相对路径读取并保存快照。命令已执行而回图失败时单独核查图片，避免重复执行有副作用的操作。 |
| 从 QQ 发送媒体 | [非语音附件][py:IMAttachmentResolver.resolve]下载后进入同一附件库。[语音消息][voice]则经[转写][asr]提供文字。[QQ 内置表情][py:QQFaceResolver.resolve]只提供语义标签时，模型只能据此理解表情，无法判断具体画面或动作。见[媒体回归][media-tests]及[渠道接收与回复][im]。 |

[工具图片能力][py:supports_tool_images]由当前客户端绑定和路由决定。核查工具结果的 `images`、实际模型请求及[提供方的图片拒绝处理][providers]。历史图片因预算省略时，可用 [recover_tool_result][py:ToolResultRecoveryTool.invoke] 的 `images` 模式按原结果引用恢复当时的快照。[单批工具结果][image-limits]允许的图片数高于[桌面解析][tool-images]的上限。例如，含五张小图的结果能通过工具侧的数量检查，桌面却会把整个图片数组当作空。

## 生成的图片保存了吗？对方收到了吗？

[模型流中的图片结果][py:AssistantOutput.track_assistant_stream]和当前连接启用的[独立生图工具][py:ImagegenTool.invoke]共用[图片校验与保存][py:save_generated_image]。编辑图片时，工具可从会话文件、授权文件或最近的会话图片取参考图。保存成功后，助手消息用 `generated_image` 和 `attachments` 记录结果。[桌面][assistant-images]按消息 ID 更新同一图片块，按输出序号排列图文。开始事件只表示等待。流中断或图片损坏时可保留带错误码的失败项，生图工具失败通过工具错误返回。见[图文顺序与中断重放][generation-tests]及[同轮重复请求][py:test_same_turn_duplicate_produces_one_image]。

[QQ 回复][im-router]从[本会话仍有效的生成消息][py:SessionBridge.generated_image_path]取单张原件并校验摘要，再[按图文顺序投递][py:deliver_images]。[分段回执][py:SessionBridge.record_image_delivery]记录来源消息、分段序号和送达、失败或未知结果。迟到的回执在共享事件循环之外补记，不能占着事件循环等待同会话后继释放。投递结果不明时保留原图，不重新生图。见[原件篡改与迟到回执][delivery-tests]。

[跨会话主动分享工具][py:SendConversationMessageTool]只发送正文，可关联已读取的消息。正文中的 Markdown 图片依赖接收端访问地址。`asset_id` 和 `file_ref` 无法自动转成可见图片。[内部投递服务][py:SessionDeliveryService.submit]仍有附件兼容路径，同时通知 IM 时限单张图片。旧记录须能核实原绑定和创建身份才能新发，见[具备原始证据的图片重开后投递一次][py:test_legacy_queued_image_survives_service_restart_and_delivers_once]。

## 移除附件、编辑或永久删除后，何时能回收原件？

[移除草稿][drafts]释放对应的临时租约。[编辑重发][edit]省略附件或引用字段时沿用原值，显式空数组清除对应项。保留已有附件时按原消息上的出现次数核对，可与新草稿混排。编辑还要复核原消息、原文与引用指纹。见[顺序与跨消息借用回归][edit-tests]。

**会话文件工具只查活动消息，回收原件还要查原始日志和其他持有者。** 编辑撤回的记录仍可能保护原件。永久删除单个会话后，其他会话、任务或投递也可能继续使用同一份内容。

1. [发布保护][py:AttachmentInputPlan.publishing]核实原件，在同一附件根目录按资产登记[进程间占用][py:PublicationRegistry]。[输入票据][py:InputTicket.release_after_publication]把保护交给实际写入者。HTTP 等待结束后，已开始写入的输入仍受保护，直到写入返回。尚在排队的输入取消后可释放保护。发布进程意外退出时，清理方确认占用已解除后仍须核对已提交的引用。
2. [Bridge 启动][startup]及[永久删除的关联清理][py:cleanup_steps]触发[引用核对][py:reconcile_attachments]。按核对开始时的元数据修改时间冻结候选，尚在宽限期内的原件不进入本次清扫。无候选时跳过业务库和会话日志。存在候选时依次查[未删除的定时任务及仍保存的各次执行快照][tasks]、[未终结请求][requests]、[会话排队或 IM 待发、发送中的投递][deliveries]，最后查会话日志，覆盖请求向会话移交的时间窗。
3. [原始日志核对][py:SessionReader.raw_asset_marks]包括失活记录、隐藏会话和内部事件中的 `attachments` 与 `images`。索引无法证明覆盖当前日志时回读原记录。标记阶段若发现历史变化、引用损坏或收到取消信号，放弃本次清扫。永久删除流程在引用无法核实时保留待完成状态。
4. 标记前记录当前发布占用，读取业务账本时不持有附件跨进程锁。清扫前[复核本次标记][py:PublicationRegistry.sweep]。期间有新的发布交接，即使写入者已经提交并释放占用，也要放弃本轮清扫，避免漏掉账本读完后才写入的引用。
5. [清扫][py:AttachmentStore.reconcile]复查当前占用，完整读取草稿后才处理过期项。目录读取失败或草稿损坏时停止，不把读错当成无引用。仅删除已到宽限期且没有任何持有者的原件。见[跨进程交接与草稿读错][publication-tests]、[失活记录与取消][gc-tests]和[任务删除后保留执行快照所需原件][py:test_task_and_occurrence_assets_survive_draft_expiry_and_task_deletion]。

## 换机和恢复备份会删掉本机任务引用的文件吗？

[数据替换][migration]轮换附件目录，目标设备的业务账本仍在本地。替换前[只读盘点][py:migration_attachment_ids]任务、执行快照、未结请求和投递的引用。[本机附件保留][retention]还检查未过期的目标机草稿，把必要的原件和元数据补入暂存区。同摘要的文件校验字节和大小后才复用。无法确认引用或文件完整性时阻止替换。保留原件不会恢复业务发送或执行资格。见[旧账本盘点与未知版本回归][inventory-tests]。

[upload]: ../../../frontend/src/services/attachments.ts
[routes]: ../../../agent_bridge/src/agent_bridge/routes/attachments.py
[py:AttachmentStore.import_stream]: ../../../agent/src/agent/attachments/store.py
[catalog]: ../../../agent_bridge/src/agent_bridge/routes/models.py
[py:BridgeRuntime.session_files_available]: ../../../agent_bridge/src/agent_bridge/assembly.py
[py:prepare_attachment_input]: ../../../agent_bridge/src/agent_bridge/attachment_inputs.py
[py:AttachmentInputPolicy.validate]: ../../../agent/src/agent/attachments/input_policy.py
[py:decode_run_agent_input]: ../../../agent_bridge/src/agent_bridge/protocols/ag_ui/decoders.py
[py:decode_chat_completion_request]: ../../../agent_bridge/src/agent_bridge/protocols/openai/decoders.py
[index]: ../../../agent/src/agent/sessions/business_index/index.py
[py:SessionRead.attachments]: ../../../agent/src/agent/sessions/reading/snapshot.py
[py:SessionRequestService.receive_human]: ../../../agent_bridge/src/agent_bridge/session_requests/service.py
[py:AttachmentStore.consume_drafts]: ../../../agent/src/agent/attachments/store.py
[persistence]: session-persistence.md
[py:test_input_receipts_survive_lost_ack_and_expired_draft]: ../../../agent_bridge/tests/test_human_input.py
[py:test_rich_input_replay_after_bridge_restart_and_draft_expiry]: ../../../agent_bridge/tests/test_ordinary_input_target.py
[py:_task_inputs]: ../../../agent_bridge/src/agent_bridge/routes/scheduled_tasks.py
[selection]: ../../../frontend/src/pages/chat/components/messageQuoteSelection.ts
[py:validate_reference_sources]: ../../../agent/src/agent/message_references/validation.py
[py:QQReferenceResolver.resolve]: ../../../agent_bridge/src/agent_bridge/protocols/im/qq_references.py
[py:test_aggregate_quote_restores_all_source_items_and_fails_closed_if_inactive]: ../../../agent_bridge/tests/test_im_qq_references.py
[py:render_user_content_for_model]: ../../../agent/src/agent/message_references/render.py
[py:render_retrieval_query]: ../../../agent/src/agent/message_references/render.py
[py:render_memory_user_text]: ../../../agent/src/agent/message_references/render.py
[quote-tests]: ../../../agent/tests/test_message_references.py
[py:SessionFileInputs.prepare]: ../../../agent/src/agent/session_files/inputs.py
[py:SessionFileService.prepare]: ../../../agent/src/agent/session_files/service.py
[file-tests]: ../../../agent/tests/test_session_file_inputs.py
[workspace]: session-workspace.md
[py:project_file_message]: ../../../agent/src/agent/attachments/input_projection.py
[session-file-tests]: ../../../agent/tests/test_session_files.py
[py:ViewImageTool.invoke]: ../../../agent/src/agent/tools/builtin/view_image/tool.py
[py:validate_image]: ../../../agent/src/agent/image_reading/service.py
[py:CommandImageOutput.collect]: ../../../agent/src/agent/command_runtime/image_output.py
[py:IMAttachmentResolver.resolve]: ../../../agent_bridge/src/agent_bridge/protocols/im/attachments.py
[voice]: ../../../agent_bridge/src/agent_bridge/protocols/im/voice.py
[py:QQFaceResolver.resolve]: ../../../agent_bridge/src/agent_bridge/protocols/im/media.py
[media-tests]: ../../../agent_bridge/tests/test_im_media.py
[im]: im.md
[py:supports_tool_images]: ../../../llm_providers/src/llm_providers/multimodal/tool_images.py
[providers]: providers.md
[py:ToolResultRecoveryTool.invoke]: ../../../agent/src/agent/tools/builtin/tool_result_recovery/tool.py
[image-limits]: ../../../llm_providers/src/llm_providers/multimodal/limits.py
[tool-images]: ../../../frontend/src/stores/toolImages.ts
[py:AssistantOutput.track_assistant_stream]: ../../../agent/src/agent/conversation_engine/output.py
[py:ImagegenTool.invoke]: ../../../agent/src/agent/tools/builtin/image_gen/tool.py
[py:save_generated_image]: ../../../agent/src/agent/generated_images/service.py
[assistant-images]: ../../../frontend/src/stores/assistantImages.ts
[generation-tests]: ../../../agent/tests/test_generated_images.py
[py:test_same_turn_duplicate_produces_one_image]: ../../../agent/tests/test_imagegen_tool.py
[im-router]: ../../../agent_bridge/src/agent_bridge/protocols/im/router.py
[py:SessionBridge.generated_image_path]: ../../../agent_bridge/src/agent_bridge/session_bridge.py
[py:deliver_images]: ../../../agent_bridge/src/agent_bridge/protocols/im/delivery/images.py
[py:SessionBridge.record_image_delivery]: ../../../agent_bridge/src/agent_bridge/session_bridge.py
[delivery-tests]: ../../../agent_bridge/tests/test_session_bridge_reads.py
[py:SendConversationMessageTool]: ../../../agent/src/agent/tools/builtin/conversation_access/delivery.py
[py:SessionDeliveryService.submit]: ../../../agent_bridge/src/agent_bridge/session_delivery/service.py
[py:test_legacy_queued_image_survives_service_restart_and_delivers_once]: ../../../agent_bridge/tests/test_session_delivery_service.py
[drafts]: ../../../frontend/src/stores/drafts.ts
[edit]: ../../../agent_bridge/src/agent_bridge/routes/meta.py
[edit-tests]: ../../../agent_bridge/tests/test_meta_channel_routes.py
[py:AttachmentInputPlan.publishing]: ../../../agent_bridge/src/agent_bridge/attachment_inputs.py
[py:PublicationRegistry]: ../../../agent/src/agent/attachments/publication.py
[py:PublicationRegistry.sweep]: ../../../agent/src/agent/attachments/publication.py
[publication-tests]: ../../../agent/tests/test_attachment_publication_process.py
[migration]: migration.md
[py:migration_attachment_ids]: ../../../agent_bridge/src/agent_bridge/attachment_reconciliation.py
[retention]: ../../../frontend/src-tauri/src/data_migration/attachment_retention.rs
[inventory-tests]: ../../../agent_bridge/tests/test_migration_attachment_inventory.py
[py:InputTicket.release_after_publication]: ../../../agent/src/agent/runtime/steering.py
[startup]: ../../../agent_bridge/src/agent_bridge/app.py
[py:cleanup_steps]: ../../../agent_bridge/src/agent_bridge/session_deletion.py
[py:reconcile_attachments]: ../../../agent_bridge/src/agent_bridge/attachment_reconciliation.py
[tasks]: ../../../agent/src/agent/scheduled_tasks/store.py
[requests]: ../../../agent/src/agent/session_requests/store.py
[deliveries]: ../../../agent/src/agent/session_delivery/store.py
[py:SessionReader.raw_asset_marks]: ../../../agent/src/agent/sessions/reading/reader.py
[py:AttachmentStore.reconcile]: ../../../agent/src/agent/attachments/store.py
[gc-tests]: ../../../agent/tests/test_attachment_reference_indexes.py
[py:test_task_and_occurrence_assets_survive_draft_expiry_and_task_deletion]: ../../../agent_bridge/tests/test_session_requests.py
[asr]: voice.md
