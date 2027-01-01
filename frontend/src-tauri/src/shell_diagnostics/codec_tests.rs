use super::*;
use crate::shell_diagnostics::model::{RawShellEvent, RectSnapshot, WindowSnapshot};
use serde_json::{json, Value};

fn window(hwnd: &str) -> WindowSnapshot {
    WindowSnapshot {
        hwnd: hwnd.into(),
        roles: vec!["app".into(), "foreground".into()],
        process_id: 128,
        process_name: Some("desktop.exe".into()),
        class_name: None,
        visible: true,
        minimized: false,
        maximized: false,
        cloaked: None,
        window_rect: Some(RectSnapshot {
            left: -1200,
            top: -600,
            right: 52,
            bottom: 30,
        }),
        extended_frame_rect: None,
        monitor_rect: None,
        monitor_work_rect: None,
        style: "0x10001".into(),
        extended_style: "0x8010".into(),
        topmost: false,
        layered: true,
        transparent: true,
        no_activate: true,
        tool_window: false,
        non_rude_property_present: false,
        z_order_rank: Some(0),
        fullscreen_geometry_candidate: false,
    }
}

fn row(sequence: u64) -> ShellJournalRecord {
    let mut snapshot = ShellSnapshot::unsupported();
    snapshot.capability = "supported".into();
    snapshot.captured_at = format!("capture-{sequence}");
    snapshot.foreground_hwnd = Some("0xff".into());
    snapshot.windows = vec![window("0xff"), window("0x01")];
    let mut event = RawShellEvent::tauri("窗口移动", Some(1), "窗口\"\\\n");
    event.received_at = format!("event-{sequence}");
    event.child_id = Some(-1);
    ShellJournalRecord {
        schema_version: SHELL_DIAGNOSTICS_SCHEMA_VERSION,
        sequence,
        process_session_id: "7-100".into(),
        recorded_at: format!("record-{sequence}"),
        events: vec![event; (sequence % 3) as usize],
        truncated_event_count: sequence % 7,
        dropped_event_count: sequence % 5,
        snapshot,
    }
}

fn original(row: &ShellJournalRecord) -> Vec<u8> {
    let mut bytes = serde_json::to_vec(row).unwrap();
    bytes.push(b'\n');
    bytes
}

fn parse(bytes: &[u8]) -> Value {
    serde_json::from_slice(bytes).unwrap()
}

fn encode(encoder: &mut Encoder, row: &ShellJournalRecord) -> Vec<u8> {
    let (line, size) = encoder.encode(row).unwrap();
    assert_eq!(size, original(row).len());
    line
}

fn is_repeat(line: &[u8]) -> bool {
    parse(line)["snapshot"].get("baseSequence").is_some()
}

// Re-seal an intentionally malformed record to test structural checks separately
// from the checksum. No external input or user data is needed.
fn modified(line: &[u8], edit: impl FnOnce(&mut Value)) -> Vec<u8> {
    let mut value = parse(line);
    value.as_object_mut().unwrap().remove("localSha256");
    edit(&mut value);
    let mut result = serde_json::to_vec(&value).unwrap();
    seal(&mut result);
    result
}

#[test]
fn repeated_batches_preserve_every_v1_byte_and_periodically_reset_the_base() {
    let mut encoder = Encoder::default();
    let mut disk = Vec::new();
    let mut expected = Vec::new();
    for i in 0..FULL_INTERVAL * 5 + 1 {
        let mut record = row(i as u64 + 1);
        if i % 5 == 1 {
            record.snapshot.captured_at = "回拨:\"\n\\新".into();
        }
        let line = encode(&mut encoder, &record);
        assert_eq!(is_repeat(&line), i % FULL_INTERVAL != 0);
        if is_repeat(&line) {
            assert_eq!(
                parse(&line)["snapshot"]["baseSequence"],
                json!(i - i % FULL_INTERVAL + 1)
            );
        }
        disk.extend(line);
        expected.extend(original(&record));
    }
    assert!(disk.len() * 2 < expected.len());
    assert_eq!(expand_segment(&disk, expected.len()), (expected, 0));
}

#[test]
fn every_state_change_forces_a_full_row_including_window_order_and_absence() {
    let changes: &[fn(&mut ShellSnapshot)] = &[
        |s| s.windows.swap(0, 1),
        |s| s.windows[0].roles.reverse(),
        |s| s.windows[0].window_rect.as_mut().unwrap().left -= 1,
        |s| s.windows[0].window_rect = None,
        |s| s.windows[0].cloaked = Some(false),
        |s| s.windows[0].z_order_rank = None,
        |s| s.windows[0].topmost = true,
        |s| s.windows[1].transparent = false,
        |s| s.foreground_hwnd = None,
        |s| s.taskbar_auto_hide = Some(false),
        |s| s.taskbar_above_foreground_fullscreen = Some(true),
        |s| s.probe_errors.push("access denied".into()),
        |s| s.capability = "unsupported".into(),
    ];
    for change in changes {
        let mut encoder = Encoder::default();
        let mut disk = Vec::new();
        let mut expected = Vec::new();
        for i in 1..=5 {
            let mut record = row(i);
            if i == 3 || i == 4 {
                change(&mut record.snapshot);
            }
            let line = encode(&mut encoder, &record);
            assert_eq!(is_repeat(&line), i == 2 || i == 4);
            expected.extend(original(&record));
            disk.extend(line);
        }
        assert_eq!(expand_segment(&disk, expected.len()), (expected, 0));
    }
}

#[test]
fn legacy_and_new_rows_can_mix_but_never_share_a_base() {
    let mut encoder = Encoder::default();
    let full = encode(&mut encoder, &row(3));
    let repeat = encode(&mut encoder, &row(4));
    let legacy = original(&row(2));
    let disk = [legacy.clone(), full, repeat.clone()].concat();
    let expected = [legacy, original(&row(3)), original(&row(4))].concat();
    assert_eq!(expand_segment(&disk, expected.len()), (expected, 0));
    let old = original(&row(3));
    assert_eq!(
        expand_segment(&[old.clone(), repeat.clone()].concat(), 8192),
        (old, 1)
    );
    assert_eq!(expand_segment(&repeat, 8192), (vec![], 1));
    let mut next = row(5);
    next.process_session_id = "8-200".into();
    assert!(!is_repeat(&encode(&mut encoder, &next)));
    next.sequence = 7;
    assert!(!is_repeat(&encode(&mut encoder, &next)));
}

#[test]
fn rejects_reordered_cross_instance_malformed_and_misdirected_references() {
    let mut encoder = Encoder::default();
    let full = encode(&mut encoder, &row(1));
    let repeat = encode(&mut encoder, &row(2));
    let third = encode(&mut encoder, &row(3));
    let recovery = encode(&mut Encoder::default(), &row(4));
    for bad in [
        modified(&repeat, |r| r["sequence"] = json!(4)),
        modified(&repeat, |r| r["sequence"] = json!(1)),
        modified(&repeat, |r| r["processSessionId"] = json!("other")),
        modified(&repeat, |r| r["snapshot"]["baseSequence"] = json!(9)),
        modified(&repeat, |r| r["snapshot"]["baseDigest"] = json!("wrong")),
        modified(&repeat, |r| r["snapshot"]["capturedAt"] = Value::Null),
        modified(&repeat, |r| r["snapshot"]["extra"] = json!("private")),
        modified(&repeat, |r| r["events"][0]["secret"] = json!("private")),
        modified(&repeat, |r| r["schemaVersion"] = json!(2)),
        modified(&repeat, |r| r["other"] = json!("private")),
        third.clone(),
        b"{invalid JSON}\n".to_vec(),
        vec![0xff, b'\n'],
    ] {
        let disk = [full.clone(), bad, third.clone(), recovery.clone()].concat();
        let expected = [original(&row(1)), original(&row(4))].concat();
        assert_eq!(expand_segment(&disk, 16384), (expected, 2));
    }
}

#[test]
fn damaged_base_cannot_reassign_a_repeat_to_another_valid_snapshot() {
    let mut encoder = Encoder::default();
    let full = encode(&mut encoder, &row(1));
    let repeat = encode(&mut encoder, &row(2));
    let changed = |r: &mut Value| r["snapshot"]["windows"][0]["visible"] = json!(false);
    let mut other = row(1);
    other.snapshot.windows[0].visible = false;
    let sibling = [modified(&full, changed), repeat.clone()].concat();
    let (restored, failures) = expand_segment(&sibling, 8192);
    assert_eq!(failures, 1);
    assert_eq!(parse(&restored), parse(&original(&other)));
    let mut corrupt = full;
    let index = corrupt.windows(5).position(|v| v == b"0x100").unwrap();
    corrupt[index + 4] = b'2';
    assert_eq!(
        expand_segment(&[corrupt, repeat].concat(), 8192),
        (vec![], 2)
    );
}

#[test]
fn incomplete_tail_cannot_escape_or_consume_the_last_good_row() {
    let mut encoder = Encoder::default();
    let full = encode(&mut encoder, &row(1));
    let repeat = encode(&mut encoder, &row(2));
    let expected = original(&row(1));
    for cut in [1, 2, 14, 64, 75, repeat.len() / 2, repeat.len() - 2] {
        let partial = [&full[..], &repeat[..cut]].concat();
        assert_eq!(expand_segment(&partial, 8192), (expected.clone(), 1));
    }
    let disk = [&full[..], &repeat[..repeat.len() - 1]].concat();
    let both = [expected.clone(), original(&row(2))].concat();
    assert_eq!(expand_segment(&disk, both.len() - 1), (expected, 1));
    assert_eq!(expand_segment(&disk, both.len()), (both, 0));
    assert_eq!(expand_segment(&disk, 0), (vec![], 2));
    assert_eq!(expand_segment(&[], 0), (vec![], 0));
}

#[test]
fn recovery_after_losing_a_complete_base_is_bounded() {
    let mut encoder = Encoder::default();
    let mut disk = Vec::new();
    for i in 1..=FULL_INTERVAL as u64 + 1 {
        let line = encode(&mut encoder, &row(i));
        if i != 1 {
            disk.extend(line);
        }
    }
    let recovered = original(&row(FULL_INTERVAL as u64 + 1));
    assert_eq!(expand_segment(&disk, 4096), (recovered, FULL_INTERVAL - 1));
}

#[test]
fn untrusted_legacy_fields_or_unsealed_references_do_not_enter_an_export() {
    let mut encoder = Encoder::default();
    let full = encode(&mut encoder, &row(1));
    let mut unsealed = parse(&encode(&mut encoder, &row(2)));
    unsealed.as_object_mut().unwrap().remove("localSha256");
    let mut legacy = parse(&original(&row(3)));
    legacy["snapshot"]["windows"][0]["title"] = json!("not an allowed field");
    let mut bytes = full;
    for invalid in [unsealed, legacy] {
        bytes.extend(json(&invalid).unwrap());
        bytes.push(b'\n');
    }
    bytes.extend(original(&row(4)));
    let expected = [original(&row(1)), original(&row(4))].concat();
    assert_eq!(expand_segment(&bytes, 8192), (expected, 2));
}

#[test]
fn mixed_window_activity_roundtrips_across_processes_and_independent_segments() {
    let mut encoder = Encoder::default();
    let mut disk = Vec::new();
    let mut expected = Vec::new();
    let mut changed = 0;
    let mut compacted = 0;
    for i in 0..1024 {
        let mut record = row(i % 191 + 1);
        record.process_session_id = format!("1234-{}", i / 191);
        record.snapshot.windows[0].visible = i % 92 < 46;
        record.snapshot.windows[1].layered = i % 13 < 6;
        if i % 47 == 0 {
            record
                .snapshot
                .probe_errors
                .push("temporary access failure".into());
        }
        if i % 83 == 0 {
            record.events = vec![RawShellEvent::lifecycle("burst"); 64];
        }
        let line = encode(&mut encoder, &record);
        if is_repeat(&line) {
            compacted += 1;
        } else {
            changed += 1;
        }
        disk.extend(line);
        expected.extend(original(&record));
        if i % 128 == 127 {
            let (restored, rejected) = expand_segment(&disk, expected.len());
            assert_eq!(rejected, 0);
            assert!(restored == expected, "mismatch in segment {}", i / 128);
            disk.clear();
            expected.clear();
            encoder = Encoder::default();
        }
    }
    assert!(changed > 100 && compacted > 700);
}
