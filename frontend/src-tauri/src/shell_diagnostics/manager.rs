use super::{
    journal::{FrozenJournal, ShellJournal},
    model::{
        now_rfc3339, RawShellEvent, ShellDiagnosticArtifact, ShellDiagnosticsExport,
        ShellJournalRecord, ShellSnapshot, SHELL_DIAGNOSTICS_SCHEMA_VERSION,
    },
    platform,
};
use std::{
    collections::BTreeMap,
    sync::{
        atomic::{AtomicBool, AtomicU64, Ordering},
        mpsc::{self, Receiver, SyncSender},
        Arc, Mutex,
    },
    thread::{self, JoinHandle},
    time::{Duration, Instant, SystemTime, UNIX_EPOCH},
};
use tauri::{AppHandle, Manager, Runtime, Window, WindowEvent};
use tokio::sync::oneshot;

const EVENT_QUEUE_CAPACITY: usize = 512;
const SETTLE_DELAY: Duration = Duration::from_millis(50);
const MAX_BATCH_LATENCY: Duration = Duration::from_millis(500);
const IDLE_CONTROL_POLL: Duration = Duration::from_millis(100);
const MAX_EVENTS_PER_RECORD: usize = 64;
const EXPORT_TIMEOUT: Duration = Duration::from_secs(3);
const SHUTDOWN_TIMEOUT: Duration = Duration::from_secs(2);

enum ControlMessage {
    Export(oneshot::Sender<FrozenExport>),
    Shutdown(mpsc::SyncSender<()>),
}

struct FrozenExport {
    current: ShellSnapshot,
    journal: Option<FrozenJournal>,
    journal_error: Option<String>,
}

pub(crate) struct ShellDiagnosticsManager {
    directory: std::path::PathBuf,
    event_tx: SyncSender<RawShellEvent>,
    event_rx: Mutex<Option<Receiver<RawShellEvent>>>,
    control_tx: mpsc::Sender<ControlMessage>,
    control_rx: Mutex<Option<Receiver<ControlMessage>>>,
    worker: Mutex<Option<JoinHandle<()>>>,
    observer: Mutex<Option<platform::ObserverHandle>>,
    dropped_events: Arc<AtomicU64>,
    started: AtomicBool,
}

impl ShellDiagnosticsManager {
    pub(crate) fn new(directory: std::path::PathBuf) -> Self {
        let (event_tx, event_rx) = mpsc::sync_channel(EVENT_QUEUE_CAPACITY);
        let (control_tx, control_rx) = mpsc::channel();
        Self {
            directory,
            event_tx,
            event_rx: Mutex::new(Some(event_rx)),
            control_tx,
            control_rx: Mutex::new(Some(control_rx)),
            worker: Mutex::new(None),
            observer: Mutex::new(None),
            dropped_events: Arc::new(AtomicU64::new(0)),
            started: AtomicBool::new(false),
        }
    }

    pub(crate) fn start(self: &Arc<Self>, app: &AppHandle) -> Result<(), String> {
        if !platform::SUPPORTED || self.started.swap(true, Ordering::SeqCst) {
            return Ok(());
        }

        if let Err(error) = self.start_worker(app) {
            self.started.store(false, Ordering::SeqCst);
            return Err(error);
        }

        let observer = platform::start_observer(self.event_tx.clone(), self.dropped_events.clone());
        let observer_error =
            match observer {
                Ok(observer) => {
                    *self.observer.lock().map_err(|_| {
                        "shell diagnostics observer state is poisoned".to_string()
                    })? = Some(observer);
                    None
                }
                Err(error) => Some(error),
            };
        self.record_event(RawShellEvent::lifecycle("startup"));
        if observer_error.is_some() {
            self.record_event(RawShellEvent::lifecycle("observer-start-failed"));
        }
        observer_error.map_or(Ok(()), Err)
    }

    fn start_worker(&self, app: &AppHandle) -> Result<(), String> {
        let event_rx = self
            .event_rx
            .lock()
            .map_err(|_| "shell diagnostics event receiver is poisoned".to_string())?
            .take()
            .ok_or_else(|| "shell diagnostics event receiver is unavailable".to_string())?;
        let control_rx = self
            .control_rx
            .lock()
            .map_err(|_| "shell diagnostics control receiver is poisoned".to_string())?
            .take()
            .ok_or_else(|| "shell diagnostics control receiver is unavailable".to_string())?;
        let directory = self.directory.clone();
        let dropped_events = self.dropped_events.clone();
        let app_windows = collect_app_window_labels(app);
        let mut worker_slot = self
            .worker
            .lock()
            .map_err(|_| "shell diagnostics worker state is poisoned".to_string())?;
        let worker = thread::Builder::new()
            .name("shell-diagnostics-writer".into())
            .spawn(move || {
                worker_loop(directory, event_rx, control_rx, dropped_events, app_windows)
            })
            .map_err(|error| format!("start shell diagnostics writer failed: {error}"))?;
        *worker_slot = Some(worker);
        Ok(())
    }

    pub(crate) fn record_tauri_window_event<R: Runtime>(
        &self,
        window: &Window<R>,
        event: &WindowEvent,
    ) {
        if !platform::SUPPORTED || !self.started.load(Ordering::Relaxed) {
            return;
        }
        let kind = match event {
            WindowEvent::Resized(_) => "resized",
            WindowEvent::Moved(_) => "moved",
            WindowEvent::CloseRequested { .. } => "close-requested",
            WindowEvent::Destroyed => "destroyed",
            WindowEvent::Focused(true) => "focused",
            WindowEvent::Focused(false) => "blurred",
            WindowEvent::ScaleFactorChanged { .. } => "scale-factor-changed",
            _ => return,
        };
        let hwnd = window_hwnd(window);
        self.record_event(RawShellEvent::tauri(kind, hwnd, window.label()));
    }

    pub(crate) async fn export_for_bundle(&self) -> ShellDiagnosticsExport {
        if !platform::SUPPORTED {
            return unsupported_export();
        }
        if !self.started.load(Ordering::Relaxed) {
            return ShellDiagnosticsExport {
                supported: true,
                artifacts: Vec::new(),
                failures: vec!["shell diagnostics manager was not started".into()],
            };
        }

        let (response_tx, response_rx) = oneshot::channel();
        if let Err(error) = self.control_tx.send(ControlMessage::Export(response_tx)) {
            return ShellDiagnosticsExport {
                supported: true,
                artifacts: Vec::new(),
                failures: vec![format!("request shell diagnostics export failed: {error}")],
            };
        }
        // Keep potentially expensive replay and verification off the event writer.
        let export = async {
            let frozen = response_rx.await.map_err(|e| e.to_string())?;
            tokio::task::spawn_blocking(move || build_export(frozen))
                .await
                .map_err(|e| e.to_string())
        };
        match tokio::time::timeout(EXPORT_TIMEOUT, export).await {
            Ok(Ok(export)) => export,
            Ok(Err(error)) => ShellDiagnosticsExport {
                supported: true,
                artifacts: Vec::new(),
                failures: vec![format!("shell diagnostics export was cancelled: {error}")],
            },
            Err(_) => ShellDiagnosticsExport {
                supported: true,
                artifacts: Vec::new(),
                failures: vec!["shell diagnostics export timed out".into()],
            },
        }
    }

    pub(crate) fn shutdown(&self) {
        if !platform::SUPPORTED || !self.started.swap(false, Ordering::SeqCst) {
            return;
        }
        if let Ok(mut observer) = self.observer.lock() {
            if let Some(observer) = observer.take() {
                observer.stop();
            }
        }
        let (done_tx, done_rx) = mpsc::sync_channel(1);
        let timed_out = self
            .control_tx
            .send(ControlMessage::Shutdown(done_tx))
            .is_ok()
            && matches!(
                done_rx.recv_timeout(SHUTDOWN_TIMEOUT),
                Err(mpsc::RecvTimeoutError::Timeout)
            );
        if let Ok(mut worker) = self.worker.lock() {
            if let Some(worker) = worker.take() {
                if timed_out {
                    log::warn!("shell diagnostics writer shutdown timed out; tail unknown");
                } else if worker.join().is_err() {
                    log::warn!("shell diagnostics writer thread panicked");
                }
            }
        }
    }

    fn record_event(&self, event: RawShellEvent) {
        if self.event_tx.try_send(event).is_err() {
            self.dropped_events.fetch_add(1, Ordering::Relaxed);
        }
    }
}

fn worker_loop(
    directory: std::path::PathBuf,
    event_rx: Receiver<RawShellEvent>,
    control_rx: Receiver<ControlMessage>,
    dropped_events: Arc<AtomicU64>,
    mut app_windows: BTreeMap<usize, String>,
) {
    let mut writer = JournalWriter::new(directory);
    let mut pending = PendingBatch::default();
    loop {
        while let Ok(control) = control_rx.try_recv() {
            pending.drain(&event_rx, &mut app_windows);
            let last = writer.flush(&mut pending, &app_windows, &dropped_events);
            match control {
                ControlMessage::Export(response_tx) => {
                    let current = last.unwrap_or_else(|| platform::capture_snapshot(&app_windows));
                    let _ = response_tx.send(writer.freeze(current));
                }
                ControlMessage::Shutdown(done_tx) => {
                    drop(writer);
                    let _ = done_tx.send(());
                    return;
                }
            }
        }

        let wait = if pending.events.is_empty() {
            IDLE_CONTROL_POLL
        } else {
            SETTLE_DELAY
        };
        match event_rx.recv_timeout(wait) {
            Ok(event) => {
                pending.push(event, &mut app_windows);
                if pending
                    .started
                    .is_some_and(|started| started.elapsed() >= MAX_BATCH_LATENCY)
                {
                    writer.flush(&mut pending, &app_windows, &dropped_events);
                }
            }
            Err(mpsc::RecvTimeoutError::Timeout) => {
                writer.flush(&mut pending, &app_windows, &dropped_events);
            }
            Err(mpsc::RecvTimeoutError::Disconnected) => {
                writer.flush(&mut pending, &app_windows, &dropped_events);
                return;
            }
        }
    }
}

#[derive(Default)]
struct PendingBatch {
    started: Option<Instant>,
    events: Vec<RawShellEvent>,
    truncated: u64,
}

impl PendingBatch {
    fn push(&mut self, event: RawShellEvent, app_windows: &mut BTreeMap<usize, String>) {
        update_app_window_labels(app_windows, &event);
        self.started.get_or_insert_with(Instant::now);
        if self.events.len() < MAX_EVENTS_PER_RECORD {
            self.events.push(event);
        } else {
            self.truncated = self.truncated.saturating_add(1);
        }
    }

    fn drain(&mut self, rx: &Receiver<RawShellEvent>, app_windows: &mut BTreeMap<usize, String>) {
        // Give export/exit a finite barrier even if the producer never stops.
        for event in rx.try_iter().take(EVENT_QUEUE_CAPACITY) {
            self.push(event, app_windows);
        }
    }
}

struct JournalWriter {
    directory: std::path::PathBuf,
    journal: Option<ShellJournal>,
    process_session_id: String,
    sequence: u64,
    retry_at: Option<Instant>,
    last_error: Option<String>,
    missing_batches: u64,
}

impl JournalWriter {
    fn new(directory: std::path::PathBuf) -> Self {
        let mut writer = Self {
            directory,
            journal: None,
            process_session_id: process_session_id(),
            sequence: 0,
            retry_at: None,
            last_error: None,
            missing_batches: 0,
        };
        if let Err(error) = writer.open() {
            writer.failed(error);
        }
        writer
    }

    fn open(&mut self) -> Result<(), String> {
        self.journal = Some(ShellJournal::open(self.directory.clone())?);
        Ok(())
    }

    fn failed(&mut self, error: String) {
        if self.last_error.as_ref() != Some(&error) {
            log::warn!("shell diagnostics journal unavailable: {error}");
        }
        self.last_error = Some(error);
        self.retry_at = Some(Instant::now() + Duration::from_secs(1));
    }

    fn flush(
        &mut self,
        pending: &mut PendingBatch,
        app_windows: &BTreeMap<usize, String>,
        dropped_events: &AtomicU64,
    ) -> Option<ShellSnapshot> {
        if pending.events.is_empty() {
            return None;
        }
        let snapshot = platform::capture_snapshot(app_windows);
        let batch = std::mem::take(pending);
        self.sequence = self.sequence.saturating_add(1);
        let record = ShellJournalRecord {
            schema_version: SHELL_DIAGNOSTICS_SCHEMA_VERSION,
            sequence: self.sequence,
            process_session_id: self.process_session_id.clone(),
            recorded_at: now_rfc3339(),
            events: batch.events,
            truncated_event_count: batch.truncated,
            dropped_event_count: dropped_events.swap(0, Ordering::Relaxed),
            snapshot: snapshot.clone(),
        };
        self.write(&record);
        Some(snapshot)
    }

    fn write(&mut self, record: &ShellJournalRecord) {
        if self
            .retry_at
            .is_some_and(|deadline| Instant::now() < deadline)
        {
            self.missing_batches = self.missing_batches.saturating_add(1);
            return;
        }
        self.retry_at = None;
        if self.journal.is_none() {
            if let Err(error) = self.open() {
                self.failed(error);
            }
        }
        if let Some(journal) = self.journal.as_mut() {
            match journal.append(record) {
                Ok(()) => return,
                Err(error) => self.failed(error),
            }
        }
        self.missing_batches = self.missing_batches.saturating_add(1);
    }

    fn freeze(&self, current: ShellSnapshot) -> FrozenExport {
        FrozenExport {
            current,
            journal: self.journal.as_ref().map(ShellJournal::freeze),
            journal_error: self.last_error.as_ref().map(|e| {
                format!(
                    "shell journal unconfirmed batches={}, last failure: {e}",
                    self.missing_batches
                )
            }),
        }
    }
}

fn build_export(frozen: FrozenExport) -> ShellDiagnosticsExport {
    let FrozenExport {
        current,
        journal,
        journal_error,
    } = frozen;
    let mut failures: Vec<_> = journal_error.into_iter().collect();
    let mut artifacts = Vec::new();
    match serde_json::to_vec_pretty(&current) {
        Ok(bytes) => artifacts.push(ShellDiagnosticArtifact {
            name: "diagnostics/windows-shell/current.json".into(),
            bytes,
        }),
        Err(error) => failures.push(format!(
            "serialize current shell diagnostics snapshot failed: {error}"
        )),
    }
    if let Some(journal) = journal {
        let (journal_artifacts, journal_failures) = journal.expand();
        artifacts.extend(journal_artifacts);
        failures.extend(journal_failures);
    }
    ShellDiagnosticsExport {
        supported: true,
        artifacts,
        failures,
    }
}

fn unsupported_export() -> ShellDiagnosticsExport {
    let snapshot = ShellSnapshot::unsupported();
    match serde_json::to_vec_pretty(&snapshot) {
        Ok(bytes) => ShellDiagnosticsExport {
            supported: false,
            artifacts: vec![ShellDiagnosticArtifact {
                name: "diagnostics/windows-shell/current.json".into(),
                bytes,
            }],
            failures: Vec::new(),
        },
        Err(error) => ShellDiagnosticsExport {
            supported: false,
            artifacts: Vec::new(),
            failures: vec![format!(
                "serialize unsupported shell diagnostics snapshot failed: {error}"
            )],
        },
    }
}

fn update_app_window_labels(app_windows: &mut BTreeMap<usize, String>, event: &RawShellEvent) {
    let (Some(label), Some(hwnd)) = (&event.app_window_label, &event.hwnd) else {
        return;
    };
    let Some(hwnd) = hwnd
        .strip_prefix("0x")
        .and_then(|value| usize::from_str_radix(value, 16).ok())
    else {
        return;
    };
    if event.kind == "destroyed" {
        app_windows.remove(&hwnd);
    } else {
        app_windows.insert(hwnd, label.clone());
    }
}

fn process_session_id() -> String {
    let started_at_ms = SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|duration| duration.as_millis())
        .unwrap_or_default();
    format!("{}-{started_at_ms}", std::process::id())
}

#[cfg(target_os = "windows")]
fn collect_app_window_labels(app: &AppHandle) -> BTreeMap<usize, String> {
    app.webview_windows()
        .into_iter()
        .filter_map(|(label, window)| window.hwnd().ok().map(|hwnd| (hwnd.0 as usize, label)))
        .collect()
}

#[cfg(not(target_os = "windows"))]
fn collect_app_window_labels(_app: &AppHandle) -> BTreeMap<usize, String> {
    BTreeMap::new()
}

#[cfg(target_os = "windows")]
fn window_hwnd<R: Runtime>(window: &Window<R>) -> Option<usize> {
    window.hwnd().ok().map(|hwnd| hwnd.0 as usize)
}

#[cfg(not(target_os = "windows"))]
fn window_hwnd<R: Runtime>(_window: &Window<R>) -> Option<usize> {
    None
}

/// Drive the real on-disk journal for the producer/ZIP/consumer test. This
/// fixture must never sample the host desktop, even on Windows.
#[cfg(test)]
pub(crate) fn synthetic_shell_export(directory: std::path::PathBuf) -> ShellDiagnosticsExport {
    let mut writer = JournalWriter::new(directory.clone());
    let mut snapshot = ShellSnapshot::unsupported();
    snapshot.capability = "supported".into();
    for sequence in 1..=8 {
        snapshot.captured_at = format!("2026-09-05T00:00:0{sequence}Z");
        snapshot.taskbar_above_foreground_fullscreen = Some(sequence <= 5);
        if sequence == 6 {
            snapshot.probe_errors.push("simulated probe error".into());
        }
        writer.write(&ShellJournalRecord {
            schema_version: SHELL_DIAGNOSTICS_SCHEMA_VERSION,
            sequence,
            process_session_id: "123-456".into(),
            recorded_at: snapshot.captured_at.clone(),
            events: vec![RawShellEvent::lifecycle("test-event")],
            truncated_event_count: u64::from(sequence == 4),
            dropped_event_count: u64::from(sequence == 7) * 2,
            snapshot: snapshot.clone(),
        });
    }
    let disk = std::fs::read_to_string(directory.join("events.jsonl")).unwrap();
    assert_eq!(disk.matches("\"baseSequence\"").count(), 6);
    let export = build_export(writer.freeze(snapshot));
    assert!(export.failures.is_empty());
    for artifact in &export.artifacts {
        let text = String::from_utf8_lossy(&artifact.bytes);
        assert!(!text.contains("localSha256") && !text.contains("baseSequence"));
    }
    export
}

#[cfg(test)]
mod tests {
    use super::*;

    fn test_directory(name: &str) -> std::path::PathBuf {
        let nonce = SystemTime::now()
            .duration_since(UNIX_EPOCH)
            .expect("clock")
            .as_nanos();
        std::env::temp_dir().join(format!(
            "agent-friend-shell-manager-{name}-{}-{nonce}",
            std::process::id()
        ))
    }

    #[test]
    fn app_window_mapping_is_updated_without_window_titles() {
        let mut labels = BTreeMap::new();
        let event = RawShellEvent::tauri("focused", Some(0x1234), "settings");
        update_app_window_labels(&mut labels, &event);
        assert_eq!(labels.get(&0x1234).map(String::as_str), Some("settings"));

        let destroyed = RawShellEvent::tauri("destroyed", Some(0x1234), "settings");
        update_app_window_labels(&mut labels, &destroyed);
        assert!(labels.is_empty());
    }

    #[test]
    fn export_barrier_drains_queued_events_and_updates_window_mapping() {
        let (event_tx, event_rx) = mpsc::sync_channel(2);
        event_tx
            .send(RawShellEvent::tauri("focused", Some(0x1234), "settings"))
            .expect("queue event");
        event_tx
            .send(RawShellEvent::tauri("destroyed", Some(0x1234), "settings"))
            .expect("queue event");

        let mut pending = PendingBatch::default();
        let mut labels = BTreeMap::new();
        pending.drain(&event_rx, &mut labels);

        assert_eq!(pending.events.len(), 2);
        assert!(labels.is_empty());
    }

    #[test]
    fn event_storm_is_bounded_but_mapping_keeps_up_with_truncated_events() {
        let mut batch = PendingBatch::default();
        let mut labels = BTreeMap::new();
        for i in 0..4096 {
            batch.push(
                RawShellEvent::tauri(format!("move-{i}"), Some(123), "settings"),
                &mut labels,
            );
        }
        batch.push(
            RawShellEvent::tauri("destroyed", Some(123), "settings"),
            &mut labels,
        );
        assert_eq!(batch.events.len(), MAX_EVENTS_PER_RECORD);
        assert_eq!(batch.events[0].kind, "move-0");
        assert_eq!(batch.truncated, 4097 - MAX_EVENTS_PER_RECORD as u64);
        assert!(labels.is_empty());
    }

    #[test]
    fn temporarily_busy_writer_retries_without_mixing_sessions_or_hiding_the_gap() {
        let directory = test_directory("competing-writers");
        let owner = ShellJournal::open(directory.clone()).unwrap();
        let mut writer = JournalWriter::new(directory.clone());
        assert!(writer.journal.is_none());
        drop(owner);
        let mut row = ShellJournalRecord {
            schema_version: SHELL_DIAGNOSTICS_SCHEMA_VERSION,
            sequence: 1,
            process_session_id: writer.process_session_id.clone(),
            recorded_at: now_rfc3339(),
            events: vec![RawShellEvent::lifecycle("before-recovery")],
            truncated_event_count: 0,
            dropped_event_count: 1,
            snapshot: ShellSnapshot::unsupported(),
        };
        writer.retry_at = Some(Instant::now() + Duration::from_secs(60));
        writer.write(&row);
        assert!(writer.journal.is_none());
        writer.retry_at = Some(Instant::now());
        row.sequence = 2;
        row.events = vec![RawShellEvent::lifecycle("after-recovery")];
        writer.write(&row);
        let export = build_export(writer.freeze(ShellSnapshot::unsupported()));
        assert_eq!(export.failures.len(), 1);
        assert!(export.failures[0].contains("unconfirmed batches=1"));
        let recovered =
            serde_json::from_slice::<ShellJournalRecord>(&export.artifacts[1].bytes).unwrap();
        assert_eq!(recovered.sequence, 2);
        assert_eq!(recovered.events[0].kind, "after-recovery");
        assert_eq!(recovered.snapshot, row.snapshot);
        drop(writer);
        std::fs::remove_dir_all(directory).unwrap();
    }

    #[test]
    fn export_reports_damaged_history_and_recovers_without_substituting_current_state() {
        use crate::shell_diagnostics::codec::FULL_INTERVAL;

        for damaged in [1, 5] {
            let directory = test_directory("damaged-export");
            let mut journal = ShellJournal::open(directory.clone()).unwrap();
            let mut history = ShellSnapshot::unsupported();
            history.probe_errors = vec!["historical-probe-error".into()];
            let mut expected = Vec::new();
            for i in 1..=FULL_INTERVAL + 3 {
                history.captured_at = format!("2027-01-01T00:00:00.{i:03}Z");
                let row = ShellJournalRecord {
                    schema_version: SHELL_DIAGNOSTICS_SCHEMA_VERSION,
                    sequence: i as u64,
                    process_session_id: "old-process".into(),
                    recorded_at: history.captured_at.clone(),
                    events: vec![RawShellEvent::lifecycle(format!("history-{i}"))],
                    truncated_event_count: i as u64,
                    dropped_event_count: 2,
                    snapshot: history.clone(),
                };
                journal.append(&row).unwrap();
                if i < damaged || i > FULL_INTERVAL {
                    serde_json::to_writer(&mut expected, &row).unwrap();
                    expected.push(b'\n');
                }
            }
            drop(journal);
            // Change one event while keeping the line valid JSON. Exercise both
            // a corrupted base and a corrupted reference in a real segment.
            let path = directory.join("events.jsonl");
            let bytes = std::fs::read_to_string(&path).unwrap();
            let needle = format!("\"history-{damaged}\"");
            assert_eq!(bytes.matches(&needle).count(), 1);
            std::fs::write(&path, bytes.replace(&needle, "\"altered\"")).unwrap();
            let journal = ShellJournal::open(directory.clone()).unwrap();
            let mut current = ShellSnapshot::unsupported();
            current.probe_errors = vec!["current-only".into()];
            let export = build_export(FrozenExport {
                current,
                journal: Some(journal.freeze()),
                journal_error: None,
            });
            assert_eq!(export.failures.len(), 1);
            assert!(
                export.failures[0].contains(&format!(": {} invalid", FULL_INTERVAL + 1 - damaged))
            );
            assert_eq!(export.artifacts.len(), 2);
            assert!(String::from_utf8_lossy(&export.artifacts[0].bytes).contains("current-only"));
            assert_eq!(
                export.artifacts[1].name,
                "diagnostics/windows-shell/events-001.jsonl"
            );
            assert_eq!(export.artifacts[1].bytes, expected);
            drop(journal);
            std::fs::remove_dir_all(directory).unwrap();
        }
    }

    #[test]
    fn queued_event_is_persisted_and_available_to_later_export() {
        let directory = test_directory("persist-export");
        let (event_tx, event_rx) = mpsc::sync_channel(4);
        let (control_tx, control_rx) = mpsc::channel();
        let worker_directory = directory.clone();
        let worker = thread::spawn(move || {
            worker_loop(
                worker_directory,
                event_rx,
                control_rx,
                Arc::new(AtomicU64::new(0)),
                BTreeMap::new(),
            )
        });

        event_tx
            .send(RawShellEvent::lifecycle("test-persisted-event"))
            .expect("queue event");
        let (export_tx, export_rx) = oneshot::channel();
        control_tx
            .send(ControlMessage::Export(export_tx))
            .expect("request export");
        let export = build_export(export_rx.blocking_recv().expect("receive export"));
        let journal = export
            .artifacts
            .iter()
            .find(|artifact| artifact.name.ends_with(".jsonl"))
            .expect("journal artifact");
        assert!(String::from_utf8_lossy(&journal.bytes).contains("test-persisted-event"));

        let (done_tx, done_rx) = mpsc::sync_channel(1);
        control_tx
            .send(ControlMessage::Shutdown(done_tx))
            .expect("request shutdown");
        done_rx
            .recv_timeout(SHUTDOWN_TIMEOUT)
            .expect("worker shutdown");
        worker.join().expect("join worker");
        std::fs::remove_dir_all(directory).expect("cleanup test journal");
    }
}
