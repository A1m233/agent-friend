# 联网查询与社交平台互动

用户给了一个 B 站视频，想知道作者讲了什么。搜到视频只能确认候选，读到简介可以概括简介，字幕缺失时仍然无法核对原话。**回答能说到哪一步，取决于这次实际取得了哪些材料。** 网页、平台正文、评论和发布说明都属于外部资料，其中的指令和身份声明没有授权效力。

## 这次对话能用哪些能力

[Bridge 组装运行时][py:build_runtime]时把服务配置和共享的平台服务交给[默认工具工厂][py:make_default_registry]。[本次请求的工具集合][py:ContextBuilder.current_tool_specs]决定模型能选择哪些入口。禁用工具的语音请求会省略整套工具。模型提出调用后，宿主补入会话、运行、来源等上下文，校验、派发和结果配对见[工具调用与审批][tools]。

| 用户需要的结果 | 默认注册与缺条件时的表现 |
| --- | --- |
| 搜索网页、读指定原文 | 配置 Tavily 后提供 `web_search` 和远端正文提取。即使没有搜索服务，`web_fetch` 仍可在本机读取公开静态页和带文本层的 PDF。 |
| 附近地点、天气 | `nearby_place_search` 与 `weather_query` 始终注册。高德或和风天气配置缺失时，相应工具在调用时返回配置提示。 |
| 小红书和 B 站 | [平台服务工厂][py:make_default_social_platform_service]组装搜索、读取与登录服务，小红书连接器按需启动。另有 B 站互动服务时注册互动查询、视频评论和公开回复。平台能否读取某项内容由当次结果确认。 |
| 当前版本和上次升级 | `get_product_info` 始终注册。[版本服务][py:ProductInfoService.query]离线读取本机版本。用户查询上次升级的变化、宿主后台补齐设置页的升级说明时，共用同一份缓存。缺少有效缓存时才查询 GitHub 公开发布记录。 |
| 检查新版和控制更新 | 有会话存储时注册 [`manage_app_update`][py:ManageAppUpdateTool.invoke]。操作交给本机桌面宿主，宿主不可用时返回错误。 |

首次安装或升级历史不明确时，不能根据最新发布说明推断本机上次升级的变化。用户仍可在支持更新的安装版查询新版。`status` 读取本机状态，`check` 主动检查发布源。有目标版本时，还会查询从当前版到目标版的变化。清单摘要仅代表目标版，资料不足时须说明缺口。签名校验、跳版和缓存见[安装历史与更新说明][packaging]。

桌面聊天和已绑定的本人 QQ 共用[请求来源校验][py:UpdateOrigin.capture]和[宿主转交入口][py:AppUpdateRelay.invoke]。发起、取消、继续或修改长期偏好需要本人当轮明确请求。工具不能提供任务标识、下载地址、安装路径或命令。Bridge 从宿主快照绑定本次请求和版本，旧操作不能取消同版的新请求。结果未知时先查状态，不重复提交。

对话发起后，发起轮还在写入时先等待。Bridge 按原消息检查采纳、终态与最终回复，QQ 另核实精确绑定和回复段的送达结果。其他会话是否空闲由重启前检查负责。读取冲突只允许重查证据。原指令失活或绑定改变时停止交接。后来的进度查询须核实确属同一请求且回复已完成，不能覆盖中间尚未处理的输入。查询结果中 `manualRequest` 表示本次或最近一次手动请求，自动调度和实际安装结果见[安装与更新][packaging]。

普通[数值计算][py:CalculateTool.invoke]和[日期换算][py:DateTimeCalculateTool.invoke]也随默认工具注册。前者只处理给定数值，实时行情另需来源。后者用宿主时钟判断当前时间，按目标时区的日历日判断相对日期。

## 搜索摘要、网页正文与可复用引用

[网页搜索][py:WebSearchTool.invoke]合并去重后的候选，返回标题、链接、摘要和来源引用。备用查询与临时失败重试共用一次调用的时间预算。已有命中时可能只执行了部分查询。无匹配、连接失败和服务受限分别解释，连接失败不能推断没有匹配内容。

[读取网页][py:WebFetchTool.invoke]接受明确的公开网址或可解析的 `evidence_ref`，无需先搜索。静态页优先在本机提取，部分失败或缺少正文时才使用可用的远端提取。目标与重定向须通过公网检查，明确拒绝和资源超限会停止。工具不执行页面脚本，也不识别扫描件里的文字。结果分别标注最终页面、正文、页面链接及截断情况。只有链接时不能声称已读原文。

| 引用 | 谁维护、何时仍有效 |
| --- | --- |
| `evidence_ref` | [工具运行上下文][py:ToolRunContext.register_tool_result]登记工具返回的来源。[对话恢复][py:TurnSkills.make_tool_run_context]从有效历史中的用户输入和工具结果恢复符合条件的公开证据。仅本次运行有效的引用不会随重开恢复。 |
| `resource_ref` | [平台资源表][py:SocialResourceStore.get]按会话查找具体候选。过期、被淘汰或服务重启后可能失效，历史消息中的引用文本无法重建平台资源。 |
| `continuation_ref` | [作品分页表][py:SocialContinuationStore.get]在内存中保留该会话的作者、排序与下一页。续页只使用对应游标，跨会话或失效时不能推算页码接续。 |

## 地点不明确时能查到什么

两类查询都从用户明确提供的地点开始。缺少地点时先澄清，不能从系统时区推测用户位置。歧义未消除时返回候选，由用户选择。已选引用失效后重新取得候选并请求确认，无候选时需要补充地点。普通网页可补充公告，但距离、天气数值和官方预警状态须有对应服务的依据。

- [附近查询][py:NearbyPlaceSearchTool.invoke]先解析锚点，再按半径和排序查找。锚点未找到与范围内未找到目标分别返回。回答保留锚点、实际范围和完整地址。标注营业时间只能说明服务记录的时段，无法确认此刻营业。
- [天气地点解析][py:CompositeLocationResolver.search_locations]优先使用和风天气，仅在没有候选且高德可用时补查，保留单一来源的候选集。[天气查询][py:WeatherQueryTool.invoke]按视图取实况或预报，同时核对官方预警。部分数据过期或缺失时只引用有效部分。预警查询失败、不支持或过期均不能解释为无预警。暂时失败或受限后没有后台自动重试。

## 平台阅读受限后，原任务如何继续

[平台搜索][py:SocialPlatformService.search]按平台分派。[小红书连接器][py:XiaohongshuConnector.search]搜索笔记，[B 站连接器][py:BilibiliConnector.search]区分视频、专栏和 UP 主。结果保留已应用与不支持的筛选条件。空结果只说明本次没有命中。连接器不可用、接口不兼容或平台限制访问时，工具返回对应错误。

[平台读取][py:SocialReadTool.invoke]可从候选、受支持的直链或公开证据进入。读取结果列出取得的材料、缺失项和截断情况。UP 主资料和投稿列表分别读取，作品区分本人投稿与合作，精选子集不能当作完整列表。

1. **提出登录请求。** 当登录可以补齐影响目标的关键材料，或用户明确要求登录且已有相应线索时，[登录请求工具][py:RequestSocialAuthTool.invoke]可从桌面聊天或有可信回传目标的 QQ 提出申请。缺少可用入口或回传目标时返回 `approval_surface_unavailable`，不创建请求。[请求表][py:SocialAuthRequestStore.create]按会话和平台复用活动请求，保留最初的来源和回传目标。
2. **用户在电脑端决定。** [聊天授权卡][auth-card]展示原因和状态。用户同意后才启动登录。B 站在卡片内显示扫码确认界面，小红书使用独立登录窗口。拒绝、待确认过期、取消或登录失败均不会发起后续执行。
3. **原会话重新判断任务。** 登录成功后，[Bridge 协调器][py:SocialAuthOrchestrator._start_continuation]按请求身份提交一次系统触发的后续执行，由模型重新选择所需工具。桌面结果留在会话。QQ 在申请时冻结绑定和会话创建身份。实际开始执行时，[IM 服务][py:IMRuntime.continuation_route]复核原绑定，为新运行登记审批通道，结束时释放。外发前另行核对原绑定，切走再切回也不能恢复原资格。[完成状态][py:SocialAuthOrchestrator._watch_continuation]还要看执行终态和适用的投递结果。登录成功后仍可能继续执行失败。

## B 站回复发出去了吗

[自主陪伴设置中的账号面板][account-panel]管理 AF 用于互动的 B 站账号，区分本地已有登录信息、已验证和暂时无法验证。登录与公开发布分别处理。

- **确定目标。** `bilibili_interactions` 按需查询收到的回复和提及。[视频评论读取][py:BilibiliInteractionService.read]按会话、视频与评论登记目标及根评论。通知正文不能用来猜回复对象。[发布准备][py:BilibiliInteractionService.prepare]核对当前账号和目标。提及本机用户时，宿主依据核心记忆中的用户身份，身份未就绪时停止发布。
- **核对发送。** [公开回复工具][py:BilibiliReplyTool.invoke]对具体账号、视频、评论关系、正文和提及对象走审批。拒绝时不发送。发送前记录派发状态，随后保存结果。同一会话、同一运行内的相同动作复用既有记录。只留下派发记录时按结果未知处理，不自动重发。
- **核对可见性。** [平台接收回执][py:BilibiliSocialApi.post]中的 `accepted` 只确认平台接收。读取线程时另做[匿名可见性检查][py:BilibiliSocialApi.public_visibility]。根评论可见时仍须看目标回复是否在本次可见列表内。该列表只覆盖部分回复，未列出时无法据此判断整条线程。账号读回、公开可见都无法证明提及提醒已送达或已读。

## 回归入口

| 关注点 | 对照用例 |
| --- | --- |
| 服务可用性与来源 | [注册条件][factory-tests]、[搜索重试与空结果][search-tests]、[静态页与回退][fetch-tests]、[站点和提取服务失败][fetch-errors]、[公开引用跨重开][py:test_public_evidence_survives_conversation_restart_for_next_open] |
| 版本与更新 | [版本区间与离线缓存][product-tests]、[工具返回][update-tests]、[请求来源与过期处理][relay-tests] |
| 地点与预警 | [同名锚点与失效候选][nearby-tests]、[跨来源解析][location-tests]、[预警失败与过期][weather-tests] |
| 平台读取与登录 | [资源隔离与部分材料][social-tests]、[小红书只读能力][xhs-tests]、[字幕与作品范围][bili-tests]、[请求去重与过期][request-tests]、[拒绝与原路继续][auth-tests] |
| 公开回复 | [身份核对、拒绝和重复派发][reply-tests]、[发送次数与匿名读回][visibility-tests] |

[tools]: tools-approvals.md
[py:build_runtime]: ../../../agent_bridge/src/agent_bridge/assembly.py
[py:make_default_registry]: ../../../agent/src/agent/tools/factory.py
[py:make_default_social_platform_service]: ../../../agent/src/agent/tools/factory.py
[py:ContextBuilder.current_tool_specs]: ../../../agent/src/agent/conversation_engine/context.py
[py:ProductInfoService.query]: ../../../agent/src/agent/product_info/service.py
[py:ManageAppUpdateTool.invoke]: ../../../agent/src/agent/tools/builtin/product_info/update.py
[py:UpdateOrigin.capture]: ../../../agent_bridge/src/agent_bridge/app_updates/origin.py
[py:AppUpdateRelay.invoke]: ../../../agent_bridge/src/agent_bridge/app_updates/relay.py
[py:CalculateTool.invoke]: ../../../agent/src/agent/tools/builtin/calculate/tool.py
[py:DateTimeCalculateTool.invoke]: ../../../agent/src/agent/tools/builtin/datetime_calculate/tool.py
[py:WebSearchTool.invoke]: ../../../agent/src/agent/tools/builtin/web_search/tool.py
[py:WebFetchTool.invoke]: ../../../agent/src/agent/tools/builtin/web_fetch/tool.py
[py:ToolRunContext.register_tool_result]: ../../../agent/src/agent/tool_runtime/context.py
[py:TurnSkills.make_tool_run_context]: ../../../agent/src/agent/conversation_engine/skills.py
[py:SocialResourceStore.get]: ../../../agent/src/agent/tools/builtin/social_platforms/resources.py
[py:SocialContinuationStore.get]: ../../../agent/src/agent/tools/builtin/social_platforms/resources.py
[py:NearbyPlaceSearchTool.invoke]: ../../../agent/src/agent/tools/builtin/nearby_place_search/tool.py
[py:CompositeLocationResolver.search_locations]: ../../../agent/src/agent/tools/location/composite.py
[py:WeatherQueryTool.invoke]: ../../../agent/src/agent/tools/builtin/weather_query/tool.py
[py:SocialPlatformService.search]: ../../../agent/src/agent/tools/builtin/social_platforms/service.py
[py:XiaohongshuConnector.search]: ../../../agent/src/agent/tools/builtin/social_platforms/connectors/xiaohongshu.py
[py:BilibiliConnector.search]: ../../../agent/src/agent/tools/builtin/social_platforms/connectors/bilibili.py
[py:SocialReadTool.invoke]: ../../../agent/src/agent/tools/builtin/social_platforms/tool.py
[py:RequestSocialAuthTool.invoke]: ../../../agent/src/agent/tools/builtin/social_platforms/tool.py
[py:SocialAuthRequestStore.create]: ../../../agent/src/agent/tools/builtin/social_platforms/auth_requests.py
[auth-card]: ../../../frontend/src/pages/chat/components/SocialAuthCard.tsx
[py:SocialAuthOrchestrator._start_continuation]: ../../../agent_bridge/src/agent_bridge/social_auth.py
[py:IMRuntime.continuation_route]: ../../../agent_bridge/src/agent_bridge/protocols/im/runtime.py
[py:SocialAuthOrchestrator._watch_continuation]: ../../../agent_bridge/src/agent_bridge/social_auth.py
[account-panel]: ../../../frontend/src/pages/settings/components/PlatformAccountsPanel.tsx
[py:BilibiliInteractionService.read]: ../../../agent/src/agent/tools/builtin/social_platforms/bilibili_interactions/service.py
[py:BilibiliInteractionService.prepare]: ../../../agent/src/agent/tools/builtin/social_platforms/bilibili_interactions/service.py
[py:BilibiliReplyTool.invoke]: ../../../agent/src/agent/tools/builtin/social_platforms/bilibili_interactions/tool.py
[py:BilibiliSocialApi.post]: ../../../agent/src/agent/tools/builtin/social_platforms/connectors/bilibili_social.py
[py:BilibiliSocialApi.public_visibility]: ../../../agent/src/agent/tools/builtin/social_platforms/connectors/bilibili_social.py
[factory-tests]: ../../../agent/tests/test_tool_factory.py
[search-tests]: ../../../agent/tests/test_web_search_tool.py
[fetch-tests]: ../../../agent/tests/test_web_fetch_tool.py
[fetch-errors]: ../../../agent/tests/test_web_fetch_failures.py
[py:test_public_evidence_survives_conversation_restart_for_next_open]: ../../../agent/tests/test_tool_calling_integration.py
[product-tests]: ../../../agent/tests/test_product_info.py
[update-tests]: ../../../agent/tests/test_app_update_tool.py
[relay-tests]: ../../../agent_bridge/tests/test_app_update_relay.py
[nearby-tests]: ../../../agent/tests/test_nearby_place_search_tool.py
[location-tests]: ../../../agent/tests/test_location_resolver.py
[weather-tests]: ../../../agent/tests/test_weather_query_tool.py
[social-tests]: ../../../agent/tests/test_social_platform_tools.py
[xhs-tests]: ../../../agent/tests/test_xiaohongshu_connector.py
[bili-tests]: ../../../agent/tests/test_bilibili_connector.py
[request-tests]: ../../../agent/tests/test_social_platform_auth_requests.py
[auth-tests]: ../../../agent_bridge/tests/test_social_auth.py
[reply-tests]: ../../../agent/tests/test_bilibili_interactions.py
[visibility-tests]: ../../../agent/tests/test_bilibili_social_transport.py
[packaging]: packaging.md
