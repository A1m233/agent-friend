# Windows 数据迁移与中断恢复

## 换电脑、恢复备份和覆盖升级分别会改什么？

[数据与迁移面板][panel]提供两条恢复路径。换电脑使用旧设备导出的 `.agentfriend-transfer` 文件和单独保管的 12 词迁移码。本机使用最近一次替换前的回滚备份。两者都先预检，再由用户确认**整体替换受管数据**。即使来源没有某类资产，提交时也会移走目标设备该类原有数据。

[桌面迁移命令][coordinator]只支持 Windows，其他平台的导出、预检和提交返回 `migration_platform_unsupported`。应用版本的覆盖升级由[安装与升级流程][packaging]负责。判断某次操作能恢复什么，要看它实际生成的迁移清单或本机备份。

## 哪些内容会一起迁入？

| 资产 | 采集、替换和例外 |
| --- | --- |
| 会话、记忆、人格、附件 | [文件清单][inventory]收集会话目录、记忆目录、人格及内部状态。附件只收集 `blobs` 和 `metadata`，跳过草稿、服务商缓存等。替换时轮换整个附件目录，回滚备份也采用同一采集范围。记忆向量索引文件跳过，恢复后由 Bridge 重建。 |
| 桌宠、提示音和命令行历史 | 收集用户模型、通知提示音和 `.cli_history`。目录遍历排除 `.lock`、`.tmp` 和 `.part` 临时项。[文件替换][swap]保留目的设备的 `avatar-models/builtin`，逐项轮换其余模型内容。文件已迁入还需通过[桌宠的模型扫描与验证][pet]才可选用。 |
| 持久设置和最近会话 | [桌面设置][settings]取当前结构化快照。[界面延续信息][ui]只取最近会话 ID 与可选创建时间。恢复时找不到同 ID 的 JSONL 文件就清空两项。这一步只检查文件名，后续使用仍须核实原会话身份。窗口位置和桌宠朝向不随这份快照迁移。 |
| 系统凭据 | [运行凭据快照][secrets]逐项读取固定登记表中的正式 keyring 条目，导入时清除校验绑定并替换整组，包中缺失的登记项会从目的设备正式条目中删除。环境变量、旧文件和仅存在于兼容位置的值不在快照内。[自定义连接][connections]的地址、目录和凭据版本随设置迁移，动态命名的密钥在登记表以外，换机后须单独核对可用性。 |
| IM 绑定 | [Bridge 内部迁移路由][py:register_migration_routes]核验服务生命周期令牌，按对象导出凭据和路由状态。[IM 恢复][py:IMRuntime.migration_replace_credentials]在包中带状态时替换状态，整体写入本机凭据，保持此前的启停状态。仅管理模式下不会连接平台。[账号在线和绑定会话][im]需要分别核对。 |

[用户数据根][py:user_data_dir]下还有待办、定时任务、通知、会话请求与投递数据库、用户技能、命令工作区等独立目录。这些目录不参与[清单采集][inventory]或[目录轮换][swap]。恢复会话文件后，无法据此认定关联记录也来自源设备。核对凭据来源和设置生效范围见[配置专题][configuration]。

面板里的会话文件数和记忆文件数来自清单。[Bridge 盘点][py:register_migration_routes]另查正常及归档会话、人格改动和 IM 绑定。语义记忆与情节记忆各最多读取一条，用于判断有无内容，不能作为完整条数对账。

## 迁移包生成和导入预检各证明了什么？

1. **导出。** [迁移协调器][coordinator]先取设置、最近会话、系统凭据及 IM 快照。原 Bridge 未就绪时临时启动仅管理模式读取 IM。随后依次停止 Voice 和 Bridge，再采集文件。候选包使用[本次生成的迁移码加密][crypto]，解密复验清单后才替换输出文件。命令还会按先前的就绪状态恢复服务。若在文件发布后恢复服务失败，命令仍可能报错，只有目标文件不能证明用户已经拿到迁移码。
2. **预检。** [解密入口][crypto]先检查容器格式和版本。[解包器][archive]检查清单版本、文件类型、路径、重复项、数量、大小与 SHA-256。迁移协调器还核对资产分组与必需条目。按主版本、次版本、补丁号比较，来源版本高于当前应用时拒绝导入。普通文件解到本机暂存区，运行凭据与 IM 凭据两个专用条目留在内存。[空间检查][disk]覆盖逐文件解包和目标设备现有资产的备份预算。
3. **确认。** 预检返回清单、当时的目标设备盘点和 `operationId`。用户确认后，[迁移协调器][coordinator]按原 ID 取出并消费暂存内容。原操作被新的成功预检替换、已被消费或桌面进程重启后，都需要重新预检。取消确认只关闭面板中的确认框。预检与提交之间不持续锁定目标数据，实际回滚点在提交时采集。

**盘点会重新开放对话吗？** 独立盘点和两种预检都由[服务主管][supervisor]独占服务启停并检查迁移日志。已就绪时沿用原 Bridge。若此前停收超时或服务尚未就绪，先确认旧进程树停止，再临时启动管理实例，读取完毕就停止。旧服务还没停下时不能启动替代实例，也不能借重试盘点恢复接单。

## 替换从哪一步开始，什么时候算完成？

```mermaid
flowchart TD
    Confirm["按原操作确认"] --> Snapshot["取当前设置及凭据快照"]
    Snapshot --> Stop["依次停止 Voice 和 Bridge"]
    Stop --> Backup["创建并验证本机回滚备份"]
    Backup --> Move["写 filesSwapping 再轮换资产"]
    Move --> Apply["写 settingsApplied 再替换设置、最近会话及系统凭据"]
    Apply --> Start["写 servicesStarting 再启动仅管理模式的 Bridge"]
    Start --> Finalize["重建记忆索引并替换 IM 凭据及状态"]
    Finalize --> Close["写 credentialsApplied，停止管理实例"]
    Close --> Done["写 completed"]
    Done --> Result["按原启停状态恢复服务、保存结果并安排应用重启"]
```

[本机回滚备份][backup]使用单独生成的加密码，由 [Windows DPAPI][dpapi]按当前用户保护。验证成功后轮换为 `migration-backups/latest`。手动恢复最近备份也走上述提交路径，先解出待恢复内容，再把本次替换前的状态保存为新的最近备份。新的备份一旦轮换，即使随后的导入失败，旧备份也可能已经被替代。

[事务日志][journal]位于用户数据根的 `migration/<操作 ID>/journal.json`。阶段名标明恢复分支，有些阶段在实际动作之前就写入。只有 `completed` 表明导入已经提交。此后恢复服务或结果记录失败会记警告，缺少结果提示不代表导入被撤销。

## 导入中断后，怎样避免重复覆盖？

| 现场 | 处理依据 |
| --- | --- |
| 进程仍在，文件轮换中途失败 | [文件轮换器][swap]在内存中逐项记录成功的移动，按逆序撤销，目标已有内容时拒绝覆盖。撤销完成后写 `rolledBack`。 |
| 设置或后续服务操作失败 | [提交与回滚][coordinator]恢复已触及的设置、界面状态和凭据。已进入启动阶段时，先停 Bridge，再恢复原文件和设置。通过管理实例重建记忆索引并恢复原 IM，停掉管理实例后才写 `rolledBack`。停服失败时不继续更换文件。回滚失败保留非终态供重启核对。 |
| 重启发现 `completed` 或 `rolledBack` | [启动扫描][journal]只清理该操作残留，不重新覆盖此后写入的数据。没有日志的暂存目录也不代表已经开始替换。 |
| 重启发现唯一一项未完成事务 | [启动恢复][startup]在运行环境校验后进入 `recover_incomplete_transaction`。从最近备份重新解包并核对，停止服务，换回原资产、设置与凭据。重建记忆索引、恢复 IM 并停止管理实例后写 `rolledBack`，再进入常规启动路径。 |
| 日志不可读、版本或阶段未知、多项未完成，或恢复失败 | 启动报告 `migration_recovery_required`，阻止普通服务启动。未收尾时也拒绝新导出、提交新导入和删除最近备份。仅凭面板提示无法确定原数据已恢复。 |

**旧日志可能缺少撤销标记。** 旧版 v1 日志若在实际撤销后遗漏了 `rolledBack`，仅靠现有阶段无法区分撤销后又产生的新写入和真正未完成的替换。恢复仍会按未完成事务解释，后续写入可能被旧备份覆盖。

**管理实例限制的是 Agent 工作。** [迁移专用装配][py:build_migration_runtime]只准备盘点、索引和 IM 存储。[管理实例][py:test_migration_only_never_assembles_or_starts_production_workers]只开放受令牌保护的迁移与生命周期接口，不接收普通对话，不启动 IM 长连接、定时调度或主动任务。迁移持有的启停互斥也约束部分桌宠资源和提示音操作，但没有覆盖所有独立桌面写入，不能据此假定多个存储在同一时刻停止变化。另见[桌面运行态][desktop]。

## 哪些回归能验证恢复边界？

- [资产清单测试][inventory]对照正式附件与草稿、临时提示音。[解包测试][archive]核对路径限制和两个凭据条目不写入暂存目录。
- [目录替换测试][swap]覆盖后续目录失败、Windows 文件占用、撤销冲突、保留内置模型以及回滚后新增会话文件仍被保留。[日志测试][journal]对照中间阶段、两个终态与损坏日志。
- [服务主管测试][supervisor]检查启动与迁移的先后关系。[管理实例与停机重试][lifecycle-tests]对照原服务就绪和上次排空超时两种盘点路径。
- [内部路由认证][py:test_migration_routes_require_owner_token]、[IM 凭据往返][py:test_im_credentials_round_trip_without_logging_secret]和[暂存失败保留旧凭据][py:test_replace_all_keeps_original_when_staging_fails]分别验证各自的交接点。

[panel]: ../../../frontend/src/pages/settings/data-migration/DataMigrationPanel.tsx
[coordinator]: ../../../frontend/src-tauri/src/data_migration/coordinator.rs
[packaging]: packaging.md
[inventory]: ../../../frontend/src-tauri/src/data_migration/inventory.rs
[swap]: ../../../frontend/src-tauri/src/data_migration/asset_swap.rs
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
