//! Mutating migration runs only after the caller stopped both services and
//! acquired the process-wide exclusive permit. A management child may live only
//! inside this interval. Never undo a decision to retire old delivery rights.
use super::{
    asset_swap::{self, Locations},
    attachment_retention, backup,
    coordinator::{read_json, validate_manifest_semantics, StagedImport},
    dpapi,
    journal::{self, LocalStep, Phase, Record},
};
use crate::{
    paths, runtime_config, runtime_credentials,
    runtime_services::{MigrationServices, RuntimeServiceKind},
    settings::{self, Settings},
    ui_state::{self, ChatUiPersistence},
};
use serde::{Deserialize, Serialize};
use serde_json::{json, Value};
use sha2::{Digest, Sha256};
use std::{
    collections::BTreeMap,
    fs,
    io::Write,
    path::{Path, PathBuf},
    sync::{Arc, Mutex},
};
use tauri::AppHandle;

const CHANGED: &str = "migration_state_changed";

#[derive(Serialize, Deserialize)]
struct Snapshot {
    settings: Settings,
    ui: ChatUiPersistence,
    secrets: BTreeMap<String, String>,
    im: Value,
}

#[derive(Serialize, Deserialize)]
struct Checkpoint {
    operation_id: String,
    backup_id: String,
    data_root: PathBuf,
    previous: Snapshot,
    next: Snapshot,
}

impl Checkpoint {
    fn seal(&self, area: &Path) -> Result<String, String> {
        let bytes = serde_json::to_vec(self).map_err(|_| "migration_snapshot_serialize_failed")?;
        let protected = dpapi::protect_current_user(&bytes)?;
        let path = area.join("snapshot.dpapi");
        let mut file = fs::OpenOptions::new()
            .write(true)
            .create_new(true)
            .open(&path)
            .map_err(|e| format!("migration_snapshot_create_failed: {e}"))?;
        file.write_all(&protected)
            .and_then(|_| file.sync_all())
            .map_err(|e| format!("migration_snapshot_write_failed: {e}"))?;
        drop(file);
        let saved = fs::read(path).map_err(|_| CHANGED)?;
        if dpapi::unprotect_current_user(&saved)? != bytes {
            return Err(CHANGED.into());
        }
        Ok(format!("{:x}", Sha256::digest(saved)))
    }

    fn read(root: &Path, record: &Record) -> Result<Self, String> {
        let area = record.area(root);
        journal::reject_link(&area)?;
        let path = area.join("snapshot.dpapi");
        journal::reject_link(&path)?;
        let bytes = fs::read(path).map_err(|_| CHANGED)?;
        if format!("{:x}", Sha256::digest(&bytes)) != record.snapshot_id {
            return Err(CHANGED.into());
        }
        let snapshot: Self =
            serde_json::from_slice(&dpapi::unprotect_current_user(&bytes)?).map_err(|_| CHANGED)?;
        if snapshot.operation_id != record.operation_id
            || snapshot.backup_id != record.backup_id
            || snapshot.data_root != paths::user_data_dir()
        {
            return Err(CHANGED.into());
        }
        Ok(snapshot)
    }

    fn check_local(&self, current: &Snapshot) -> Result<(), String> {
        // A keyring batch can have stopped between individual keys. Every
        // present or absent value must match one of this operation's two sides.
        if !on_either_side(
            &current.settings,
            &self.previous.settings,
            &self.next.settings,
        ) || !on_either_side(&current.ui, &self.previous.ui, &self.next.ui)
            || !secrets_match(&current.secrets, &self.previous.secrets, &self.next.secrets)
        {
            return Err(CHANGED.into());
        }
        Ok(())
    }
}

fn on_either_side<T: PartialEq>(value: T, old: T, new: T) -> bool {
    value == old || value == new
}

fn secrets_match(
    current: &BTreeMap<String, String>,
    old: &BTreeMap<String, String>,
    new: &BTreeMap<String, String>,
) -> bool {
    current
        .keys()
        .chain(old.keys())
        .chain(new.keys())
        .all(|key| on_either_side(current.get(key), old.get(key), new.get(key)))
}

fn require_ok(reply: &Value) -> Result<(), String> {
    if reply["status"] != "ok" {
        return Err("migration_operation_not_confirmed".into());
    }
    Ok(())
}

fn normalized_im(mut value: Value) -> Result<Value, String> {
    let credentials = value
        .get_mut("credentials")
        .and_then(Value::as_array_mut)
        .ok_or("migration_im_invalid")?;
    credentials.sort_by_cached_key(|c| {
        (
            c["im_type"].as_str().unwrap_or("").to_owned(),
            c["bind_id"].as_str().unwrap_or("").to_owned(),
        )
    });
    if !value["state"].is_object() {
        return Err("migration_im_state_unconfirmed".into());
    }
    Ok(json!({"credentials":value["credentials"], "state":value["state"]}))
}

fn backup_root(record: &Record, root: &Path) -> PathBuf {
    if record.review.is_some() {
        record.area(root).join("checkpoint")
    } else {
        paths::migration_backups_dir()
    }
}

pub(super) struct Host<'a, 's> {
    pub app: &'a AppHandle,
    pub services: &'a MigrationServices<'s>,
    pub settings: &'a Arc<Mutex<Settings>>,
}

impl Host<'_, '_> {
    fn local(&self, im: Value) -> Result<Snapshot, String> {
        let settings = settings::migration_read_settings()?;
        if settings != settings::migration_snapshot(self.settings)? {
            return Err(CHANGED.into());
        }
        Ok(Snapshot {
            settings,
            ui: ui_state::migration_snapshot(self.app)?,
            secrets: runtime_config::migration_snapshot_managed_secrets()?,
            im,
        })
    }

    fn verify_local(&self, expected: &Snapshot) -> Result<(), String> {
        let actual = self.local(Value::Null)?;
        if actual.settings != expected.settings
            || actual.ui != expected.ui
            || actual.secrets != expected.secrets
        {
            return Err(CHANGED.into());
        }
        Ok(())
    }

    async fn finish_manager<T>(&self, result: Result<T, String>) -> Result<T, String> {
        self.services
            .stop(Some(self.app), RuntimeServiceKind::Bridge)
            .await?;
        result
    }

    pub async fn read_im(&self) -> Result<Value, String> {
        self.services.start_maintenance(Some(self.app)).await?;
        let value = self
            .services
            .migration_snapshot_im_credentials()
            .await
            .and_then(normalized_im);
        self.finish_manager(value).await
    }

    async fn prepare(
        &self,
        root: &Path,
        review: Option<String>,
        staged: &StagedImport,
    ) -> Result<(Record, Checkpoint), String> {
        let operation_id = journal::operation_id(root)?;
        if let Some(id) = &staged.source_backup {
            backup::check(&paths::migration_backups_dir(), id)?;
        }
        let local_operation = journal::local_operation(&operation_id, review.as_deref());
        runtime_credentials::require_validation_state()?;
        validate_manifest_semantics(&staged.manifest)?;
        let area = &staged.root;
        let staging = area.join("staging");
        if asset_swap::digest(&staging)?.as_ref() != Some(&staged.digest) {
            return Err(CHANGED.into());
        }
        let mut next = Snapshot {
            settings: read_json(&staging.join("state/settings.json"))?,
            ui: read_json(&staging.join("state/ui-continuity.json"))?,
            secrets: staged.runtime_secrets.clone(),
            im: staged.im_credentials.clone(),
        };
        if !next.im.is_object() || !next.im["credentials"].is_array() {
            return Err("migration_im_invalid".into());
        }
        let assets = staging.join("assets");
        fs::create_dir_all(&assets).map_err(|e| format!("migration_prepare_failed: {e}"))?;
        // Normalize the incoming last-session pointer against the incoming tree.
        if let Some(sid) = next.ui.last_chat_session_id.as_ref() {
            if !staged
                .manifest
                .entries
                .iter()
                .any(|e| e.path == format!("assets/sessions/{sid}.jsonl"))
            {
                next.ui = ChatUiPersistence::default();
            }
        }
        self.services.start_maintenance(Some(self.app)).await?;
        let captured = async {
            let im = normalized_im(self.services.migration_snapshot_im_credentials().await?)?;
            let inventory = self.services.read_migration_inventory().await?;
            let prepared = self
                .services
                .migration_post(
                    "prepare-local-work",
                    &json!({
                        "operationId":local_operation,"state":staged.im_credentials["state"]
                    }),
                )
                .await?;
            require_ok(&prepared)?;
            next.im["state"] = prepared["state"].clone();
            next.im = normalized_im(next.im.take())?;
            Ok((im, inventory))
        }
        .await;
        let (im, inventory) = self.finish_manager(captured).await?;
        let previous = self.local(im)?;
        next.settings
            .retain_local_update_preferences(&previous.settings);
        let data_root = paths::user_data_dir();
        attachment_retention::preserve(&data_root, &assets, &inventory)?;
        let steps = asset_swap::plan(&data_root, &assets)?;
        let save_dir = if review.is_some() {
            area.join("checkpoint")
        } else {
            paths::migration_backups_dir()
        };
        backup::create_latest(
            &save_dir,
            &previous.settings,
            &previous.ui,
            &previous.secrets,
            &previous.im,
            "beforeMigrationImport",
        )?;
        let backup_id = backup::identity(&save_dir)?;
        let snapshot = Checkpoint {
            operation_id: operation_id.clone(),
            backup_id: backup_id.clone(),
            data_root,
            previous,
            next,
        };
        let snapshot_id = snapshot.seal(area)?;
        let record = Record {
            schema_version: 2,
            operation_id,
            backup_id,
            snapshot_id,
            review,
            phase: Phase::Applying,
            steps,
            cursor: 0,
            moving: false,
            local_step: LocalStep::Files,
        };
        Ok((record, snapshot))
    }

    async fn replace_im(
        &self,
        operation_id: &str,
        mode: &str,
        target: &Value,
        expected: &Value,
    ) -> Result<(), String> {
        let result=self.services.migration_post("im-credentials/replace",&json!({
            "operationId":operation_id,"mode":mode,"credentials":target["credentials"],"state":target["state"]
        })).await?;
        require_ok(&result)?;
        if normalized_im(self.services.migration_snapshot_im_credentials().await?)? != *expected {
            return Err(CHANGED.into());
        }
        Ok(())
    }

    async fn apply(
        &self,
        root: &Path,
        record: &mut Record,
        snapshot: &Checkpoint,
        raw_im: &Value,
    ) -> Result<(), String> {
        record.move_files(root, &snapshot.data_root, false)?;
        let next = &snapshot.next;
        record.local_step = LocalStep::Settings;
        record.save(root)?;
        settings::migration_replace(self.app, self.settings, next.settings.clone())?;
        record.local_step = LocalStep::Ui;
        record.save(root)?;
        ui_state::migration_replace(self.app, next.ui.clone())?;
        record.local_step = LocalStep::Credentials;
        record.save(root)?;
        runtime_config::migration_replace_managed_secrets(&next.secrets)?;
        self.verify_local(next)?;
        record.local_step = LocalStep::Im;
        record.save(root)?;
        self.services.start_maintenance(Some(self.app)).await?;
        let result = async {
            self.services.migration_rebuild_memory_index().await?;
            self.replace_im(&record.local_operation(), "import", raw_im, &next.im)
                .await
        }
        .await;
        self.services
            .stop(Some(self.app), RuntimeServiceKind::Bridge)
            .await?;
        asset_swap::refreshed(&mut record.steps, &snapshot.data_root)?;
        record.cursor = record.steps.len();
        record.save(root)?;
        result?;
        self.verify_local(next)?;
        record.local_step = LocalStep::Verified;
        record.phase = Phase::Committing;
        record.save(root)
    }

    // This phase is intentionally roll-forward only. Once old work has been
    // retired there is no safe way to restore its previous execution rights.
    async fn settle(
        &self,
        root: &Path,
        record: &mut Record,
        snapshot: &Checkpoint,
    ) -> Result<usize, String> {
        self.verify_local(&snapshot.next)?;
        let area = record.area(root);
        let paths = Locations {
            active: &snapshot.data_root,
            staging: &area.join("staging/assets"),
            old: &area.join("old"),
        };
        if !paths.check(&record.steps, record.cursor)? {
            return Err(CHANGED.into());
        }
        self.services.start_maintenance(Some(self.app)).await?;
        let result = async {
            if normalized_im(self.services.migration_snapshot_im_credentials().await?)?
                != snapshot.next.im
            {
                return Err(CHANGED.into());
            }
            let result = self
                .services
                .migration_post(
                    "retire-local-work",
                    &json!({"operationId":record.local_operation()}),
                )
                .await?;
            require_ok(&result)?;
            result["pausedTasks"]
                .as_u64()
                .map(|n| n as usize)
                .ok_or_else(|| "migration_retire_not_confirmed".to_string())
        }
        .await;
        let count = self.finish_manager(result).await?;
        self.verify_local(&snapshot.next)?;
        record.phase = Phase::Completed;
        record.save(root)?;
        Ok(count)
    }

    pub async fn commit(
        &self,
        root: &Path,
        review: Option<String>,
        staged: &StagedImport,
    ) -> Result<usize, String> {
        let (mut record, snapshot) = self.prepare(root, review, staged).await?;
        record.save(root)?;
        if let Err(reason) = self
            .apply(root, &mut record, &snapshot, &staged.im_credentials)
            .await
        {
            // Reread durable intent, including a move whose acknowledgement
            // failed. If stopping the manager fails, do not touch any files.
            self.services
                .stop(Some(self.app), RuntimeServiceKind::Bridge)
                .await?;
            self.recover(root)
                .await
                .map_err(|e| format!("{reason}; migration_rollback_failed: {e}"))?;
            return Err(reason);
        }
        self.settle(root, &mut record, &snapshot).await
    }

    pub async fn recover(&self, root: &Path) -> Result<(), String> {
        let mut record = Record::read(root)?;
        if matches!(record.phase, Phase::Completed | Phase::RolledBack) {
            return Ok(());
        }
        let area = record.area(root);
        let snapshot = Checkpoint::read(root, &record)?;
        runtime_credentials::require_validation_state()?;
        backup::check(&backup_root(&record, root), &record.backup_id)?;
        if record.phase == Phase::Committing {
            self.settle(root, &mut record, &snapshot).await?;
            return Ok(());
        }
        snapshot.check_local(&self.local(Value::Null)?)?;
        let old = &snapshot.previous;
        let paths = Locations {
            active: &snapshot.data_root,
            staging: &area.join("staging/assets"),
            old: &area.join("old"),
        };
        record.cursor = paths.locate(
            &record.steps,
            record.cursor,
            record.moving,
            record.phase == Phase::RollingBack,
        )?;
        record.moving = false;
        record.phase = Phase::RollingBack;
        record.save(root)?;
        // Restore in reverse order. Every boundary is recorded before work,
        // and the next step acknowledges the preceding one after read-back.
        if record.local_step == LocalStep::Im {
            self.services.start_maintenance(Some(self.app)).await?;
            let result = async {
                let current =
                    normalized_im(self.services.migration_snapshot_im_credentials().await?)?;
                if !["credentials", "state"].iter().all(|key| {
                    on_either_side(&current[*key], &old.im[*key], &snapshot.next.im[*key])
                }) {
                    return Err(CHANGED.into());
                }
                self.replace_im(&record.local_operation(), "rollback", &old.im, &old.im)
                    .await?;
                Ok(())
            }
            .await;
            self.finish_manager(result).await?;
            asset_swap::refreshed(&mut record.steps, &snapshot.data_root)?;
            record.cursor = record.steps.len();
            record.local_step = LocalStep::Credentials;
            record.save(root)?;
        }
        if record.local_step == LocalStep::Credentials {
            runtime_config::migration_restore_managed_secrets(&old.secrets)?;
            record.local_step = LocalStep::Ui;
            record.save(root)?;
        }
        if record.local_step == LocalStep::Ui {
            ui_state::migration_restore(self.app, old.ui.clone())?;
            record.local_step = LocalStep::Settings;
            record.save(root)?;
        }
        if record.local_step == LocalStep::Settings {
            settings::migration_replace(self.app, self.settings, old.settings.clone())?;
            record.local_step = LocalStep::Files;
            record.save(root)?;
        }
        self.verify_local(old)?;
        record.move_files(root, &snapshot.data_root, true)?;
        self.verify_local(old)?;
        if record.review.is_some() {
            // A failed, explicit rescue of a legacy transaction returns to the
            // unresolved legacy state. It is not permission to open the store.
            let legacy: Value = read_json(&area.join("legacy.json"))?;
            if legacy["schemaVersion"] != 1
                || !matches!(
                    legacy["phase"].as_str(),
                    Some(
                        "filesSwapping"
                            | "settingsApplied"
                            | "servicesStarting"
                            | "credentialsApplied"
                    )
                )
            {
                return Err("migration_journal_read_failed".into());
            }
            return journal::write_json(&root.join("journal.json"), &legacy);
        }
        record.phase = Phase::RolledBack;
        record.save(root)
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn partial_keyring_restore_recognizes_a_third_value_and_lost_unrelated_keys() {
        let map = |pairs: &[(&str, &str)]| {
            pairs
                .iter()
                .map(|(k, v)| (k.to_string(), v.to_string()))
                .collect::<BTreeMap<_, _>>()
        };
        let before = map(&[("one", "a"), ("two", "b")]);
        let after = map(&[("one", "c"), ("three", "d")]);
        assert!(secrets_match(
            &map(&[("one", "c"), ("two", "b")]),
            &before,
            &after
        ));
        assert!(!secrets_match(&map(&[("one", "x")]), &before, &after));
        assert!(!secrets_match(
            &map(&[("one", "a"), ("foreign", "value")]),
            &before,
            &after
        ));
        assert!(!secrets_match(&BTreeMap::new(), &before, &after));
    }

    #[test]
    fn missing_im_state_cannot_authorize_rollback() {
        assert!(normalized_im(json!({"credentials":[]})).is_err());
        assert!(normalized_im(json!({"credentials":[],"state":{}})).is_ok());
    }
}
