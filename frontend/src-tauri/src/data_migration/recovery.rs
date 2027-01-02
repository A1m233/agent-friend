//! The recovery window must be usable without a Bridge. Its confirmation is
//! scoped to one unchanged operation, destination and verified local backup.
use super::{
    asset_swap, backup,
    coordinator::{take_secret_json, MigrationCoordinator, StagedImport},
    journal, session_assets,
};
use crate::{paths, runtime_config, settings, ui_state};
use serde::Serialize;
use serde_json::Value;
use sha2::{Digest, Sha256};
use std::{
    fs,
    path::{Path, PathBuf},
    sync::Arc,
};
use tauri::{AppHandle, Manager};

#[derive(Default)]
pub(super) struct State {
    checked: bool,
    reason: Option<&'static str>,
    selection: Option<Selection>,
}

impl State {
    pub fn block(&mut self, error: &str) {
        self.checked = true;
        self.reason = Some(classify(error));
        self.selection = None;
    }

    pub fn complete(&mut self) {
        self.checked = true;
        self.reason = None;
        self.selection = None;
    }

    pub fn take(&mut self, token: Option<String>) -> Result<Option<Selection>, String> {
        if self.reason.is_none() {
            return Err("migration_recovery_not_requested".into());
        }
        let chosen = match token {
            Some(token) if self.selection.as_ref().is_some_and(|s| s.token == token) => {
                self.selection.take()
            }
            Some(_) => return Err("migration_state_changed".into()),
            None => None,
        };
        self.checked = false;
        self.reason = None;
        self.selection = None;
        Ok(chosen)
    }
}

fn classify(reason: &str) -> &'static str {
    for key in [
        "migration_recovery_ambiguous",
        "migration_journal_unsupported",
        "migration_journal_read_failed",
        "migration_legacy_unconfirmed",
        "migration_backup_mismatch",
        "migration_state_changed",
    ] {
        if reason.starts_with(key) {
            return key;
        }
    }
    if reason.starts_with("settings") {
        return "settings_unavailable";
    }
    if reason.starts_with("maintenance_") || reason.starts_with("data_maintenance_") {
        return "data_busy";
    }
    "migration_recovery_failed"
}

#[derive(Default, Serialize)]
#[serde(rename_all = "camelCase")]
pub(crate) struct Status {
    checking: bool,
    blocked: bool,
    reason: Option<&'static str>,
    operation_id: Option<String>,
    backup: Option<backup::BackupMetadata>,
    restore_token: Option<String>,
}

pub(super) struct Selection {
    token: String,
    proof: Vec<u8>,
}

impl Selection {
    fn observe(app: &AppHandle, root: &Path) -> Result<Vec<u8>, String> {
        if !matches!(journal::Record::read(root),Err(reason) if reason=="migration_legacy_unconfirmed")
        {
            return Err("migration_state_changed".into());
        }
        let data = paths::user_data_dir();
        // Never put keyring material or stable fingerprints in a window event.
        let facts = serde_json::to_vec(&(
            journal::operation_id(root)?,
            asset_swap::digest(root)?,
            backup::identity(&paths::migration_backups_dir())?,
            asset_swap::contents(&data)?,
            asset_swap::digest(&data.join("im_credentials"))?,
            asset_swap::digest(&data.join("im_state.json"))?,
            settings::migration_read_settings()?,
            ui_state::migration_snapshot(app)?,
            runtime_config::migration_snapshot_managed_secrets()?,
        ))
        .map_err(|_| "migration_snapshot_failed")?;
        Ok(Sha256::digest(facts).to_vec())
    }

    pub fn stage(self, app: &AppHandle, root: &Path) -> Result<(String, StagedImport), String> {
        if self.proof != Self::observe(app, root)? {
            return Err("migration_state_changed".into());
        }
        let review = format!("{:016x}", rand::random::<u64>());
        let area = root.join(format!("review-{review}"));
        fs::create_dir(&area).map_err(|e| format!("migration_recovery_prepare_failed: {e}"))?;
        let bytes =
            fs::read(root.join("journal.json")).map_err(|_| "migration_journal_read_failed")?;
        let legacy: Value =
            serde_json::from_slice(&bytes).map_err(|_| "migration_journal_read_failed")?;
        journal::write_json(&area.join("legacy.json"), &legacy)?;
        let staging = area.join("staging");
        fs::create_dir(&staging).map_err(|e| format!("migration_recovery_prepare_failed: {e}"))?;
        let mut source = backup::extract_latest(&staging)?;
        session_assets::check_pairs(&staging.join("assets/sessions"))?;
        Ok((
            review,
            StagedImport {
                root: area,
                manifest: source.manifest,
                runtime_secrets: take_secret_json(&mut source.secrets, "secrets/runtime.json")?,
                im_credentials: take_secret_json(&mut source.secrets, "secrets/im.json")?,
                digest: asset_swap::digest(&staging)?.ok_or("migration_staging_missing")?,
                source_backup: None,
            },
        ))
    }
}

pub(super) fn status(app: &AppHandle) -> Result<Status, String> {
    if !cfg!(windows) {
        return Ok(Status::default());
    }
    let coordinator = app.state::<Arc<MigrationCoordinator>>();
    let (checked, reason) = {
        let state = coordinator
            .recovery
            .lock()
            .map_err(|_| "migration_state_unavailable")?;
        (state.checked, state.reason)
    };
    if checked && reason.is_none() {
        return Ok(Status::default());
    }
    let pending = journal::scan(&paths::migration_work_dir()).map(|v| v.pending);
    let blocked = reason.is_some() || !matches!(pending, Ok(None));
    let mut result = Status {
        checking: !checked,
        blocked,
        reason,
        ..Status::default()
    };
    if !checked || !blocked {
        return Ok(result);
    }
    result.backup = backup::latest_metadata().ok().flatten();
    if let Ok(Some(root)) = pending {
        result.operation_id = journal::operation_id(&root).ok();
        if reason == Some("migration_legacy_unconfirmed")
            && result.backup.is_some()
            && result.operation_id.is_some()
        {
            let mut state = coordinator
                .recovery
                .lock()
                .map_err(|_| "migration_state_unavailable")?;
            if state.reason != reason {
                return Err("migration_state_changed".into());
            }
            if state.selection.is_none() {
                if let Ok(proof) = Selection::observe(app, &root) {
                    state.selection = Some(Selection {
                        token: format!("{:032x}", rand::random::<u128>()),
                        proof,
                    });
                }
            }
            result.restore_token = state.selection.as_ref().map(|s| s.token.clone());
        }
    }
    Ok(result)
}

/// A cancelled preflight holds decrypted files. Only remove directories that
/// contain precisely the extraction area, never interrupted recovery evidence.
pub(super) fn cleanup_cancelled_preflights(work: &Path) {
    let Ok(entries) = fs::read_dir(work) else {
        return;
    };
    for entry in entries.flatten() {
        let op = entry.path();
        if journal::operation_id(&op).is_err() || journal::reject_link(&op).is_err() {
            continue;
        }
        let Ok(mut items) = fs::read_dir(&op) else {
            continue;
        };
        let Some(Ok(staging)) = items.next() else {
            continue;
        };
        if items.next().is_none()
            && staging.file_name() == "staging"
            && journal::reject_link(&staging.path()).is_ok()
            && fs::remove_dir_all(staging.path()).is_ok()
        {
            let _ = fs::remove_dir(&op);
        }
    }
}

pub(super) fn cleanup(settled: Vec<PathBuf>) {
    for root in settled {
        // User-selected v1 rescue keeps both the pre-rescue checkpoint and
        // the entire legacy incident. Routine cleanup may not remove either.
        let Ok(id) = journal::operation_id(&root) else {
            continue;
        };
        let archive = paths::migration_backups_dir();
        if fs::create_dir_all(&archive).is_err() {
            continue;
        }
        let Ok(bytes) = fs::read(root.join("journal.json")) else {
            continue;
        };
        let Ok(header) = serde_json::from_slice::<Value>(&bytes) else {
            continue;
        };
        if !matches!(header["phase"].as_str(), Some("completed" | "rolledBack")) {
            continue;
        }
        let reviewed = match header["schemaVersion"].as_u64() {
            Some(1) => false,
            Some(2) => match journal::Record::read(&root) {
                Ok(record) => record.review.is_some(),
                Err(_) => continue,
            },
            _ => continue,
        };
        let dest = if reviewed {
            archive.join(format!("preserved-{id}"))
        } else {
            // Move an entire settled transaction out of the startup scan
            // first. If interrupted, cleanup cannot strand old/ sans journal.
            archive.join(format!(".cleanup-{id}-{:016x}", rand::random::<u64>()))
        };
        if matches!(dest.try_exists(), Ok(false)) && fs::rename(&root, &dest).is_ok() && !reviewed {
            let _ = fs::remove_dir_all(dest);
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn cleanup_discards_only_cancelled_preflight_not_legacy_recovery_evidence() {
        let work = std::env::temp_dir().join(format!("af-staging-{:016x}", rand::random::<u64>()));
        let candidate = work.join("1797534000123-123456789abcdef0");
        let protected = work.join("1797534000124-123456789abcdef1");
        fs::create_dir_all(candidate.join("staging")).unwrap();
        fs::create_dir_all(protected.join("staging")).unwrap();
        fs::write(protected.join("journal.json"), "incomplete").unwrap();
        cleanup_cancelled_preflights(&work);
        assert!(!candidate.join("staging").exists());
        assert!(protected.join("staging").exists());
        fs::remove_dir_all(work).unwrap();
    }
    #[test]
    fn confirmation_is_single_use_and_never_available_for_a_normal_launch() {
        let mut state = State::default();
        assert!(state.take(None).is_err());
        state.block("migration_legacy_unconfirmed");
        state.selection = Some(Selection {
            token: "selected".to_owned(),
            proof: vec![0],
        });
        assert!(state.take(Some("stale".to_owned())).is_err());
        assert!(state.take(Some("selected".to_owned())).unwrap().is_some());
        assert!(state.take(Some("selected".to_owned())).is_err());
    }

    #[test]
    fn recovery_reasons_never_include_paths_or_secrets() {
        assert_eq!(
            classify("migration_journal_read_failed: private"),
            "migration_journal_read_failed"
        );
        assert_eq!(classify("unknown: private"), "migration_recovery_failed");
    }
}
