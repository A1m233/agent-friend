// 015 · push channel SSE subscriber（Rust 侧）。
//
// 持有 `agent_bridge` `/push/subscribe` 的长 SSE 连接：完整 agent_turn 透传给
// bubble/pet，session/run 变化与桌面对话 run_event 增量只透传给 chat。
//
// 详见 015 design §3 / §4。
//
// 只订阅主管确认的普通实例。切换服务时撤销旧连接和正在等待的重试。
use crate::runtime_services::{RuntimeServicePhase, RuntimeServiceSnapshot};
use futures_util::StreamExt;
use serde::{Deserialize, Serialize};
use std::time::{Duration, SystemTime, UNIX_EPOCH};
use tauri::{AppHandle, Emitter};
use tokio::sync::watch;

/// 与 `agent_bridge/src/agent_bridge/push/protocol.py` 的 `PushEnvelope` schema 对齐。
///
/// - `kind`：`"user_turn"` / `"agent_turn"` / `"heartbeat"`；订阅端 `kinds=agent_turn`
///   下绝大多数为 `agent_turn`，heartbeat 在本模块内部丢弃、不上抛 webview。
/// - `events`：序列化后的 `ConversationEvent` 列表，原样透传给 TS 侧 policy 消费。
#[derive(Clone, Debug, Serialize, Deserialize)]
pub struct PushEnvelope {
    pub kind: String,
    pub session_id: String,
    pub seq: u64,
    pub source_kind: Option<String>,
    #[serde(default)]
    pub presentation: Option<String>,
    pub events: Vec<serde_json::Value>,
    #[serde(default)]
    pub run_id: Option<String>,
    #[serde(default)]
    pub runtime_instance_id: Option<String>,
    #[serde(default)]
    pub run_event_seq: Option<u64>,
    #[serde(default)]
    pub outcome: Option<String>,
    #[serde(default)]
    pub reason_code: String,
    #[serde(default)]
    pub revision: Option<u64>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub watermark: Option<String>,
    #[serde(default)]
    pub change_kind: Option<String>,
    #[serde(default)]
    pub origin: Option<String>,
    #[serde(default)]
    pub channel: Option<String>,
    #[serde(default)]
    pub run: Option<RunSnapshot>,
    #[serde(default)]
    pub filesystem_approval: Option<serde_json::Value>,
    #[serde(default)]
    pub approval: Option<serde_json::Value>,
    #[serde(default)]
    pub command_process: Option<serde_json::Value>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub sandbox_capability: Option<serde_json::Value>,
    #[serde(default)]
    pub notification: Option<serde_json::Value>,
    #[serde(default)]
    pub notification_sound: bool,
}

#[derive(Clone, Debug, Serialize, Deserialize)]
pub struct RunSnapshot {
    pub run_id: String,
    pub session_id: String,
    pub status: String,
    pub outcome: Option<String>,
    pub reason_code: String,
    pub channel: Option<String>,
    pub origin: Option<String>,
    pub control_scope: Option<String>,
    pub created_at: String,
    pub started_at: Option<String>,
    pub finished_at: Option<String>,
    pub version: u64,
    // Public run fields (input_accepted, source_run_id, counters, etc.) must
    // survive forwarding even if this shell does not consume them directly.
    #[serde(flatten)]
    pub details: serde_json::Map<String, serde_json::Value>,
    #[serde(default)]
    pub runtime_instance_id: Option<String>,
}

const RECONNECT_INITIAL_DELAY: Duration = Duration::from_millis(400);
const RECONNECT_MAX_DELAY: Duration = Duration::from_secs(8);

#[derive(Debug)]
struct ReconnectBackoff {
    next: Duration,
}

impl ReconnectBackoff {
    fn new() -> Self {
        Self {
            next: RECONNECT_INITIAL_DELAY,
        }
    }

    fn take_delay(&mut self) -> Duration {
        let base = self.next;
        self.next = std::cmp::min(self.next.saturating_mul(2), RECONNECT_MAX_DELAY);
        jitter(base)
    }

    fn reset(&mut self) {
        self.next = RECONNECT_INITIAL_DELAY;
    }
}

fn jitter(base: Duration) -> Duration {
    let nanos = SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|value| value.subsec_nanos() as u64)
        .unwrap_or(0);
    let spread_ms = std::cmp::max(1, base.as_millis() as u64 / 5);
    base.saturating_add(Duration::from_millis(nanos % spread_ms))
}

fn ready_id(snapshot: &RuntimeServiceSnapshot) -> Option<&str> {
    if snapshot.phase == RuntimeServicePhase::Ready {
        snapshot.instance_id.as_deref().filter(|id| !id.is_empty())
    } else {
        None
    }
}

fn for_instance(mut env: PushEnvelope, expected: &str) -> Option<PushEnvelope> {
    let run_id = env
        .run
        .as_ref()
        .and_then(|run| run.runtime_instance_id.as_deref());
    if [env.runtime_instance_id.as_deref(), run_id]
        .into_iter()
        .flatten()
        .any(|id| !id.is_empty() && id != expected)
    {
        return None;
    }
    env.runtime_instance_id = Some(expected.to_owned());
    Some(env)
}

fn directory_hint(env: &PushEnvelope) -> Option<serde_json::Value> {
    let watermark = env.watermark.as_deref().filter(|value| !value.is_empty())?;
    Some(serde_json::json!({
        "runtime_instance_id": env.runtime_instance_id.as_deref()?,
        "watermark": watermark,
    }))
}

type ServiceUpdates = watch::Receiver<RuntimeServiceSnapshot>;

async fn until_replaced(mut updates: ServiceUpdates, owner: &str) {
    while ready_id(&updates.borrow_and_update()) == Some(owner) {
        if updates.changed().await.is_err() {
            return;
        }
    }
}

pub fn spawn_push_subscriber(app: &AppHandle, bridge_base_url: String, updates: ServiceUpdates) {
    let handle = app.clone();
    tauri::async_runtime::spawn(async move {
        run_reconnecting(handle, bridge_base_url, updates).await;
    });
}

async fn run_reconnecting(app: AppHandle, base_url: String, mut updates: ServiceUpdates) {
    let url = format!(
        "{}/push/subscribe?kinds=agent_turn,run_event,session_changed,session_directory_changed,run_changed,filesystem_approval_changed,approval_changed,command_process_changed,sandbox_capability_changed,notification_changed,scheduled_tasks_changed,app_update_requested",
        base_url.trim_end_matches('/')
    );
    let client = reqwest::Client::new();
    let mut backoff = ReconnectBackoff::new();
    loop {
        let active = ready_id(&updates.borrow_and_update()).map(str::to_owned);
        let Some(owner) = active else {
            if updates.changed().await.is_err() {
                break;
            }
            continue;
        };
        tokio::select! {
            biased;
            _ = until_replaced(updates.clone(), &owner) => {
                if updates.has_changed().is_err() { break; }
                backoff.reset();
            },
            _ = async {
                match run_connection(&app, &client, &url, &owner, &updates, &mut backoff).await {
                    Ok(()) => log::warn!("push_subscriber stream ended; reconnecting"),
                    Err(error) => log::warn!("push_subscriber disconnected: {error}"),
                }
                tokio::time::sleep(backoff.take_delay()).await;
            } => {}
        }
    }
}

async fn run_connection(
    app: &AppHandle,
    client: &reqwest::Client,
    url: &str,
    owner: &str,
    updates: &ServiceUpdates,
    backoff: &mut ReconnectBackoff,
) -> Result<(), Box<dyn std::error::Error + Send + Sync>> {
    log::info!("push_subscriber 启动: {url}");

    let resp = client
        .get(url)
        .header("Accept", "text/event-stream")
        .send()
        .await?;
    let status = resp.status();
    if !status.is_success() {
        return Err(format!("push subscribe failed: HTTP {status}").into());
    }
    if resp
        .headers()
        .get("X-Bridge-Instance-Id")
        .and_then(|h| h.to_str().ok())
        != Some(owner)
        || ready_id(&updates.borrow()) != Some(owner)
    {
        return Err("push subscriber instance changed".into());
    }
    backoff.reset();
    // Requests can predate this subscription or arrive during reconnect.
    crate::app_updates::services::requested(app);
    let identity = serde_json::json!({"runtimeInstanceId":owner});
    if let Err(error) = app.emit_to("bubble", "notification://push-reconnected", &identity) {
        log::warn!("emit_to(bubble, reconnected) failed: {error}");
    }
    if let Err(error) = app.emit_to("chat", "session://push-reconnected", &identity) {
        log::warn!("emit_to(chat, reconnected) failed: {error}");
    }

    let mut stream = resp.bytes_stream();
    let mut buf: Vec<u8> = Vec::new();

    while let Some(chunk) = stream.next().await {
        let chunk = chunk?;
        buf.extend_from_slice(&chunk);
        while let Some((idx, sep_len)) = find_frame_sep(&buf) {
            let drained: Vec<u8> = buf.drain(..idx + sep_len).collect();
            let frame = &drained[..idx];
            if ready_id(&updates.borrow()) != Some(owner) {
                return Ok(());
            }
            match parse_envelope_frame(frame).and_then(|env| for_instance(env, owner)) {
                Some(env) if env.kind == "heartbeat" => {
                    log::trace!("push heartbeat seq={}", env.seq);
                }
                Some(env) if env.kind == "app_update_requested" => {
                    // The signal is neither a command nor a WebView event.
                    crate::app_updates::services::requested(app);
                }
                Some(env) if env.kind == "notification_changed" => {
                    crate::notification_sound::handle_push(app, &env);
                    if let Err(error) = app.emit_to("bubble", "notification://changed", env) {
                        log::warn!("emit_to(bubble, notification changed) failed: {error}");
                    }
                }
                Some(env) if env.kind == "scheduled_tasks_changed" => {
                    if let Err(error) = app.emit_to("chat", "scheduled-tasks://changed", env) {
                        log::warn!("emit_to(chat, scheduled tasks changed) failed: {error}");
                    }
                }
                Some(env) if env.kind == "session_directory_changed" => {
                    // The chat workspace hosts all directory consumers, including settings.
                    if let Some(hint) = directory_hint(&env) {
                        if let Err(e) = app.emit_to("chat", "session://directory-changed", hint) {
                            log::warn!("emit_to(chat, session directory changed) failed: {e}");
                        }
                    }
                }
                Some(env) if env.kind == "session_changed" => {
                    if let Err(e) = app.emit_to("chat", "session://changed", env) {
                        log::warn!("emit_to(chat, session changed) failed: {e}");
                    }
                }
                Some(env) if env.kind == "run_changed" => {
                    if let Err(e) = app.emit_to("chat", "session://run-changed", env) {
                        log::warn!("emit_to(chat, run changed) failed: {e}");
                    }
                }
                Some(env) if env.kind == "run_event" => {
                    if let Err(e) = app.emit_to("chat", "session://run-event", env) {
                        log::warn!("emit_to(chat, run event) failed: {e}");
                    }
                }
                Some(env) if env.kind == "filesystem_approval_changed" => {
                    if let Err(e) = app.emit_to("chat", "session://filesystem-approval", env) {
                        log::warn!("emit_to(chat, filesystem approval) failed: {e}");
                    }
                }
                Some(env)
                    if env.kind == "approval_changed"
                        || env.kind == "command_process_changed"
                        || env.kind == "sandbox_capability_changed" =>
                {
                    if let Err(e) = app.emit_to("chat", "session://command-runtime", &env) {
                        log::warn!("emit command runtime event failed: {e}");
                    }
                }
                Some(env) => {
                    log::debug!(
                        "push envelope: kind={} seq={} source_kind={:?} events={}",
                        env.kind,
                        env.seq,
                        env.source_kind,
                        env.events.len(),
                    );
                    if let Err(e) = app.emit_to("bubble", "agent://push", env.clone()) {
                        log::warn!("emit_to(bubble) failed: {e}");
                    }
                    // 17b · 桌宠状态机 + lip-sync 也消费 envelope（18 design §3.1 / §4.1）
                    if let Err(e) = app.emit_to("pet", "agent://push", env) {
                        log::warn!("emit_to(pet) failed: {e}");
                    }
                }
                None => {
                    // 非 data 帧（如服务器仅发 ":heartbeat" comment）或解码失败 —— 静默跳过下一帧
                    log::trace!("skip non-data frame: {} bytes", frame.len());
                }
            }
        }
    }
    // stream 自然结束（服务端关闭）；正常退出 task
    log::info!("push_subscriber stream 结束");
    Ok(())
}

/// SSE 按空行（`\n\n`，兼容 `\r\n\r\n`）分帧，返回 `(分隔符起始索引, 分隔符长度)`。
///
/// 同时存在时选靠前的（与 frontend/src/services/stream.ts findFrameSep 行为对齐）。
fn find_frame_sep(buf: &[u8]) -> Option<(usize, usize)> {
    let crlf = find_subsequence(buf, b"\r\n\r\n");
    let lf = find_subsequence(buf, b"\n\n");
    match (crlf, lf) {
        (Some(c), Some(l)) if c < l => Some((c, 4)),
        (Some(c), None) => Some((c, 4)),
        (_, Some(l)) => Some((l, 2)),
        _ => None,
    }
}

fn find_subsequence(haystack: &[u8], needle: &[u8]) -> Option<usize> {
    haystack.windows(needle.len()).position(|w| w == needle)
}

/// 取一帧里所有 `data:` 行拼成 JSON 解析；非数据帧 / 解码失败返回 None。
///
/// SSE 帧形如：
/// ```text
/// event: push
/// data: {"kind":"agent_turn", ...}
/// ```
fn parse_envelope_frame(frame: &[u8]) -> Option<PushEnvelope> {
    let text = std::str::from_utf8(frame).ok()?;
    let json: String = text
        .lines()
        .filter_map(|line| line.strip_prefix("data:"))
        .map(|s| s.strip_prefix(' ').unwrap_or(s))
        .collect::<Vec<_>>()
        .join("\n");
    if json.is_empty() {
        return None;
    }
    serde_json::from_str(&json).ok()
}

#[cfg(test)]
mod tests {
    use super::*;

    // ----- find_frame_sep -----

    #[test]
    fn frame_sep_lf_only() {
        let buf = b"event: push\ndata: {}\n\nnext";
        let (idx, len) = find_frame_sep(buf).unwrap();
        assert_eq!(len, 2);
        assert_eq!(&buf[idx..idx + len], b"\n\n");
    }

    #[test]
    fn frame_sep_crlf_only() {
        let buf = b"event: push\r\ndata: {}\r\n\r\nnext";
        let (idx, len) = find_frame_sep(buf).unwrap();
        assert_eq!(len, 4);
        assert_eq!(&buf[idx..idx + len], b"\r\n\r\n");
    }

    #[test]
    fn frame_sep_both_picks_earlier() {
        // 先 \r\n\r\n 再 \n\n —— 取靠前的 CRLF
        let buf = b"a\r\n\r\nb\n\nc";
        let (idx, len) = find_frame_sep(buf).unwrap();
        assert_eq!(idx, 1);
        assert_eq!(len, 4);
    }

    #[test]
    fn frame_sep_neither() {
        assert!(find_frame_sep(b"event: push\ndata: {}").is_none());
        assert!(find_frame_sep(b"").is_none());
    }

    // ----- parse_envelope_frame -----

    #[test]
    fn parse_envelope_basic() {
        let frame = br#"event: push
data: {"kind":"agent_turn","session_id":"s1","seq":3,"source_kind":"cron:bedtime","events":[]}"#;
        let env = parse_envelope_frame(frame).unwrap();
        assert_eq!(env.kind, "agent_turn");
        assert_eq!(env.session_id, "s1");
        assert_eq!(env.seq, 3);
        assert_eq!(env.source_kind, Some("cron:bedtime".to_string()));
        assert!(env.events.is_empty());
    }

    #[test]
    fn update_wakeup_is_bound_to_the_connected_instance() {
        let frame = br#"data: {"kind":"app_update_requested","session_id":"","seq":1,"runtime_instance_id":"current","events":[]}"#;
        let env = parse_envelope_frame(frame).unwrap();
        assert!(for_instance(env.clone(), "old").is_none());
        let current = for_instance(env, "current").unwrap();
        assert_eq!(current.kind, "app_update_requested");
        assert!(current.events.is_empty());
    }

    #[test]
    fn parse_envelope_heartbeat_with_null_source_kind() {
        let frame = br#"event: push
data: {"kind":"heartbeat","session_id":"","seq":0,"source_kind":null,"events":[]}"#;
        let env = parse_envelope_frame(frame).unwrap();
        assert_eq!(env.kind, "heartbeat");
        assert!(env.source_kind.is_none());
    }

    #[test]
    fn parse_envelope_multiline_data_concat() {
        // SSE 协议允许同帧内多条 data: 行；parse_envelope_frame 应按 \n 拼接成完整 JSON
        let frame = b"data: {\"kind\":\"agent_turn\",\"session_id\":\"s1\",\ndata: \"seq\":7,\"source_kind\":null,\"events\":[]}";
        let env = parse_envelope_frame(frame).unwrap();
        assert_eq!(env.kind, "agent_turn");
        assert_eq!(env.seq, 7);
    }

    #[test]
    fn parse_envelope_with_event_header_line() {
        // 014 实际格式："event: push\ndata: {...}"——event: 行被 filter_map 自然丢掉
        let frame = b"event: push\ndata: {\"kind\":\"agent_turn\",\"session_id\":\"s2\",\"seq\":99,\"source_kind\":null,\"events\":[]}";
        let env = parse_envelope_frame(frame).unwrap();
        assert_eq!(env.session_id, "s2");
        assert_eq!(env.seq, 99);
    }

    #[test]
    fn parse_envelope_empty_frame_returns_none() {
        assert!(parse_envelope_frame(b"").is_none());
        assert!(parse_envelope_frame(b"event: push\n").is_none()); // 只有 event:、无 data:
        assert!(parse_envelope_frame(b": comment-only\n").is_none()); // SSE comment
    }

    #[test]
    fn parse_envelope_invalid_json_returns_none() {
        let frame = b"data: not json";
        assert!(parse_envelope_frame(frame).is_none());
    }

    #[test]
    fn parse_envelope_events_passthrough() {
        // events 字段含任意 dict —— 透传给 TS 侧；用普通 raw string + as_bytes() 兼容 UTF-8 内容
        let frame_str = r#"data: {"kind":"agent_turn","session_id":"s1","seq":1,"source_kind":"cron:bedtime","events":[{"type":"assistant_message","payload":{"content":"晚安"}}]}"#;
        let env = parse_envelope_frame(frame_str.as_bytes()).unwrap();
        assert_eq!(env.events.len(), 1);
        let ev = &env.events[0];
        assert_eq!(
            ev.get("type").and_then(|v| v.as_str()),
            Some("assistant_message")
        );
        // UTF-8 内容也能 round-trip
        let content = ev
            .get("payload")
            .and_then(|p| p.get("content"))
            .and_then(|v| v.as_str());
        assert_eq!(content, Some("晚安"));
    }

    // ----- PushEnvelope serde round-trip -----

    #[test]
    fn envelope_round_trip() {
        let original = PushEnvelope {
            kind: "agent_turn".into(),
            session_id: "s1".into(),
            seq: 42,
            source_kind: Some("idle_reflection".into()),
            presentation: Some("ambient".into()),
            events: vec![serde_json::json!({"type": "memory_observation"})],
            run_id: Some("r1".into()),
            runtime_instance_id: Some("bridge-1".into()),
            run_event_seq: Some(3),
            outcome: Some("completed".into()),
            reason_code: String::new(),
            revision: None,
            watermark: None,
            change_kind: None,
            origin: None,
            channel: None,
            run: None,
            filesystem_approval: None,
            approval: None,
            command_process: None,
            sandbox_capability: None,
            notification: None,
            notification_sound: false,
        };
        let json = serde_json::to_string(&original).unwrap();
        let parsed: PushEnvelope = serde_json::from_str(&json).unwrap();
        assert_eq!(parsed.kind, original.kind);
        assert_eq!(parsed.session_id, original.session_id);
        assert_eq!(parsed.seq, original.seq);
        assert_eq!(parsed.source_kind, original.source_kind);
        assert_eq!(parsed.presentation, original.presentation);
        assert_eq!(parsed.run_id, original.run_id);
        assert_eq!(parsed.runtime_instance_id, original.runtime_instance_id);
        assert_eq!(parsed.run_event_seq, original.run_event_seq);
        assert_eq!(parsed.outcome, original.outcome);
        assert_eq!(parsed.events.len(), 1);
    }

    #[test]
    fn run_forwarding_keeps_ownership_and_rejects_old_instances() {
        let frame = br#"data: {"kind":"run_changed","session_id":"s1","seq":3,"events":[],"run":{"run_id":"r","session_id":"s1","status":"running","reason_code":"","created_at":"now","version":5,"runtime_instance_id":"one","input_accepted":true,"source_run_id":"old","total_tool_calls":3}}"#;
        let env = parse_envelope_frame(frame).unwrap();
        assert!(for_instance(env.clone(), "two").is_none());
        let out = serde_json::to_value(for_instance(env, "one").unwrap()).unwrap();
        assert_eq!(out["runtime_instance_id"], "one");
        assert_eq!(out["run"]["input_accepted"], true);
        assert_eq!(out["run"]["source_run_id"], "old");
        assert_eq!(out["run"]["total_tool_calls"], 3);
        let stale = br#"data: {"kind":"notification_changed","runtime_instance_id":"old","session_id":"s1","seq":9,"events":[],"notification_sound":true}"#;
        assert!(for_instance(parse_envelope_frame(stale).unwrap(), "new").is_none());
    }

    #[test]
    fn parse_session_changed_envelope() {
        let frame = br#"data: {"kind":"session_changed","session_id":"s1","seq":4,"source_kind":null,"events":[],"revision":9,"change_kind":"content","origin":"openai","channel":"voice"}"#;
        let env = parse_envelope_frame(frame).unwrap();
        assert_eq!(env.kind, "session_changed");
        assert_eq!(env.revision, Some(9));
        assert_eq!(env.origin.as_deref(), Some("openai"));
        assert_eq!(env.channel.as_deref(), Some("voice"));
        assert!(directory_hint(&env).is_none());
        assert!(serde_json::to_value(env)
            .unwrap()
            .get("watermark")
            .is_none());
    }

    #[test]
    fn directory_hint_is_bound_to_instance_and_contains_only_progress() {
        let frame = br#"data: {"kind":"session_directory_changed","session_id":"","seq":5,"events":[],"runtime_instance_id":"one","watermark":"epoch:97"}"#;
        let env = parse_envelope_frame(frame).unwrap();
        assert!(for_instance(env.clone(), "two").is_none());
        let mut checked = for_instance(env, "one").unwrap();
        assert_eq!(
            directory_hint(&checked).unwrap(),
            serde_json::json!({"runtime_instance_id":"one","watermark":"epoch:97"})
        );
        checked.watermark = Some(String::new());
        assert!(directory_hint(&checked).is_none());
    }

    #[test]
    fn parse_run_changed_envelope() {
        let frame = br#"data: {"kind":"run_changed","session_id":"s1","seq":5,"source_kind":null,"events":[],"run":{"run_id":"r1","session_id":"s1","status":"running","outcome":null,"reason_code":"","channel":"text","origin":"ag_ui","control_scope":"desktop_text","created_at":"2026-07-25T00:00:00+00:00","started_at":"2026-07-25T00:00:01+00:00","finished_at":null,"version":2}}"#;
        let env = parse_envelope_frame(frame).unwrap();
        assert_eq!(env.kind, "run_changed");
        let run = env.run.unwrap();
        assert_eq!(run.run_id, "r1");
        assert_eq!(run.status, "running");
        assert_eq!(run.version, 2);
    }

    #[test]
    fn parse_run_event_envelope() {
        let frame = br#"data: {"kind":"run_event","session_id":"s1","seq":6,"source_kind":"social_auth_completed","presentation":"conversation","events":[{"type":"text_delta","text":"streaming"}],"run_id":"r1","runtime_instance_id":"bridge-1","run_event_seq":7}"#;
        let env = parse_envelope_frame(frame).unwrap();
        assert_eq!(env.kind, "run_event");
        assert_eq!(env.run_id.as_deref(), Some("r1"));
        assert_eq!(env.runtime_instance_id.as_deref(), Some("bridge-1"));
        assert_eq!(env.run_event_seq, Some(7));
        assert_eq!(env.presentation.as_deref(), Some("conversation"));
        assert_eq!(env.events.len(), 1);
    }

    #[test]
    fn command_runtime_payloads_survive_serde_round_trip() {
        let approval_frame = br#"data: {"kind":"approval_changed","session_id":"s1","seq":7,"source_kind":null,"events":[],"run_id":"r1","approval":{"request_id":"cmdreq-1","kind":"command","tool_call_id":"tool-1","status":"pending"}}"#;
        let approval = parse_envelope_frame(approval_frame).unwrap();
        assert_eq!(approval.kind, "approval_changed");
        assert_eq!(
            approval
                .approval
                .as_ref()
                .and_then(|value| value.get("request_id"))
                .and_then(|value| value.as_str()),
            Some("cmdreq-1")
        );

        let process_frame = br#"data: {"kind":"command_process_changed","session_id":"s1","seq":8,"source_kind":null,"events":[],"run_id":"r1","command_process":{"process_id":"proc-1","tool_call_id":"tool-1","status":"running"}}"#;
        let process = parse_envelope_frame(process_frame).unwrap();
        assert_eq!(process.kind, "command_process_changed");
        assert_eq!(
            process
                .command_process
                .as_ref()
                .and_then(|value| value.get("process_id"))
                .and_then(|value| value.as_str()),
            Some("proc-1")
        );
    }

    #[test]
    fn reconnect_backoff_is_capped_and_resettable() {
        let mut backoff = ReconnectBackoff::new();
        for _ in 0..20 {
            let delay = backoff.take_delay();
            assert!(delay >= RECONNECT_INITIAL_DELAY);
            assert!(delay < RECONNECT_MAX_DELAY + RECONNECT_MAX_DELAY / 5);
        }
        backoff.reset();
        assert_eq!(backoff.next, RECONNECT_INITIAL_DELAY);
    }
}
