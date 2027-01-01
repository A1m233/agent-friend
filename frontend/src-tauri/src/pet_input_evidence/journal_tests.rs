//! Deterministic filesystem costs for the real input writer. Export work and
//! cold-start reconciliation are measured outside the steady-state interval.
use super::super::{
    export::export_for_bundle,
    tests::{event, identity, sample, Directory},
};
use super::*;
use std::cell::Cell;

#[derive(Default, Clone, Copy, Debug)]
pub(super) struct Counts {
    pub directory_reads: usize,
    pub metadata_opens: usize,
    pub appends: usize,
    pub flushes: usize,
    pub syncs: usize,
    pub replacements: usize,
    pub state_bytes: usize,
}

thread_local! {
    static COSTS: Cell<Counts> = Cell::default();
}

pub(super) fn note(f: impl FnOnce(&mut Counts)) {
    COSTS.with(|costs| {
        let mut counts = costs.get();
        f(&mut counts);
        costs.set(counts);
    });
}

fn take() -> Counts {
    COSTS.with(Cell::take)
}

const SESSION: &str = "100-1000";

fn writer(dir: &Directory) -> Journal {
    Journal::open(dir.0.clone(), SESSION.into(), identity(), Limits::default()).unwrap()
}

#[test]
fn one_minute_at_empty_and_near_capacity_has_constant_append_cost() {
    for segments in [0, 124] {
        let dir = Directory::new();
        fs::create_dir_all(&dir.0).unwrap();
        let now = Utc::now().timestamp_millis();
        // Leave 512 KiB of headroom. Only sizes and ages matter for old segments.
        for n in 0..segments {
            File::create(dir.0.join(format!("history-1-1-{n}-{now}.jsonl")))
                .unwrap()
                .set_len(128 * 1024)
                .unwrap();
        }
        let evictions =
            vec![json!({"kind":"expired","scope":"history","bytes":1234,"createdAtMs":now}); 256];
        let path = dir.0.join("coverage-state.json");
        fs::write(
            &path,
            json!({"schemaVersion":1,"counters":{},"evictions":evictions}).to_string(),
        )
        .unwrap();
        let mut journal = writer(&dir);
        journal
            .append(&event(SESSION, "page-start", 1, 0), now)
            .unwrap();
        journal.checkpoint(true).unwrap();
        take();

        // Same frequency as the recorded minute, with regular summary counters.
        let mut seq = 1;
        let mut previous_state_bytes = 0;
        for second in 1..=60u64 {
            while seq <= second * 396 / 60 {
                seq += 1;
                journal
                    .append(
                        &sample(SESSION, seq, second * 1000, 1.25),
                        now + second as i64 * 1000,
                    )
                    .unwrap();
            }
            journal.bump("aggregated", 60);
            journal.checkpoint(second % 5 == 0).unwrap();
            previous_state_bytes += serde_json::to_vec(&journal.state).unwrap().len();
        }
        let cost = take();
        assert_eq!(cost.appends, 396);
        assert_eq!(cost.directory_reads, 0, "{cost:?}");
        assert_eq!(cost.metadata_opens, 0, "{cost:?}");
        assert_eq!(cost.flushes, 60);
        assert_eq!(cost.syncs, 12);
        assert_eq!(cost.replacements, 12);
        assert!(cost.state_bytes * 100 < previous_state_bytes * 21);
        let saved: Value = serde_json::from_slice(&fs::read(&path).unwrap()).unwrap();
        assert_eq!(saved["lastWritten"]["recordSeq"], 397);
        assert_eq!(saved["lastSyncRequested"], saved["lastWritten"]);
        assert_eq!(saved["evictions"], json!(evictions));
        assert_eq!(saved["counters"]["aggregated"], 3600);
        journal.checkpoint(true).unwrap();
        assert_eq!(take().replacements, 0);
    }
}

// Compare the old maintenance policy and the new one in the same binary.
// Never open an installed profile. This is writer CPU, not Defender or app CPU.
#[cfg(windows)]
#[test]
#[ignore = "opt-in Windows writer cost comparison on temporary history"]
fn compare_input_writer_maintenance() {
    use std::time::{Duration, Instant};
    use windows::Win32::{
        Foundation::FILETIME,
        System::Threading::{GetCurrentThread, GetThreadTimes},
    };

    fn cpu_time() -> Duration {
        fn ticks(time: FILETIME) -> u64 {
            ((time.dwHighDateTime as u64) << 32) | time.dwLowDateTime as u64
        }
        let [mut start, mut end, mut kernel, mut user] = [FILETIME::default(); 4];
        unsafe {
            GetThreadTimes(
                GetCurrentThread(),
                &mut start,
                &mut end,
                &mut kernel,
                &mut user,
            )
        }
        .unwrap();
        Duration::from_nanos((ticks(kernel) + ticks(user)) * 100)
    }

    let now = Utc::now().timestamp_millis();
    let events: Vec<_> = (1..=396u64)
        .map(|n| sample(SESSION, n + 1, 1000 * n * 60 / 396, 1.25))
        .collect();
    for old_files in [0, 8] {
        for round in 0..3 {
            let mut baseline_state = None;
            for old_policy in [round % 2 == 0, round % 2 != 0] {
                let dir = Directory::new();
                fs::create_dir_all(&dir.0).unwrap();
                for n in 0..old_files {
                    let previous = dir.0.join(format!("history-1-1-{n}-{now}.jsonl"));
                    File::create(previous)
                        .unwrap()
                        .set_len(if n == 7 { 1536 * 1024 } else { SEGMENT_BYTES })
                        .unwrap();
                }
                let evictions = vec![
                    json!({"kind":"expired","scope":"history","bytes":1234,"createdAtMs":now});
                    256
                ];
                fs::write(
                    dir.0.join("coverage-state.json"),
                    json!({"schemaVersion":1,"counters":{},"evictions":evictions}).to_string(),
                )
                .unwrap();
                let mut journal = writer(&dir);
                journal
                    .append(&event(SESSION, "page-start", 1, 0), now)
                    .unwrap();
                journal.checkpoint(true).unwrap();
                take();
                let mut index = 0;
                let started = Instant::now();
                let cpu_start = cpu_time();
                for second in 1..=60 {
                    while index < second * events.len() / 60 {
                        if old_policy {
                            // d7b4dc51 recomputed remaining capacity on every append.
                            journal.history = None;
                        }
                        journal
                            .append(&events[index], now + second as i64 * 1000)
                            .unwrap();
                        index += 1;
                    }
                    journal.bump("aggregated", 60);
                    let sync = second % 5 == 0;
                    if old_policy {
                        journal.flush(sync).unwrap();
                        journal.check_temps = true;
                        journal.persist_state(sync).unwrap();
                    } else {
                        journal.checkpoint(sync).unwrap();
                    }
                }
                let cpu = cpu_time() - cpu_start;
                let wall = started.elapsed();
                let cost = take();
                let policy = if old_policy { "previous" } else { "current" };
                eprintln!("input round={round} files={old_files} policy={policy} cpu={cpu:?} wall={wall:?} {cost:?}");
                assert_eq!(
                    cost.metadata_opens,
                    if old_policy { (old_files + 1) * 396 } else { 0 }
                );
                assert_eq!(cost.replacements, if old_policy { 60 } else { 12 });
                let bytes = fs::read(dir.0.join("coverage-state.json")).unwrap();
                if let Some(first) = baseline_state {
                    assert!(bytes == first, "coverage mismatch");
                }
                baseline_state = Some(bytes);
            }
        }
    }
}

#[test]
fn failed_temp_creation_retries_between_syncs_and_reclaims_only_owned_temps() {
    let dir = Directory::new();
    let mut journal = writer(&dir);
    let collision = dir
        .0
        .join(format!("pending-{SESSION}-{}.tmp", journal.sequence + 1));
    let other = dir.0.join("pending-other.tmp");
    fs::write(&collision, b"incomplete").unwrap();
    fs::write(&other, b"unrelated").unwrap();
    journal.bump("frontendDropped", 2);
    journal.bump("aggregated", 1);
    assert_eq!(journal.checkpoint(false), Err("temp-create-failed"));
    take();
    journal.checkpoint(false).unwrap();
    let recovered = take();
    assert_eq!(recovered.directory_reads, 1);
    assert_eq!(recovered.replacements, 1);
    assert!(!collision.exists());
    assert_eq!(fs::read(other).unwrap(), b"unrelated");
    let saved: Value =
        serde_json::from_slice(&fs::read(dir.0.join("coverage-state.json")).unwrap()).unwrap();
    assert_eq!(saved["counters"]["frontendDropped"], 2);
    journal.bump("writeFailed", 1);
    journal.checkpoint(false).unwrap();
    assert_eq!(take().directory_reads, 0);
}

#[test]
fn partial_line_then_write_error_recounts_before_reopening_and_exports_gap() {
    let dir = Directory::new();
    let now = Utc::now().timestamp_millis();
    let mut journal = writer(&dir);
    journal
        .append(&event(SESSION, "page-start", 1, 0), now)
        .unwrap();
    journal.checkpoint(true).unwrap();
    let (path, file, _) = journal.active.as_mut().unwrap();
    file.write_all(b"{\"truncated\"").unwrap();
    *file = File::open(path).unwrap(); // force the following write to fail
    assert_eq!(
        journal.append(&sample(SESSION, 2, 1, 1.25), now + 1),
        Err("write-failed")
    );
    assert!(journal.history.is_none());
    assert_eq!(journal.state["lastWritten"]["recordSeq"], 1);
    take();
    journal
        .append(&sample(SESSION, 3, 2, 1.25), now + 2)
        .unwrap();
    assert_eq!(take().directory_reads, 1);
    let files = scan(&dir.0).unwrap();
    assert_eq!(files.len(), 2);
    let total = files.iter().map(|f| f.bytes).sum::<u64>();
    assert_eq!(
        journal.history.as_ref().unwrap().remaining,
        HISTORY_BYTES - total
    );
    let output = export_for_bundle(&dir.0);
    assert!(output.summary["gaps"]
        .as_array()
        .unwrap()
        .iter()
        .any(|g| g["kind"] == "corrupt-tail"));
    assert!(output
        .artifacts
        .iter()
        .filter(|a| a.name.contains("/history-"))
        .any(|a| String::from_utf8_lossy(&a.bytes).contains("\"recordSeq\":3")));
}

#[test]
fn expiry_rechecks_older_segments_and_clock_rollback_invalidates_fast_path() {
    let dir = Directory::new();
    let now = Utc::now().timestamp_millis();
    let mut journal = writer(&dir);
    let older = dir
        .0
        .join(format!("history-1-1-1-{}.jsonl", now - 7 * DAY_MS + 100));
    fs::write(&older, b"old\n").unwrap();
    journal
        .append(&event(SESSION, "page-start", 1, 0), now)
        .unwrap();
    assert!(older.is_file());
    take();
    journal
        .append(&sample(SESSION, 2, 101, 1.25), now + 101)
        .unwrap();
    assert!(!older.exists());
    assert_eq!(take().directory_reads, 1);
    assert_eq!(journal.state["counters"]["expired"], 1);
    journal
        .append(&sample(SESSION, 3, 102, 1.25), now - 1)
        .unwrap();
    assert_eq!(take().directory_reads, 1);
    assert_eq!(journal.state["clockUncertain"], true);
    assert_eq!(scan(&dir.0).unwrap().len(), 1);
}
