# 受管 Python 准备轻量化与维护解耦 - 证据索引

## 用途与范围

- 归属：[requirement.md](./requirement.md)。记录已发生的受管 Python 准备超时、源码机制和官方执行器对照；后续补充基线、候选及验收证据。
- 不记录完整用户会话、命令参数、账号配置、凭据或游戏业务内容。
- 最近对账：2026-12-03。实现、源码门禁、冻结验证和真实桌面聊天/准备/拒绝回归完成。隔离桌面的实际 Python 子进程及其它平台原生验证存在下述环境缺口；在告知缺口后，用户要求合入主干并推送，完整验证仍未完成。

## 事故与基线判断

1. 事故中的两个 Python 命令均明确未启动，原因是首轮环境准备等待超时。相同 run 后续调用复用了第一次不可用快照；这条机制有运行时与对应源码支持。
2. 当前共享准备在返回前同步完成完整性检查、健康检查及维护。维护会遍历共享缓存和历史会话目录；当前会话准备又等待共享准备结束。这是可直接检查的耦合关系。
3. 健康检查耗时在维护前记录，因此诊断中的准备耗时桶不能表示整条准备关键路径；仅有 ready 健康状态也不能证明会话已可使用。
4. 昨日成功运行和今日失败运行的产品构建一致，但与启动的时间距离不同。这个差异支持调查启动准备路径，不证明具体某个子步骤是本次超时原因。
5. 官方公开命令执行链按 shell、路径、环境变量与权限启动程序，未在核对链中发现 AF 式 Python 会话准备及历史环境 GC 前置要求。此结论限定公开 CLI/app-server/执行器，不推断闭源 Desktop 的 Python 部署实现。

## 证据账本

| ID | 日期 | 问题或主张 | 类型 | 关键锚点 | 摘要 | 置信度 | 状态 |
|---|---|---|---|---|---|---|---|
| E-001 | 2026-12-02 | 当次 Python 命令是否执行 | runtime-observed | 正式 0.4.3，source `aa6e1ad6b4df956eef21a907d80f7eaa4cbca9cb`，2026-12-02 19:12～19:18 +08:00 | pre-turn 等待约 30009 ms；19:15、19:16 的 Python 结果均为 `managed_environment_prepare_timeout`、正文 `executed=false`、`process_status=not_started`；模型收到相同错误。 | confirmed | active |
| E-002 | 2026-12-02 | 同一 run 为什么不能恢复 | code-supported + runtime-observed | 事故版本 `agent/src/agent/execution_environment/manager.py` 的 `prepare_before_turn`、`snapshot_before_run`、`snapshot_for_tool`；`command_runtime/tools.py` 的环境解析 | pending 结果绑定 run 后被持续复用；两个失败工具的处理时间为约 16/156 ms，不能解释成两次新的 30 秒准备等待。 | confirmed | active |
| E-003 | 2026-12-02 | 当前准备关键路径 | code-supported | 事故版本 `execution_environment/python.py` 的 `prepare_global`、`_validate_packaged_manifest`、`gc`、`_tree_usage`；manager 的 `_prepare_session` | 文件哈希与健康检查后，同步维护再返回全局 future；会话环境在它完成后才能继续。 | confirmed | active |
| E-004 | 2026-12-02 | 健康状态与耗时是否包含维护 | code-supported | `python.py` 中先构造 `ProviderHealth`、设置 `_global_health`，再调用 `gc` | `prepare_duration_seconds` 不包含之后的 GC；全局健康 ready 不等于当前会话准备完成。 | confirmed | active |
| E-005 | 2026-12-02 | 昨日正常与今日失败的区别 | runtime-observed | 同一正式构建；2026-12-01 与 2026-12-02 对应日志窗口 | 12-01 09:52 启动，14:00 任务 pre-turn 约 470 ms，20:57 约 0.359 ms；12-02 19:12 启动，19:13 pre-turn 等满 30 秒。 | confirmed（时序事实） | active |
| E-006 | 2026-12-02 | 当天是否重建当前 Python 环境 | filesystem-observed | 当前 provider identity 前缀 `28b9fb6d346c1199` 的会话环境 manifest | 观察时该环境创建信息为 2026-10-07；当前共有 43 个会话目录。没有本次重建的证据，目录规模本身不能证明 GC 实耗。 | strongly-supported | active |
| E-007 | 2026-12-02 | Codex 普通命令是否依赖同类准备 | code-supported，官方外部源码 | `openai/codex@ba4148faafaa9868d6b0fa74b570ec97ad0869c4`；下方源码索引 | 核对 shell 命令解析、执行器准备和 spawn；安装路径发现有进程内缓存，Windows 沙箱准备针对权限/账号。所查链无 AF 式 Python overlay 和历史环境清理门槛。 | confirmed（核对链范围） | active |
| E-008 | 2026-12-02 | 本需求的用户范围与回归要求 | user-confirmed | 本需求确认对话 | 用户确认解耦，并要求回归重启后进入即可对话、新开会话等实际入口；不将该确认解释为已完成测试。 | confirmed | active |
| E-009 | 2026-12-02 | 是否已有跨层校验去重凭据 | code-supported | 基线 `scripts/package/install_contract.py` 的 payload inventory；Tauri `install_contract.rs`、`runtime_services/supervisor.rs`；`runtime_config/build_identity.py` | 正式包启动在 Bridge 前校验 payload，包括受管 Python。当前只向 child 传入路径与构建身份，没有足以证明后续文件新鲜度的校验交接契约；不能仅凭 buildId 跳过 Python 校验。 | confirmed（当前接线） | active |
| E-010 | 2026-12-02 | 现有环境机制测试基线 | deterministic baseline | 产品代码 `b511b6cef82c4d0dff06e1d638d9ac240edbb801`；Windows，Python 3.12.6；下方精确命令 | 39 passed，57.16 s；3 个第三方 jieba 转义语法 warning。现有测试包含旧的整轮固定超时契约，此结果不证明解耦目标已实现。 | confirmed（限定测试集） | active |
| E-011 | 2026-12-02 | 新会话是否仍存在重准备 | isolated source pilot | 0.4.3 受管 payload + 本需求源码探针，临时数据目录 | 新私有环境准备约 7.8～11 s，其中重复安装基础 wheel 约 6～9 s。这是独立复测，不是历史事故具体耗时归因；支持将产品基础依赖在打包时预装、普通命令直接使用只读基底。 | observed（单机探针） | active |
| E-012 | 2026-12-02 | 跨实例校验是否复用 | isolated source pilot | Windows；0.4.3 payload 2322 文件、151575374 字节；候选 provider | 最新一次无缓存准备 3.540 s，重建 provider 后准备 1.156 s，其中 2322 文件命中、0 个 SHA 内容重读，Python/uv 探测约 375 ms。期间其它验证并行，不能作严格倍数比较，也不是桌面冷启动验收。 | observed（单点、源码执行） | active |
| E-013 | 2026-12-02 | 新布局在两个独立进程间能否复用，首次命令多快 | isolated process pilot | 新 payload `b5595dc5be6dc5bed9145fa49249e74391a04fc4bae215ea3c9b538c0e401c8d`；6904 文件、290661022 字节；下方原始证据 | 第二进程必要准备 2.768 s，6904 命中、0 哈希；就绪后新会话 prepare+resolve 1.538 ms、Popen 3.203 ms、子进程退出 96.142 ms。并发检查期间首次无缓存准备 84.321 s；保留该慢样本，不承诺首次安装零等待。 | observed（单样本、非桌面） | active |
| E-014 | 2026-12-02 | 延迟、取消与并发恢复是否符合契约 | deterministic candidate | Windows；最终 provider/manager/command/baseline 专项；Bridge 独立专项 | 环境与命令 76 passed；Bridge 2 passed。卡住校验或维护时，旧/新前台同时进入假模型，切回旧会话的第二条消息及启动前到期任务均落盘，零会话环境创建；超时/取消不执行包操作，原 run 可在准备完成后重试。 | confirmed（机制） | active |
| E-015 | 2026-12-02 | 能否安全并行执行真实桌面回归 | runtime-observed + code-supported | 正式桌面 owner PID 17616；`desktop_instance.rs:79–98`、`:157`、`:539`；`scripts/dev/runtime_guard.py:148–159` | debug/production 共用实例域，正在运行正式版时标准开发入口拒绝启动；仅更换端口、DATA_DIR 或 env-only 不构成独立桌面身份。未停止正式版，未声称完成 AC-9。 | confirmed（本机限制） | active |
| E-016 | 2026-12-02 | 前端/Rust 及真实预装能力 | deterministic candidate | Windows 标准 check 与 execution-environment smoke 入口 | 前端 1686 tests + lint/TS/build 通过；Rust 383 passed、3 ignored + release check。离线 smoke 验证 readonly base 的 PDF/Office 读写与当前会话 wheel 隔离；不是 frozen doctor。 | confirmed（对应入口） | active |
| E-017 | 2026-12-03 | 完整门禁及最终 delta | deterministic candidate | 集成主干 `f134a8a2` + 当前 189 overlay；Windows | 后端 full stage：5212 passed、7 skipped，mypy 1024 文件；执行期间最后的 run 绑定、Bridge 并发和 doctor 增量另以 76/2/83 项专项及最终 lint 验证。集成树 frontend full stage：1688 passed、203 文件 + build。Rust 输入未变，复用 E-016。既有第三方 warning/退出清理 warning 未改变 exit 0。 | confirmed（列明输入边界） | active |
| E-018 | 2026-12-03 | 正式工具与真实 Windows 沙箱能否使用只读 base | source capability smoke | `runtime_entry.py` SHA-256 `22e2e8a02f7ffdeea60c20d6a6576b3867076b7aec6d65e44e028b34c608ebd3`；Codex 0.147.0 | windowsRestrictedToken 下 ExecCommandTool 经过审批，以产品 `base/python.exe` 导入 pypdf 并写入会话工作目录；revision 0，无可写 runtime 根，输出/退出成功。先显式预热必要校验；不是完整启动时延或 frozen 结果。 | confirmed（实际执行链） | active |
| E-019 | 2026-12-03 | 桌面阻塞后的授权范围 | user-confirmed | 用户选择“构建隔离测试包（推荐）” | 准许额外构建并运行独立数据、设置、端口的桌面候选，本地假模型，不覆盖正式版。按标准 installer-smoke profile 执行，测试完成前仍不标 AC-9 通过。 | confirmed | active |
| E-020 | 2026-12-03 | 只做 provider 重启是否遗漏实际 ACL 链 | native counterexample | [修复前结果](./evidence/windows-acl-before.jsonl)、[输入](./evidence/windows-acl-before-inputs.json) | 无 grant 的新进程 0/6904 重读/复用；两次新进程重复授予相同 RX 后，各 6879/25。python.exe 字节哈希未变，NTFS ChangeTime/USN 改变。E-013 的限定实测仍成立，但不能单独推出实际命令后的重启已验收。 | confirmed | fixed by E-021 |
| E-021 | 2026-12-03 | 幂等读权限是否保住真实命令后的缓存 | native regression + deterministic tests | [最终结果](./evidence/windows-acl-final-governed.jsonl)、[输入指纹](./evidence/windows-acl-final-inputs.json)；ACL 源码 `b3c89747146a313baeb4432a1f3ad0c15230a84e28e4ef85d5926cfaabf1cbdd` | 两个新进程正常准备读权限均 6904 命中；windowsRestrictedToken 中实际 ExecCommandTool 运行产品 Python/pypdf 后，下一独立进程仍 6904 命中、0 重读、0 指纹变化，校验 1500 ms。ACL 18 单测通过；最终关联门禁 469 passed、1 skipped，完整 lint/typecheck 通过。 | confirmed（对应场景） | active |
| E-022 | 2026-12-03 | 新隔离桌面能否自动初始化另一份沙箱身份 | official source-supported | `openai/codex@be6e8eac029b183056b7e4402879f15d2c85f61b`（AF 固定 0.147.0） | 完整 setup 使用机器级固定账户名，存在账户时重设密码并仅向当前 home 写新凭据，不能为本次测试安全地初始化第二份 home。测试禁止重设生产共享账号；隔离桌面中的实际状态需安装后核实。 | confirmed（实现边界） | active |
| E-023 | 2026-12-03 | 最终冻结候选 | frozen runtime observed | [冻结报告副本](./evidence/windows-frozen-runtime.json)；build `20261202T164803Z-f134a8a2e595-2232dad4` | 标准 installer-smoke-build exit 0；doctor、Bridge、Voice passed。真实受限沙箱 Python/pypdf、只读基底、私有 wheel 隔离通过。安装包 450672967 字节，三路 SHA 均为 `2900eff0ecd79d8b414603cdb25e3c1e069005962bec81f6e12175b680991885`；不可分发。 | confirmed | active |
| E-024 | 2026-12-03 | 实际桌面重启、对话与首次 Python 准备 | desktop DOM/interaction + persisted product evidence | [桌面原始概要](./evidence/windows-desktop.json)，SHA `ed1f0528773a69012a2e9370440e36bbc74d401e075a2cb39541ee2f9af63152`；[旧会话截图](./evidence/windows-old-chat.png) | 旧/新/切回可见且持久化回复分别 1506/1506/1374 ms。首装回复比 Python 校验完成早 2375 ms；重启 6904 命中、0 重读、校验 1953 ms。两次首次 Python 环境 ready、revision 0、准备 lt_100ms，进入真实逐次审批。 | confirmed（下述边界） | active |
| E-025 | 2026-12-03 | 桌面执行边界与清理 | product status + explicit rejection | E-024 的 sandbox、cases、cleanup；隔离进程 50376 → 52548 | 实测 setup_required，未初始化账户或借用生产身份。两次审批明确拒绝，结果未启动、零命令进程；不把准备成功算作实际执行。正常关闭并清理本次隔离安装、数据、设置、日志、注册信息。 | confirmed | active |

## 源码与版本索引

- 历史运行版本：`aa6e1ad6b4df956eef21a907d80f7eaa4cbca9cb`，正式安装 build `20261130T153326Z-aa6e1ad6b4df-3bcf62aa`，0.4.3。
- 需求分支基线：`b511b6cef82c4d0dff06e1d638d9ac240edbb801`。调查时对 manager、Python provider、command tools 三个文件进行了换行归一化后的内容比较：安装版文件、历史源码与此基线内容一致。不能将此等价核对改写成事故实际运行于当前基线。
- 官方 Codex 固定提交：`ba4148faafaa9868d6b0fa74b570ec97ad0869c4`。
  - [shell 命令解析](https://github.com/openai/codex/blob/ba4148faafaa9868d6b0fa74b570ec97ad0869c4/codex-rs/core/src/tools/handlers/unified_exec.rs#L157-L183)。
  - [执行器准备与启动](https://github.com/openai/codex/blob/ba4148faafaa9868d6b0fa74b570ec97ad0869c4/codex-rs/exec-server/src/local_process.rs#L381-L444)。
  - [安装布局发现缓存](https://github.com/openai/codex/blob/ba4148faafaa9868d6b0fa74b570ec97ad0869c4/codex-rs/install-context/src/lib.rs#L120-L139)。
  - [Windows 路径继承](https://github.com/openai/codex/blob/ba4148faafaa9868d6b0fa74b570ec97ad0869c4/codex-rs/windows-sandbox-rs/src/env.rs#L35-L45)。
  - [Windows 就绪与设置入口](https://github.com/openai/codex/blob/ba4148faafaa9868d6b0fa74b570ec97ad0869c4/codex-rs/app-server/src/request_processors/windows_sandbox_processor.rs#L32-L87)。

## 未决问题

| 问题 | 当前不能确定的内容 | 最有区分力的下一项证据 |
|---|---|---|
| 首次超时具体发生在哪一步 | 校验、探测、维护、排队或会话准备各自耗时没有逐阶段现场记录 | 在确定性延迟场景与同口径运行中记录分阶段耗时；不事后猜测现场原因 |
| 初次无缓存的耗时分布 | 现场单次观测从数秒到 84 秒，未建立受控百分位指标 | 已保留每次上下文及分阶段数据，不能给出所有冷启动零等待承诺 |
| 完整桌面 Python 执行 | 实际隔离 profile 缺少沙箱身份；现有机器级账户不能安全另行初始化 | 需要独立 Windows 实例；本机未发现已就绪的 Windows Sandbox/虚拟机，不启用系统特性来绕过缺口 |
| macOS/Linux 原生生命周期 | 只有 Windows 原生运行结果与 Linux 静态类型检查 | 在对应主机运行相同环境/命令/Bridge 专项，验证启动、取消、清理；本次不外推 |

## 决策影响

- E-001～E-004 支持将普通对话、当前 Python 可用性与历史维护解耦，并修正暂态失败的恢复边界；不支持直接删除完整性保护。
- E-005～E-006 要求覆盖冷启动、旧环境与历史环境规模，但不将“冷启动”或“43 个目录”直接写成已确认的首次超时根因。
- E-007 只提供职责拆分的参考。具体实现须匹配产品自带 Python 和会话隔离约束。
- E-008 已转化为需求 AC；技术方案、测试结果和用户验收分别记录，不相互替代。
- E-009 排除了仅凭壳传入的 buildId 跳过校验；已确认方案采用绑定清单、根与 provider 身份的认证缓存，逐文件核对可靠变化指纹后复用，异常时重新读取内容。不引入跨进程安装器凭据协议。
- E-011 推动基础依赖从每会话首次准备移至打包阶段；只读基底与私有依赖变更分开，后续需使用新版候选 payload 验证完整首次命令链路。

## 现有测试基线

在新需求分支、生产代码未修改的状态执行：

```powershell
.\scripts\test\run.ps1 agent/tests/test_execution_environment.py agent/tests/test_managed_command_environment.py -q
```

结果为 39 passed（57.16 秒）；使用 fake provider、本机 Python 和隔离临时环境，未调用真实 LLM。首次运行安装了工作树开发依赖，依赖准备耗时不计入上述 pytest 测试时间。该基线执行没有启动桌面端或游戏任务；候选结果另列 E-013 及后续项目。

## 独立进程计时的边界

[原始结果](./evidence/windows-process-observations.json) 与 [探针正文快照](./evidence/windows-process-probe.py.txt) 保留两个先后退出、PID 不同的 Python 宿主进程；两者共享最初为空的临时 data root。每条目标 Python 命令都启动真实子进程，输出为 `42`，未走模型或真实游戏。它是 provider 的进程重启验证，不是 OS 重启、Tauri 或 Windows sandbox 端到端计时。

- 被测 provider 源码 SHA-256 为 `9454dd994b1d15cbae325d7c3455a569fcae11325bb3670e203dc1658d490a52`，validation 为 `cffc22242f349feadb4d00f8f9a5a46e96a182aca7e3ee05249211549927aae9`；之后修正了已绑定 run 的环境切换边界及 Linux 静态类型分支，未用这些旧时长冒充最终桌面测量。
- payload identity 文件 SHA-256 为 `d8e03e43d617b3afe08123ae68d3fa26456e58a5217a59944b958271248d5576`；payload identity 见 E-013。
- 第二进程从父进程启动宿主到首条命令 Popen/退出分别为 15.227/15.313 s，包含约 12.45 s 的宿主启动和模块加载。不能把 1.538 ms 的会话准备时间称为整个应用即刻可用。
- 首次无缓存完整校验在本次并发检查现场耗时 82.718 s，连同探测等必要准备为 84.321 s；另一轮同进程重建 provider 探针的无缓存准备为 9.695 s。这不是受控性能对比，未确认差异来自磁盘、系统扫描或其他哪一项。
- 正常缓存命中避免了所有 payload 内容哈希，仍需逐文件变化指纹及轻量探测约 2.768 s。首次无缓存、损坏和身份变化必须重新验证，可能超过单次工具等待预算；暂态恢复测试覆盖后续同 run 续接，但不保证零延迟。

## 实际权限操作后的重启复验

E-020 将 Windows 读取授权纳入了同一序列，发现单纯重建 provider 没有覆盖的失效原因。E-021 按最终源码执行冷校验、两个独立进程的读权限准备、真实命令工具/审批/沙箱执行，再启动独立进程核对回执。每一步均使用开发 payload 和临时验证目录，不修改生产安装；真实命令借助已有兼容的沙箱身份，不重新初始化账户。

首次真实工具组在测试夹具的 10 秒审批等待处超时，未取得该次命令结果；原因未确认。未修改源码或该时限的重复运行完成全部断言。保留这一失败，不将成功复验表述为从未超时，也不归因于硬件争用。

完整验证已通过的未受影响测试被复用。权限修正后再次运行标准后端入口的完整 lint/typecheck，以及受影响的全部 command、execution_environment、sandbox、Windows 读取权限、Python 基底、Bridge 聊天专项和 package 用例，共 469 passed、1 skipped。前端与 Rust 的代码、配置、依赖输入没有因该修正改变。

隔离桌面沙箱边界依据固定版本官方源码：[机器级账户与密码更新](https://github.com/openai/codex/blob/be6e8eac029b183056b7e4402879f15d2c85f61b/codex-rs/windows-sandbox-rs/src/bin/setup_main/win/sandbox_users.rs#L70-L132)、[凭据写入当前 home](https://github.com/openai/codex/blob/be6e8eac029b183056b7e4402879f15d2c85f61b/codex-rs/windows-sandbox-rs/src/bin/setup_main/win/sandbox_users.rs#L405-L452)。这限制的是额外隔离桌面的完整沙箱初始化，不否定 E-021 已有兼容身份上的真实执行证据。

## 最终包与桌面证据绑定

- 调用工作树基于 `f134a8a2e5951b49e41c871cb8b4b8962e814f5b` + 本需求未提交变更，冻结前 source tree SHA 为 `9d55e921b7b1f8e05aa97b3c1f114e5640295f4c3dad2e6284b4b6af0f0d1ae8`。构建期间临时应用 Guide 后的实际 source tree 为 `d0fbfbcfe32af6a959e9d9bf4192ad265b8704f7237a99af3dc550fc58efc687`，package input 为 `9feaa536ccfbca9087019a643882698f0d06d09b4559869e0adcea53b3591b32`。
- Guide 为兼容 0.4.2 的已发布 immutable r134，commit `161a7362b5ad986f65bee2a4e6989357c3e5956d`，snapshot `c18c3cbd777ab99d3b6fe88083a981ef3f71eb8a869d39a6078f5015fd1ca314`。仅进入独立打包工作树，未在调用工作树留下 baseline overlay。
- 最终 build report 原文件 SHA 为 `6ea7234d5b4b29ef4cddac97119fcf861b0b472aa7eb934db91a37803bb010d4`；runtime inventory SHA 为 `70730316e9de4507e329ca58dc1f398975409bd192d668a73b61bd1c5dca9a5e`。修复前 `516d3ec1` 的结果不计为最终通过。
- E-024 来自安装后的真实 Tauri WebView/CDP 交互及对应 Bridge 请求、run 终态和持久化事件，不是 Vite 页面；模型是本地确定性假服务，未调用真实 LLM。原始观察带有轮询/渲染开销，不代表模型服务的延迟分布。
- 首次安装 seed 回复于本地时间 `01:29:16.397` 可见，Python 文件校验于 `01:29:18.772` 完成；后续基底/uv 探测 `01:29:20.194` 完成。正常重启时旧会话于 `01:29:32.326` 发送，健康探测于 `01:29:32.595` 完成。普通对话没有 Python 前置等待。
- 重启启动到可观测编辑器可用约 10128 ms；这与发送后的 1506 ms、Python 会话准备小于 100 ms 是不同计时口径。Python 审批可见还包含模型、工具调度和 UI 开销，不能把小于 100 ms 说成发送到审批或整个应用的耗时。
- 两次桌面 Python 都明确拒绝，`executed=false`，不据此声称桌面子进程已经运行。真实执行在 E-021 和同一最终包 E-023 的 frozen doctor 中单列。
- 首次桌面试验的临时记录器遭遇 Windows 状态文件共享冲突，已修正记录器的原子发布重试，并从空隔离 profile 完整重跑；未为此修改产品源码。E-024 仅采用完整成功轮次，先前试验保留在外部临时材料中。
- Python 审批截图已人工复核，SHA 为 `53d61574dcb6266f593bc6a31791c59a1838691bd80af5305fe83026b112f0f2`；其中含本机路径，故不复制进仓库。脱敏概要和无主机路径的旧会话截图已入库。loopback 原始 trace SHA 为 `b4d6a76bd74b3bfde24e4a5dd1806cffd22f594f0dee6d2be006815c189b4f4c`，未记录完整 system prompt 或授权 header。
- 构建完成后仅继续维护本需求的验证记录、证据副本，并恢复 scripts README 原有的“不含 Office 渲染/公式重算”能力边界；这些不改变被验证的产品代码或资源。
- 清理收尾检查了临时控制器：假凭据只放入子进程的 `CUSTOM_LLM_<connection>_<revision>_API_KEY` 环境，不调用 keyring 写入。对首轮及最终连接的两条精确凭据名，用 `agent-friend-installer-smoke` 服务执行只读 status，均为 `configured=false, error=null`；未枚举或删除其它凭据。

## Artifact 映射与隐私

历史证据来自本机产品日志目录中的 `agent_bridge.log` / `.1`、对应会话 JSONL 的限定时间尾段、安装构建清单和目标环境 manifest。采集按具体会话、run 和上述时间窗口筛选，仅摘取准备时长、错误码、进程未启动状态和构建身份。

原始日志与会话文件包含其他用户数据，未复制到仓库、未宣称完成不可变归档；文件可能继续追加或轮转。公开记录仅保留上述脱敏事实、源码锚点与覆盖限制。后续新增候选回归使用隔离材料并单独保留证据身份，不覆盖历史观测。

## 对账记录

| 日期 | 范围 | 结果 |
|---|---|---|
| 2026-12-02 | 既有诊断、官方源码、需求确认和基线 | 需求范围一致；首次超时子步骤仍未知。39 项既有测试通过；未进行候选实现、真实 LLM 调用或本需求回归验收。 |
| 2026-12-03 | 最终源码、权限交互、冻结构建和桌面回归 | 实现及可执行验证完成；保留首次慢校验、两次测试夹具故障和准确的验证层级。AC-9 完整桌面子进程、其它平台原生验证、用户验收待完成，不标整个需求完成。 |
