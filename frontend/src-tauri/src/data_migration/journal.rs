use serde::Deserialize;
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

pub(super) struct Transactions {
    pub pending: Option<PathBuf>,
    pub settled: Vec<PathBuf>,
}

pub(super) fn scan(work_root: &Path) -> Result<Transactions, String> {
    let mut result = Transactions {
        pending: None,
        settled: Vec::new(),
    };
    let entries = match fs::read_dir(work_root) {
        Ok(entries) => entries,
        Err(error) if error.kind() == ErrorKind::NotFound => return Ok(result),
        Err(error) => return Err(format!("migration_recovery_scan_failed: {error}")),
    };
    for entry in entries {
        let entry = entry.map_err(|e| format!("migration_recovery_scan_failed: {e}"))?;
        if !entry
            .file_type()
            .map_err(|e| format!("migration_recovery_scan_failed: {e}"))?
            .is_dir()
        {
            continue;
        }
        let path = entry.path();
        let data = match fs::read(path.join("journal.json")) {
            Ok(data) => data,
            Err(e) if e.kind() == ErrorKind::NotFound => continue,
            Err(e) => return Err(format!("migration_journal_read_failed: {e}")),
        };
        let state: Journal = serde_json::from_slice(&data)
            .map_err(|e| format!("migration_journal_read_failed: {e}"))?;
        match (state.schema_version, state.phase.as_str()) {
            (1, "completed" | "rolledBack") => result.settled.push(path),
            (
                1,
                "filesSwapping" | "settingsApplied" | "servicesStarting" | "credentialsApplied",
            ) => {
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

pub(super) fn write(path: &Path, phase: &str) -> Result<(), String> {
    let partial = path.with_extension("part");
    let body = serde_json::to_vec(&serde_json::json!({
        "schemaVersion": 1,
        "phase": phase,
        "updatedAt": chrono::Utc::now().to_rfc3339(),
    }))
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
