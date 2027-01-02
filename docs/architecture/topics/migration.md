# Windows 数据迁移与中断恢复

## 换电脑、恢复备份和覆盖升级分别会改什么？

[数据与迁移面板][panel]提供两条恢复路径。换电脑使用旧设备导出的 `.agentfriend-transfer` 文件和单独保管的 12 词迁移码。本机使用最近一次替换前的回滚备份。两者都先预检，再由用户确认**整体替换受管数据**。目标设备上独立保存的任务和投递记录留在本机，需要核实它们能否继续引用恢复后的会话、附件和绑定。

[桌面迁移命令][coordinator]只支持 Windows，其他平台的导出、预检和提交返回 `migration_platform_unsupported`。应用版本的覆盖升级由[安装与升级流程][packaging]负责。判断某次操作能恢复什么，要看它实际生成的迁移清单或本机备份。

## 哪些内容会一起迁入？

| 资产 | 采集、替换和例外 |
| --- | --- |
| 会话、记忆、人格、附件 | [文件清单][inventory]收集会话目录、记忆目录、人格及内部状态。迁移包和回滚备份只采集附件的 `blobs` 和 `metadata`。轮换前[核对并保留目标设备仍有引用的原件及有效草稿][retention]，详见[附件交接][attachments]。记忆向量索引文件跳过，恢复后由 Bridge 重建。 |
| 会话管理数据 | [会话文件检查][session-assets]允许旧格式，已迁入数据库的管理数据需同时带上对应标记。排除派生目录 `.navigation` 和管理库迁移留下的 `.v1.bak`。配套文件不完整或残留未结事务文件时拒绝采集。格式与接续条件见[会话写入与恢复][session-storage]。 |
| 桌宠、提示音和命令行历史 | 收集用户模型、通知提示音和 `.cli_history`。目录遍历排除 `.lock`、`.tmp` 和 `.part` 临时项。[文件替换][swap]保留目的设备的 `avatar-models/builtin`，逐项轮换其余模型内容。文件已迁入还需通过[桌宠的模型扫描与验证][pet]才可选用。 |
| 持久设置和最近会话 | [桌面设置][settings]取当前结构化快照。[界面延续信息][ui]只取最近会话 ID 与可选创建时间。恢复时找不到同 ID 的 JSONL 文件就清空两项。这一步只检查文件名，后续使用仍须核实原会话身份。窗口位置和桌宠朝向不随这份快照迁移。 |
| 系统凭据 | [运行凭据快照][secrets]逐项读取固定登记表中的正式 keyring 条目，导入时清除校验绑定并替换整组，包中缺失的登记项会从目的设备正式条目中删除。环境变量、旧文件和仅存在于兼容位置的值不在快照内。[自定义连接][connections]的地址、目录和凭据版本随设置迁移，动态命名的密钥在登记表以外，换机后须单独核对可用性。 |
| IM 绑定 | [Bridge 内部迁移路由][py:register_migration_routes]按对象导出凭据和路由状态。主动替换时仅为有依据的路由生成新的绑定身份，缺少路由状态的旧包不会沿用目的机绑定。[IM 凭据及状态写入][py:IMRuntime.migration_replace_credentials]后回读核对。仅管理模式不连接平台。[账号在线与发送资格][im]分别确认。 |

[用户数据根][py:user_data_dir]下的待办、定时任务、通知、会话请求与投递、IM 入站和回复数据库，以及用户技能、命令工作区等独立目录不参与[清单采集][inventory]或[目录轮换][swap]。替换前，[本机记录核对][py:LocalWork.prepare]保存原会话创建时间、路由、账本文件身份和已知执行结果。提交时[逐库处理旧工作][py:retire]，不根据导入的历史重跑或补发。未来的[定时计划与提醒][scheduling]另行判断。核对凭据来源和设置生效范围见[配置专题][configuration]。

面板里的会话文件数和记忆文件数来自清单。[Bridge 盘点][py:register_migration_routes]另查正常及归档会话、人格改动和 IM 绑定。语义记忆与情节记忆各最多读取一条，用于判断有无内容，不能作为完整条数对账。

导出时的文件配套检查不验证库内全部记录。实际导入时，Bridge 在准备本机回退资料及启用传入凭据前，分别[只读核对当前和传入的管理数据][py:validate_session_management]。旧格式只在内存中试迁移，避免改变待核对的文件摘要。传入库损坏不能阻止回滚原凭据。见[旧格式、撤销保留与损坏回归][session-transfer]。

## 迁移包生成和导入预检各证明了什么？

1. **导出。** [迁移协调器][coordinator]进入下述维护范围后，才采集设置、最近会话、系统凭据、IM 状态与文件。候选包使用[本次生成的迁移码加密][crypto]，解密复验清单后才替换输出文件。结束后按原运行意愿恢复服务。文件已发布但服务恢复失败时，仍返回迁移码，并单独报告恢复警告。导出不撤销业务资格。
2. **预检。** [解密入口][crypto]先检查容器格式和版本。[解包器][archive]检查清单版本、文件类型、路径、重复项、数量、大小与 SHA-256。迁移协调器还核对资产分组与必需条目。按主版本、次版本、补丁号比较，来源版本高于当前应用时拒绝导入。普通文件解到本机暂存区，运行凭据与 IM 凭据两个专用条目留在内存。[空间检查][disk]覆盖逐文件解包和目标设备现有资产的备份预算。
3. **确认。** 预检返回清单、当时的目标设备盘点和 `operationId`。用户确认后，[迁移协调器][coordinator]按原 ID 取出并消费暂存内容。原操作被新的成功预检替换、已被消费或桌面进程重启后，都需要重新预检。取消确认只关闭面板中的确认框。预检与提交之间不持续锁定目标数据，实际回滚点在提交时采集。

**盘点会重新开放对话吗？** 独立盘点和两种预检都由[服务主管][supervisor]独占服务启停并检查迁移日志。已就绪时沿用原 Bridge。若此前停收超时或服务尚未就绪，先确认旧进程树停止，再临时启动管理实例，读取完毕就停止。旧服务还没停下时不能启动替代实例，也不能借重试盘点恢复接单。

## 哪些写入必须在采集前停止？

导出、提交替换与中断恢复共用[维护准入][gate]。先核对桌面写入者，已有设置、凭据、最近会话等写入未结束时拒绝进入。取得服务启停许可后，依次确认 Voice 和 Bridge 停止，再独占数据根的 `.maintenance/data.lock`。独占失败时不开始替换。独立 CLI 等[普通写入者][py:data_access]持共享锁并检查未决日志。[Bridge 装配前][py:bridge_access]另取 `bridge.lock`，同一数据根只能有一个参与该协议的 Bridge。旧进程若不遵守该协议，不能单凭锁推断它已停写。

[管理实例][py:build_migration_runtime]只开放受控的迁移与生命周期接口，不接普通对话、不连 IM、不启动调度或主动工作。独立盘点无需取得替换权限。涉及本机工作记录、凭据替换和索引重建时，[生命周期令牌本身不足以授权][py:test_service_token_alone_does_not_authorize_replacement]，还需确认本次数据根独占许可仍有效。服务停机和恢复条件见[桌面运行态][desktop]。

## 替换从哪一步开始，什么时候算完成？

```mermaid
flowchart TD
    Confirm["按原操作确认"] --> Stop["阻止新写入，停服并确认独占"]
    Stop --> Snapshot["核对暂存内容、原账本、附件与凭据"]
    Snapshot --> Backup["验证本机备份，保存受保护的前后快照"]
    Backup --> Move["applying · 逐项移动文件，替换设置、最近会话和凭据"]
    Move --> Verify["管理实例重建索引并替换 IM，停机并核实结果"]
    Verify --> Commit["committing · 处理本机旧工作"]
    Commit --> Done["停止管理实例，复核后写 completed"]
    Done --> Result["保存结果并重启，原窗口不能继续写入"]
    Move -->|失败且可核实| Undo["rollingBack · 逆序恢复原数据"]
    Verify -->|提交前失败且可核实| Undo
    Undo --> RolledBack["复核后写 rolledBack"]
```

[本机回滚备份][backup]使用单独生成的加密码，由 [Windows DPAPI][dpapi]按当前用户保护。验证成功后轮换为 `migration-backups/latest`。手动恢复最近备份也走上述提交路径，先解出待恢复内容，再把本次替换前的状态保存为新的最近备份。新的备份一旦轮换，即使随后的导入失败，旧备份也可能已经被替代。

[事务日志][journal]位于用户数据根的 `migration/<操作 ID>/journal.json`。本机 v2 日志绑定操作、备份摘要和经 DPAPI 保护的前后快照，记录每步移动的意图与进度。迁移包格式独立于日志版本。[提交与恢复][transaction]以写入 `committing` 为分界，之后旧投递资格可能已撤销，只能继续完成提交。写入 `completed` 后，结果提示丢失不会撤销此次替换。

## 导入中断后，怎样避免重复覆盖？

| 现场 | 处理依据 |
| --- | --- |
| v1 或 v2 已有 `completed` 或 `rolledBack` | [启动扫描][journal]只收尾，不重新覆盖数据。只有暂存内容不代表已开始替换。没有日志却留下移走的原件时，阻止普通启动并保留现场。 |
| v2 正在应用或回滚 | [启动恢复][startup]核对当前数据根、原操作、快照与备份。[文件轮换器][swap]比对原位、暂存和旧目录，识别移动已完成但日志尚未确认的情况。按已触及的步骤逆序恢复。发现额外写入或无法确认停机时保留现场。 |
| v2 已进入提交 | 复查替换后的文件、设置、凭据及 IM 状态，按[同一操作和截止时刻][py:LocalWork.retire]继续处理原账本。已核实的结果保留，未确认的操作不能从新会话取得重做资格。 |
| v1 未记终态 | 旧版可能已回滚并重新产生写入，不能直接用最近备份覆盖。[本机恢复入口][recovery]保留原现场。能核对单笔旧事务、当前数据和备份时，才可由用户明确选择恢复。 |
| 日志损坏、多笔未决、备份不符或无法确认结果 | 阻止普通服务及新替换操作，保护现场和备份。修复阻碍后可以重新核对，不推测应使用哪一份数据。 |

[本机数据恢复页][recovery-ui]仅在异常时出现在现有聊天窗口，可在普通 Bridge 不可用时读取原因、备份信息并请求重查。手动恢复使用一次性确认，操作、现场或备份已变化时拒绝旧确认。明确选择恢复旧版备份后，先解包验证，并为替换前现场单独创建、验证备份。此次救援失败且回滚后仍保留原待核对状态，成功后另存旧现场，不按普通终态清掉。

## 哪些回归能验证恢复边界？

- [资产清单测试][inventory]对照正式附件与草稿、临时提示音。[解包测试][archive]核对路径限制和两个凭据条目不写入暂存目录。
- [目录替换测试][swap]覆盖后续目录失败、Windows 文件占用、撤销冲突、保留内置模型以及回滚后新增会话文件仍被保留。[日志测试][journal]对照中间阶段、两个终态与损坏日志。
- [服务主管测试][supervisor]检查启动与迁移的先后关系。[管理实例与停机重试][lifecycle-tests]对照原服务就绪和上次排空超时两种盘点路径。另验[维护锁与旧日志][lease-tests]、[管理实例禁用普通工作][py:test_migration_only_never_assembles_or_starts_production_workers]和[恢复页面迟到回包与重复操作][recovery-tests]。
- [内部路由认证][py:test_migration_routes_require_owner_token]、[IM 凭据往返][py:test_im_credentials_round_trip_without_logging_secret]和[暂存失败保留旧凭据][py:test_replace_all_keeps_original_when_staging_fails]分别验证各自的交接点。

[panel]: ../../../frontend/src/pages/settings/data-migration/DataMigrationPanel.tsx
[coordinator]: ../../../frontend/src-tauri/src/data_migration/coordinator.rs
[packaging]: packaging.md
[inventory]: ../../../frontend/src-tauri/src/data_migration/inventory.rs
[session-assets]: ../../../frontend/src-tauri/src/data_migration/session_assets.rs
[session-storage]: session-persistence.md
[py:validate_session_management]: ../../../agent/src/agent/sessions/management/validation.py
[session-transfer]: ../../../agent/tests/test_session_management_transfer.py
[swap]: ../../../frontend/src-tauri/src/data_migration/asset_swap.rs
[retention]: ../../../frontend/src-tauri/src/data_migration/attachment_retention.rs
[attachments]: attachments.md
[scheduling]: scheduling.md
[py:LocalWork.prepare]: ../../../agent_bridge/src/agent_bridge/migration_local/operation.py
[py:LocalWork.retire]: ../../../agent_bridge/src/agent_bridge/migration_local/operation.py
[py:retire]: ../../../agent_bridge/src/agent_bridge/migration_local/ledgers.py
[gate]: ../../../frontend/src-tauri/src/maintenance.rs
[py:bridge_access]: ../../../runtime_config/src/runtime_config/maintenance.py
[py:data_access]: ../../../runtime_config/src/runtime_config/maintenance.py
[py:test_service_token_alone_does_not_authorize_replacement]: ../../../agent_bridge/tests/test_migration.py
[transaction]: ../../../frontend/src-tauri/src/data_migration/transaction.rs
[recovery]: ../../../frontend/src-tauri/src/data_migration/recovery.rs
[recovery-ui]: ../../../frontend/src/pages/settings/data-migration/MigrationRecoveryBoundary.tsx
[lease-tests]: ../../../runtime_config/tests/test_runtime_config_maintenance.py
[recovery-tests]: ../../../frontend/src/pages/settings/data-migration/MigrationRecoveryBoundary.test.ts
[settings]: ../../../frontend/src-tauri/src/settings.rs
[ui]: ../../../frontend/src-tauri/src/ui_state.rs
[secrets]: ../../../frontend/src-tauri/src/runtime_config.rs
[connections]: ../../../frontend/src-tauri/src/model_connections.rs
[py:register_migration_routes]: ../../../agent_bridge/src/agent_bridge/migration.py
[py:IMRuntime.migration_replace_credentials]: ../../../agent_bridge/src/agent_bridge/protocols/im/runtime.py
[py:user_data_dir]: ../../../agent/src/agent/paths.py
[configuration]: configuration.md
[crypto]: ../../../frontend/src-tauri/src/data_migration/crypto.rs
[archive]: ../../../frontend/src-tauri/src/data_migration/archive.rs
[disk]: ../../../frontend/src-tauri/src/data_migration/disk.rs
[backup]: ../../../frontend/src-tauri/src/data_migration/backup.rs
[dpapi]: ../../../frontend/src-tauri/src/data_migration/dpapi.rs
[journal]: ../../../frontend/src-tauri/src/data_migration/journal.rs
[startup]: ../../../frontend/src-tauri/src/lib.rs
[supervisor]: ../../../frontend/src-tauri/src/runtime_services/supervisor.rs
[lifecycle-tests]: ../../../frontend/src-tauri/src/runtime_services/supervisor/lifecycle_tests.rs
[py:build_migration_runtime]: ../../../agent_bridge/src/agent_bridge/assembly.py
[py:test_migration_only_never_assembles_or_starts_production_workers]: ../../../agent_bridge/tests/test_migration.py
[desktop]: desktop-runtime.md
[py:test_migration_routes_require_owner_token]: ../../../agent_bridge/tests/test_migration.py
[py:test_im_credentials_round_trip_without_logging_secret]: ../../../agent_bridge/tests/test_migration.py
[py:test_replace_all_keeps_original_when_staging_fails]: ../../../agent_bridge/tests/test_migration.py
[pet]: pet.md
[im]: im.md
