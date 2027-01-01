use super::*;
use crate::shell_diagnostics::model::{RawShellEvent, ShellSnapshot};
use std::time::{SystemTime, UNIX_EPOCH};

struct TestDirectory(PathBuf);
impl TestDirectory {
    fn new(label: &str) -> Self {
        let nonce = SystemTime::now()
            .duration_since(UNIX_EPOCH)
            .unwrap()
            .as_nanos();
        let path = std::env::temp_dir().join(format!(
            "agent-friend-shell-{label}-{}-{nonce}",
            std::process::id()
        ));
        fs::create_dir(&path).unwrap();
        Self(path)
    }
}
impl Drop for TestDirectory {
    fn drop(&mut self) {
        let _ = fs::remove_dir_all(&self.0);
    }
}

fn row(sequence: u64) -> ShellJournalRecord {
    let mut snapshot = ShellSnapshot::unsupported();
    snapshot.capability = "supported".into();
    snapshot.captured_at = format!("2027-01-01T00:00:00.{sequence:03}Z");
    snapshot.probe_errors = vec!["probe unavailable ".repeat(64)];
    snapshot.taskbar_above_foreground_fullscreen = Some(false);
    let mut event = RawShellEvent::tauri("focused", Some(128), "pet");
    event.received_at = snapshot.captured_at.clone();
    ShellJournalRecord {
        schema_version: 1,
        sequence,
        process_session_id: "781-1000".into(),
        recorded_at: snapshot.captured_at.clone(),
        events: vec![event],
        truncated_event_count: sequence % 4,
        dropped_event_count: sequence % 2,
        snapshot,
    }
}

fn original(r: &ShellJournalRecord) -> Vec<u8> {
    let mut bytes = serde_json::to_vec(r).unwrap();
    bytes.push(b'\n');
    bytes
}

fn export(frozen: FrozenJournal) -> Vec<u8> {
    let (artifacts, failures) = frozen.expand();
    assert!(failures.is_empty(), "{failures:?}");
    artifacts.into_iter().flat_map(|a| a.bytes).collect()
}

#[test]
fn rotation_charges_the_expanded_size_and_each_segment_is_independent() {
    let dir = TestDirectory::new("rotation");
    let records: Vec<_> = (1..=9).map(row).collect();
    let limit = original(&records[0]).len() * 3;
    let mut journal = ShellJournal::open_with_limits(
        dir.0.clone(),
        JournalLimits {
            max_segment_bytes: limit as u64,
            max_files: 2,
            ..JournalLimits::default()
        },
    )
    .unwrap();
    for r in &records[..3] {
        journal.append(r).unwrap();
    }
    let before_rotation = journal.freeze();
    for r in &records[3..] {
        journal.append(r).unwrap();
    }

    assert_eq!(journal.opens, 3);
    assert_eq!(
        export(before_rotation),
        records[..3].iter().flat_map(original).collect::<Vec<_>>()
    );
    let frozen = journal.freeze();
    assert_eq!(frozen.segments.len(), 2);
    for ((_, raw), rows) in frozen.segments.iter().zip(records[3..].chunks(3)) {
        assert!(raw.len() < limit);
        let (expanded, gaps) = expand_segment(raw, limit);
        assert_eq!(gaps, 0);
        assert_eq!(expanded, rows.iter().flat_map(original).collect::<Vec<_>>());
    }
    assert_eq!(
        export(frozen),
        records[3..].iter().flat_map(original).collect::<Vec<_>>()
    );
    assert!(!journal.segment_path(2).exists());
}

#[test]
fn export_barrier_and_restart_preserve_legacy_and_current_records_in_order() {
    let dir = TestDirectory::new("legacy");
    let path = dir.0.join(ACTIVE_FILE_NAME);
    let mut expected = original(&row(1));
    fs::write(&path, &expected).unwrap();
    let mut journal = ShellJournal::open(dir.0.clone()).unwrap();
    for seq in 2..=8 {
        let r = row(seq);
        journal.append(&r).unwrap();
        expected.extend(original(&r));
    }
    let before_restart = journal.freeze();
    drop(journal);
    let mut journal = ShellJournal::open(dir.0.clone()).unwrap();
    let mut after = expected.clone();
    for seq in 1..=5 {
        let mut r = row(seq);
        r.process_session_id = "782-1200".into();
        journal.append(&r).unwrap();
        after.extend(original(&r));
    }
    assert_eq!(export(before_restart), expected);
    assert_eq!(export(journal.freeze()), after);
    assert_eq!(
        journal.active.as_ref().unwrap().expanded,
        after.len() as u64
    );
}

#[test]
fn a_torn_tail_is_reported_without_losing_the_first_event_after_restart() {
    let dir = TestDirectory::new("torn");
    let mut damaged = original(&row(1));
    damaged.extend_from_slice(b"{\"schemaVersion\":1,\"seq");
    fs::write(dir.0.join(ACTIVE_FILE_NAME), damaged).unwrap();
    let mut journal = ShellJournal::open(dir.0.clone()).unwrap();
    journal.append(&row(2)).unwrap();
    let (artifacts, failures) = journal.freeze().expand();
    assert_eq!(failures.len(), 1);
    assert_eq!(artifacts.len(), 2);
    assert_eq!(artifacts[0].bytes, original(&row(1)));
    assert_eq!(artifacts[1].bytes, original(&row(2)));
}

#[test]
fn a_failed_append_drops_reference_state_and_recovers_with_a_full_snapshot() {
    let dir = TestDirectory::new("write-failure");
    let mut journal = ShellJournal::open(dir.0.clone()).unwrap();
    journal.append(&row(1)).unwrap();
    // Replace the write handle by a read-only handle to force a real write error.
    journal.active.as_mut().unwrap().file = File::open(journal.active_path()).unwrap();
    assert!(journal.append(&row(2)).is_err());
    assert!(journal.active.is_none());
    journal.append(&row(3)).unwrap();
    assert_eq!(journal.opens, 2);
    assert_eq!(
        export(journal.freeze()),
        [original(&row(1)), original(&row(3))].concat()
    );
}

#[test]
fn a_blocked_rotation_leaves_the_valid_segment_readable() {
    let dir = TestDirectory::new("rotation-failure");
    let mut journal = ShellJournal::open_with_limits(
        dir.0.clone(),
        JournalLimits {
            max_segment_bytes: original(&row(1)).len() as u64 + 128,
            ..JournalLimits::default()
        },
    )
    .unwrap();
    journal.append(&row(1)).unwrap();
    fs::create_dir(journal.segment_path(1)).unwrap();
    assert!(journal.append(&row(2)).is_err());
    fs::remove_dir(journal.segment_path(1)).unwrap();
    assert_eq!(export(journal.freeze()), original(&row(1)));
    journal.append(&row(3)).unwrap();
    assert_eq!(
        export(journal.freeze()),
        [original(&row(1)), original(&row(3))].concat()
    );
}

#[test]
fn repeated_snapshots_save_bytes_without_dropping_events_or_reopening_the_file() {
    let dir = TestDirectory::new("costs");
    let mut journal = ShellJournal::open(dir.0.clone()).unwrap();
    let mut expected = Vec::new();
    for seq in 1..=240 {
        let mut r = row(seq);
        r.snapshot.probe_errors.clear();
        r.snapshot.windows = (0..10)
            .map(|n| {
                serde_json::from_value(serde_json::json!({
            "hwnd": format!("0x{n:x}"), "roles":["app"], "processId": 128, "visible":true,
            "minimized":false, "maximized":false, "style":"0x1", "extendedStyle":"0x80",
            "topmost":true, "layered":false,"transparent":false,"noActivate":false,
            "toolWindow":false,"nonRudePropertyPresent":false, "fullscreenGeometryCandidate":false,
            "zOrderRank":n
        })).unwrap()
            })
            .collect();
        r.snapshot.taskbar_above_foreground_fullscreen = Some(seq > 105 && seq <= 151);
        r.events[0].kind = format!("change-{seq}");
        expected.extend(original(&r));
        journal.append(&r).unwrap();
    }
    let raw = fs::read(journal.active_path()).unwrap();
    assert_eq!(journal.opens, 1);
    assert!(raw.len() * 5 < expected.len());
    let expanded = export(journal.freeze());
    assert!(expanded == expected, "changed one or more original events");
    eprintln!(
        "shell: batches=240 opens={} physical={} full={}",
        journal.opens,
        raw.len(),
        expected.len()
    );
}

// Opt-in and read-only. The input is never logged, copied to another directory,
// or sent to any service. Do not include either byte string in assertion errors.
#[test]
#[ignore = "requires AF_SHELL_REPLAY_DIR with previously rotated local v1 segments"]
fn replay_previous_segments_in_memory() {
    let dir = PathBuf::from(std::env::var_os("AF_SHELL_REPLAY_DIR").expect("fixture directory"));
    let mut segments = 0;
    for i in 1..MAX_FILES {
        let path = dir.join(format!("{ACTIVE_FILE_NAME}.{i}"));
        if !regular_segment(&path).unwrap() {
            continue;
        }
        let raw = read_segment(&File::open(path).unwrap(), MAX_SEGMENT_BYTES).unwrap();
        assert!(raw.len() <= MAX_SEGMENT_BYTES as usize);
        let mut bytes = Vec::new();
        let mut count = 0;
        let mut encoder = Encoder::default();
        for line in raw.split_inclusive(|b| *b == b'\n') {
            let r: ShellJournalRecord = serde_json::from_slice(line)
                .unwrap_or_else(|_| panic!("invalid input at row {count}"));
            let (compressed, len) = encoder.encode(&r).unwrap();
            assert_eq!(len, line.len());
            bytes.extend(compressed);
            count += 1;
        }
        let (expanded, gaps) = expand_segment(&bytes, MAX_SEGMENT_BYTES as usize);
        assert_eq!(gaps, 0);
        assert!(expanded == raw, "round trip mismatch in segment {i}");
        eprintln!(
            "replay: segment={i} rows={count} bytes={} compact={}",
            raw.len(),
            bytes.len()
        );
        segments += 1;
    }
    assert!(segments > 0);
}
