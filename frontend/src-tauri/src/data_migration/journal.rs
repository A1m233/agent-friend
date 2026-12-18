use super::asset_swap;
use serde::{Deserialize, Serialize};
use std::{
    fs,
    io::{ErrorKind, Write},
    path::{Path, PathBuf},
};

#[derive(Deserialize)]
#[serde(rename_all = "camelCase")]
struct Journal {
    schema_version: u32,
    phase: String,
}

#[derive(Debug, Clone, Copy, Serialize, Deserialize, PartialEq, Eq)]
#[serde(rename_all = "camelCase")]
pub(super) enum Phase {
    Applying,
    RollingBack,
    Committing,
    Completed,
    RolledBack,
}

#[derive(Debug, Clone, Copy, Serialize, Deserialize, PartialEq, Eq)]
#[serde(rename_all = "camelCase")]
pub(super) enum LocalStep {
    Files,
    Settings,
    Ui,
    Credentials,
    Im,
    Verified,
}

#[derive(Serialize, Deserialize)]
#[serde(rename_all = "camelCase", deny_unknown_fields)]
pub(super) struct Record {
    pub schema_version: u32,
    pub operation_id: String,
    pub backup_id: String,
    pub snapshot_id: String,
    pub review: Option<String>,
    pub phase: Phase,
    pub local_step: LocalStep,
    pub steps: Vec<asset_swap::Step>,
    pub cursor: usize,
    pub moving: bool,
}

pub(super) fn operation_id(root: &Path) -> Result<String, String> {
    let value = root
        .file_name()
        .and_then(|v| v.to_str())
        .ok_or("migration_invalid_operation")?;
    let (time, nonce) = value.split_once('-').ok_or("migration_invalid_operation")?;
    if time.len() != 13 || !time.bytes().all(|b| b.is_ascii_digit()) || !valid_hex(nonce, 16) {
        return Err("migration_invalid_operation".into());
    }
    Ok(value.to_owned())
}
fn valid_hex(s: &str, len: usize) -> bool {
    s.len() == len
        && s.bytes()
            .all(|b| b.is_ascii_hexdigit() && !b.is_ascii_uppercase())
}
// A legacy incident may be rescued more than once. Each explicit attempt
// owns its own local-work receipt while preserving the legacy journal path.
pub(super) fn local_operation(id: &str, review: Option<&str>) -> String {
    match (review, id.split_once('-')) {
        (Some(token), Some((timestamp, _))) => format!("{timestamp}-{token}"),
        _ => id.to_owned(),
    }
}
impl Record {
    pub fn local_operation(&self) -> String {
        local_operation(&self.operation_id, self.review.as_deref())
    }
    pub fn read(root: &Path) -> Result<Self, String> {
        let data = fs::read(root.join("journal.json"))
            .map_err(|_| "migration_journal_read_failed".to_string())?;
        Self::decode(root, &data)
    }

    fn decode(root: &Path, data: &[u8]) -> Result<Self, String> {
        if serde_json::from_slice::<Journal>(data)
            .map_err(|_| "migration_journal_read_failed")?
            .schema_version
            == 1
        {
            return Err("migration_legacy_unconfirmed".into());
        }
        let r: Record =
            serde_json::from_slice(data).map_err(|_| "migration_journal_read_failed")?;
        if r.schema_version != 2
            || operation_id(root)? != r.operation_id
            || !valid_hex(&r.backup_id, 64)
            || !valid_hex(&r.snapshot_id, 64)
            || r.review.as_deref().is_some_and(|v| !valid_hex(v, 16))
            || r.cursor > r.steps.len()
            || !asset_swap::valid_steps(&r.steps)
            || (r.local_step != LocalStep::Files && (r.moving || r.cursor != r.steps.len()))
            || (r.local_step == LocalStep::Verified
                && !matches!(r.phase, Phase::Completed | Phase::Committing))
            || (r.moving
                && match r.phase {
                    Phase::Applying => r.cursor == r.steps.len(),
                    Phase::RollingBack => r.cursor == 0,
                    _ => true,
                })
            || matches!(r.phase, Phase::Completed | Phase::Committing)
                && (r.cursor != r.steps.len() || r.moving || r.local_step != LocalStep::Verified)
            || (r.phase == Phase::RolledBack
                && (r.moving || r.cursor != 0 || r.local_step != LocalStep::Files))
        {
            return Err("migration_journal_read_failed".into());
        }
        Ok(r)
    }
    pub fn save(&self, root: &Path) -> Result<(), String> {
        write_json(&root.join("journal.json"), self)
    }
    pub fn area(&self, root: &Path) -> PathBuf {
        match &self.review {
            Some(token) => root.join(format!("review-{token}")),
            None => root.to_owned(),
        }
    }

    // A crash can leave one rename between intent and acknowledgement.
    // No other difference between the three locations is acceptable.
    pub fn move_files(&mut self, root: &Path, active: &Path, undo: bool) -> Result<(), String> {
        let area = self.area(root);
        let paths = asset_swap::Locations {
            active,
            staging: &area.join("staging/assets"),
            old: &area.join("old"),
        };
        self.cursor = paths.locate(
            &self.steps,
            self.cursor,
            self.moving,
            self.phase == Phase::RollingBack,
        )?;
        self.phase = if undo {
            Phase::RollingBack
        } else {
            Phase::Applying
        };
        self.moving = false;
        self.save(root)?;
        let goal = if undo { 0 } else { self.steps.len() };
        while self.cursor != goal {
            let index = if undo { self.cursor - 1 } else { self.cursor };
            self.moving = true;
            self.save(root)?;
            paths.perform(&self.steps[index], undo)?;
            self.cursor = if undo { index } else { index + 1 };
            self.moving = false;
            self.save(root)?;
        }
        if !paths.check(&self.steps, goal)? {
            return Err("migration_state_changed".into());
        }
        Ok(())
    }
}

pub(super) struct Transactions {
    pub pending: Option<PathBuf>,
    pub settled: Vec<PathBuf>,
}

pub(super) fn scan(work_root: &Path) -> Result<Transactions, String> {
    let mut result = Transactions {
        pending: None,
        settled: Vec::new(),
    };
    reject_link(work_root)?;
    let entries = match fs::read_dir(work_root) {
        Ok(entries) => entries,
        Err(error) if error.kind() == ErrorKind::NotFound => return Ok(result),
        Err(error) => return Err(format!("migration_recovery_scan_failed: {error}")),
    };
    for entry in entries {
        let entry = entry.map_err(|e| format!("migration_recovery_scan_failed: {e}"))?;
        reject_link(&entry.path())?;
        if !entry
            .file_type()
            .map_err(|e| format!("migration_recovery_scan_failed: {e}"))?
            .is_dir()
        {
            continue;
        }
        let path = entry.path();
        reject_link(&path.join("journal.json"))?;
        let data = match fs::read(path.join("journal.json")) {
            Ok(data) => data,
            Err(e) if e.kind() == ErrorKind::NotFound => {
                // A sealed checkpoint alone is still preparation. A moved
                // original without a journal, however, must never be removed.
                for name in ["old", "recovery-discarded"] {
                    if path
                        .join(name)
                        .try_exists()
                        .map_err(|_| "migration_journal_read_failed")?
                    {
                        return Err("migration_journal_read_failed".into());
                    }
                }
                continue;
            }
            Err(e) => return Err(format!("migration_journal_read_failed: {e}")),
        };
        let state: Journal = serde_json::from_slice(&data)
            .map_err(|e| format!("migration_journal_read_failed: {e}"))?;
        if state.schema_version == 2 {
            Record::decode(&path, &data)?;
        }
        match (state.schema_version, state.phase.as_str()) {
            (1 | 2, "completed" | "rolledBack") => result.settled.push(path),
            (
                1,
                "filesSwapping" | "settingsApplied" | "servicesStarting" | "credentialsApplied",
            )
            | (2, "applying" | "rollingBack" | "committing") => {
                if result.pending.replace(path).is_some() {
                    return Err("migration_recovery_ambiguous: multiple unfinished imports".into());
                }
            }
            _ => return Err("migration_journal_unsupported".into()),
        }
    }
    Ok(result)
}

pub(crate) fn require_settled(work_root: &Path) -> Result<(), String> {
    if scan(work_root)?.pending.is_some() {
        return Err("migration_recovery_required: restart to finish restoring your data".into());
    }
    Ok(())
}

pub(crate) fn reject_link(path: &Path) -> Result<(), String> {
    let meta = match fs::symlink_metadata(path) {
        Ok(v) => v,
        Err(e) if e.kind() == ErrorKind::NotFound => return Ok(()),
        Err(_) => return Err("migration_journal_read_failed".into()),
    };
    #[cfg(windows)]
    {
        use std::os::windows::fs::MetadataExt;
        if meta.file_attributes() & 0x400 != 0 {
            return Err("migration_journal_read_failed".into());
        }
    }
    if meta.file_type().is_symlink() {
        return Err("migration_journal_read_failed".into());
    }
    Ok(())
}

#[cfg(test)]
pub(super) fn write(path: &Path, phase: &str) -> Result<(), String> {
    write_json(
        path,
        &serde_json::json!({
            "schemaVersion": 1,
            "phase": phase,
            "updatedAt": chrono::Utc::now().to_rfc3339(),
        }),
    )
}

pub(super) fn write_json(path: &Path, record: &impl Serialize) -> Result<(), String> {
    let partial = path.with_extension("part");
    reject_link(&partial)?;
    let body = serde_json::to_vec(record)
        .map_err(|e| format!("migration_journal_serialize_failed: {e}"))?;
    let mut file =
        fs::File::create(&partial).map_err(|e| format!("migration_journal_write_failed: {e}"))?;
    file.write_all(&body)
        .and_then(|_| file.sync_all())
        .map_err(|e| format!("migration_journal_write_failed: {e}"))?;
    drop(file);
    fs::rename(partial, path).map_err(|e| format!("migration_journal_commit_failed: {e}"))
}

#[cfg(test)]
mod tests {
    use super::*;

    const ID: &str = "1797534000123-123456789abcdef0";

    fn record(steps: Vec<asset_swap::Step>) -> Record {
        Record {
            schema_version: 2,
            operation_id: ID.to_string(),
            backup_id: "a".repeat(64),
            snapshot_id: "b".repeat(64),
            review: None,
            phase: Phase::Applying,
            local_step: LocalStep::Files,
            steps,
            cursor: 0,
            moving: false,
        }
    }

    #[test]
    fn standalone_writers_and_desktop_agree_on_serialized_terminal_records() {
        let root = std::env::temp_dir().join(format!("af-terminal-{:016x}", rand::random::<u64>()));
        let work = root.join("migration");
        let operation = work.join(ID);
        let stage = operation.join("staging/assets");
        for assets in [&root, &stage] {
            for name in ["avatar-models/user", "sessions", "notification-sounds"] {
                fs::create_dir_all(assets.join(name)).unwrap();
            }
        }
        let mut state = record(asset_swap::plan(&root, &stage).unwrap());
        let python = Path::new(env!("CARGO_MANIFEST_DIR"))
            .join("../..")
            .join(if cfg!(windows) {
                ".venv/Scripts/python.exe"
            } else {
                ".venv/bin/python"
            });
        let check = |state: &Record, allowed: bool| {
            state.save(&operation).unwrap();
            assert_eq!(require_settled(&work).is_ok(), allowed);
            let output = std::process::Command::new(&python)
                .args(["-I", "-B", "-c"])
                .arg(
                    r#"
import sys
from pathlib import Path
from runtime_config.maintenance import DataAccessError, data_access
try:
    with data_access(Path(sys.argv[1])):
        assert sys.argv[2] == "true"
except DataAccessError as exc:
    assert sys.argv[2] == "false" and str(exc) == "migration_recovery_required", exc
"#,
                )
                .arg(&root)
                .arg(allowed.to_string())
                .output()
                .unwrap();
            assert!(
                output.status.success(),
                "{}",
                String::from_utf8_lossy(&output.stderr)
            );
        };
        state.phase = Phase::RolledBack;
        check(&state, true);
        state.local_step = LocalStep::Verified;
        check(&state, false);
        state.cursor = state.steps.len();
        state.phase = Phase::Completed;
        check(&state, true);
        state.steps.reverse();
        check(&state, false);
        fs::remove_dir_all(root).unwrap();
    }

    #[test]
    fn v1_without_terminal_never_auto_restores_over_a_later_write() {
        let root = std::env::temp_dir().join(format!("af-legacy-{:016x}", rand::random::<u64>()));
        let work = root.join("migration");
        let operation = work.join(ID);
        fs::create_dir_all(&operation).unwrap();
        let newer = root.join("sessions/new.jsonl");
        fs::create_dir_all(newer.parent().unwrap()).unwrap();
        for phase in [
            "filesSwapping",
            "settingsApplied",
            "servicesStarting",
            "credentialsApplied",
        ] {
            write(&operation.join("journal.json"), phase).unwrap();
            fs::write(&newer, "after rollback").unwrap();
            let pending = scan(&work).unwrap().pending.unwrap();
            assert_eq!(
                Record::read(&pending).err().as_deref(),
                Some("migration_legacy_unconfirmed")
            );
            assert!(require_settled(&work).is_err());
            assert_eq!(fs::read_to_string(&newer).unwrap(), "after rollback");
        }
        fs::remove_dir_all(root).unwrap();
    }

    #[test]
    fn v2_interruption_after_rename_and_again_during_reversal_uses_the_same_files() {
        let root = std::env::temp_dir().join(format!("af-resume-{:016x}", rand::random::<u64>()));
        let operation = root.join("migration").join(ID);
        let stage = operation.join("staging/assets");
        let old = operation.join("old");
        let paths = asset_swap::Locations {
            active: &root,
            staging: &stage,
            old: &old,
        };
        for (dir, item) in [(&root, "original"), (&stage, "incoming")] {
            fs::create_dir_all(dir.join("sessions")).unwrap();
            fs::write(dir.join("sessions/a"), item).unwrap();
        }
        let mut state = record(asset_swap::plan(&root, &stage).unwrap());
        state.moving = true;
        state.save(&operation).unwrap();
        paths.perform(&state.steps[0], false).unwrap();
        // Simulate loss of the first rename acknowledgement.
        let mut state = Record::read(&operation).unwrap();
        state.cursor = paths
            .locate(&state.steps, state.cursor, state.moving, false)
            .unwrap();
        assert_eq!(state.cursor, 1);
        state.phase = Phase::RollingBack;
        state.save(&operation).unwrap();
        paths.perform(&state.steps[0], true).unwrap();
        // Recovery itself stops after the reverse rename.
        let mut state = Record::read(&operation).unwrap();
        state.move_files(&operation, &root, true).unwrap();
        assert_eq!(
            fs::read_to_string(root.join("sessions/a")).unwrap(),
            "original"
        );
        assert_eq!(
            fs::read_to_string(stage.join("sessions/a")).unwrap(),
            "incoming"
        );
        state.phase = Phase::RolledBack;
        state.save(&operation).unwrap();
        fs::write(root.join("sessions/next"), "later").unwrap();
        assert!(require_settled(&root.join("migration")).is_ok());
        assert_eq!(
            fs::read_to_string(root.join("sessions/next")).unwrap(),
            "later"
        );
        fs::remove_dir_all(root).unwrap();
    }

    #[test]
    fn v2_identity_impossible_phase_and_multiple_pending_all_stop_admission() {
        let root = std::env::temp_dir().join(format!("af-bound-{:016x}", rand::random::<u64>()));
        let op = root.join(ID);
        let other = root.join("another");
        fs::create_dir_all(&op).unwrap();
        fs::create_dir_all(&other).unwrap();
        let mut state = record(Vec::new());
        state.phase = Phase::Completed;
        state.save(&op).unwrap();
        assert!(scan(&root).is_err());
        state.local_step = LocalStep::Verified;
        state.save(&op).unwrap();
        assert!(require_settled(&root).is_ok());
        state.phase = Phase::Committing;
        state.save(&op).unwrap();
        assert_eq!(scan(&root).unwrap().pending, Some(op.clone()));
        write(&other.join("journal.json"), "filesSwapping").unwrap();
        assert!(scan(&root).is_err());
        state.save(&other).unwrap();
        assert!(scan(&root).is_err());
        fs::remove_dir_all(root).unwrap();
    }

    #[test]
    fn only_unfinished_transactions_trigger_restore_or_block_start() {
        let temp =
            std::env::temp_dir().join(format!("af-migration-journal-{}", rand::random::<u64>()));
        let operation = temp.join("op");
        fs::create_dir_all(&operation).unwrap();
        let journal = operation.join("journal.json");
        assert!(require_settled(&temp).is_ok());
        for phase in [
            "filesSwapping",
            "settingsApplied",
            "servicesStarting",
            "credentialsApplied",
        ] {
            write(&journal, phase).unwrap();
            assert_eq!(scan(&temp).unwrap().pending.as_ref(), Some(&operation));
            assert!(require_settled(&temp).is_err());
        }
        for phase in ["completed", "rolledBack"] {
            write(&journal, phase).unwrap();
            assert!(require_settled(&temp).is_ok());
            let seen = scan(&temp).unwrap();
            assert!(seen.pending.is_none());
            assert_eq!(seen.settled, [operation.clone()]);
        }
        fs::write(&journal, "{").unwrap();
        assert!(require_settled(&temp).is_err());
        fs::remove_dir_all(temp).unwrap();
    }
}
