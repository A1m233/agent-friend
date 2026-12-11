# 192 · 实施进度

## 状态

实现已落在 `feature/192-session-message-delivery-consistency`。基线为 `f4b07a71`。Windows 专项验证使用临时会话、真实 JSONL 和 SQLite、假 QQ 与记录请求的假模型。

## 会话与投递验证

| 验收项 | 已验证的行为 | 回归用例 |
| --- | --- | --- |
| AC-01、AC-03 | 假 QQ 第一次发送时从另一存储实例读到相同 ID、正文和来源。立即回复后，真实模型请求包含主动来源说明、主动内容和后续用户输入。桌面分页重读保留相同顺序。 | `test_immediate_qq_reply_sees_persisted_share`、`test_outbox_cannot_send_a_message_missing_from_the_session` |
| AC-02 | 生成中和冷加载时收件完成，用户回复沿用原运行。工具等待批准期间可以依次收到用户消息、主动分享和用户接话。批准后工具只执行一次，结果仍与原调用配对。 | `test_immediate_qq_reply_sees_persisted_share`、`test_approval_wait_receives_without_retiring_the_original_proposal` |
| AC-04、AC-05 | 按 10 秒间隔推进虚拟时钟，共续期预热 66 分钟，然后直接投递，预算 3 秒。另在冷会话、就绪预热及索引待重建状态验证 5 秒预算。发送期间挂起假 QQ，同绑定下一条消息仍可先落盘。 | `test_real_receipt_takes_over_a_continuously_renewed_preparation`、`test_receipt_with_long_history_and_cold_index`、`test_slow_im_does_not_block_next_receipt` |
| AC-06、AC-07 | JSONL 已写而回执未更新时，重启能找回同一事实。覆盖过期、暂停、归档、改绑和离线，旧版已发或发送未知的记录只补会话。 | `test_session_delivery.py`、`test_delivery_recovery.py`、`test_session_delivery_service.py` |
| AC-08 | 已核对普通接话、主动分享、内心活动首条问候、独立的定时通知路由、压缩边界与分页。桌面状态测试覆盖了输出中的会话，以及无 run ID 的旧助手消息。 | `test_context_checkpoints.py`、`test_human_input.py`、`sessionSync.test.ts`、`sessionProjection.test.ts` |

### 本机耗时

以下为同一批 Windows 专项测试的单次观测。每个会话预置 256 对合成历史消息。计时从投递提交开始，到本地会话收件回执确认结束。

| 会话状态 | 已有业务索引 | 需要重建业务索引 |
| --- | ---: | ---: |
| 冷会话 | 152 ms | 239 ms |
| 预热就绪 | 104 ms | 208 ms |

另三次即时接话测试中，从提交到本地确认分别用时 384 ms（预热）、109 ms（生成中）、81 ms（冷加载中）。冷加载测试在收到用户接话之前一直挂起原加载。记录指标为 `delivery_received`，执行采纳检查点为 `delivery_applied`，平台耗时由 `delivery_im_attempt` 单独记录。这些数字仅描述本机合成夹具。

### 模型输入

用户于 2026-12-11 确认[候选输入](./artifacts/context/candidate.json)及其[逐字差异](./artifacts/context/changes.diff)。通过正式会话写入入口保存主动内容后，离线重新捕获的完整 ModelRequest 与候选逐字一致。可用 `capture.py --verify` 复核；[基线](./artifacts/context/baseline.json)同样使用合成文本。

### 门禁与产品验收

- Windows 专项测试 105 项通过。前端 207 个测试文件、1,791 项测试、静态检查和生产构建通过。
- Windows Rust 测试和 release check 通过。默认临时目录触发既有私有状态路径校验，复验使用本次检查专属的临时目录。
- Windows 后端最终复验通过 lint、类型检查和全量 pytest，共 5,935 项通过、15 项跳过。检查子进程使用有足够空间的临时盘，移除了 HTTPX 无法解析的重复代理例外 `::1/128`，保留 `::1`。
- 已从 12 月 7 日历史报告提取 C17-09 和 C27-06 的原始回放观测，随测试保存原件摘要，干净检出可以执行原有断言。Windows 安装回执测试曾在主干和本分支遇到打包宿主重定向 Roaming 写入。改用受保护的用户目录构造测试根后，用真实句柄验证回执可原子替换，并验证被固定的根目录拒绝重命名。该修正仅涉及测试。
- 用户于 2026-12-12 要求在阻塞解除后合入主干并推送。验收依据为以上 Windows 检查、专项和离线模型输入核对。未运行真实桌面、真实 QQ 或真实模型；关于跨日措辞的历史观察见[证据索引](./evidence-index.md)。
