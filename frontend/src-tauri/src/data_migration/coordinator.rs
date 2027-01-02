use super::{
    archive::{self, ArchivePayload, ArchiveSource},
    asset_swap, backup, crypto, disk, inventory, journal,
    model::{AssetGroup, Manifest},
    recovery, session_assets,
    transaction::Host,
};
use crate::{
    maintenance, paths, runtime_config,
    runtime_services::{MigrationServices, RuntimeServiceKind, RuntimeServiceSupervisor},
    settings::{self, Settings},
    ui_state,
};
use serde::{Deserialize, Serialize};
use std::{
    collections::{BTreeMap, HashMap},
    fs,
    path::{Path, PathBuf},
    sync::Arc,
    time::Duration,
};
use tauri::{AppHandle, Emitter, Manager, State};
use tokio::sync::Mutex;

pub struct MigrationCoordinator {
    operation: Mutex<()>,
    staged: Mutex<HashMap<String, StagedImport>>,
    pub(super) recovery: std::sync::Mutex<recovery::State>,
}

pub(super) struct StagedImport {
    pub root: PathBuf,
    pub manifest: Manifest,
    pub runtime_secrets: BTreeMap<String, String>,
    pub im_credentials: serde_json::Value,
    pub digest: String,
    pub source_backup: Option<String>,
}

impl MigrationCoordinator {
    /// Keep a settings-selected file stable while export/backup snapshots it or
    /// an import replaces the managed asset tree.
    pub(crate) fn sound_asset_update_guard(
        &self,
    ) -> Result<tokio::sync::MutexGuard<'_, ()>, String> {
        let guard = self
            .operation
            .try_lock()
            .map_err(|_| "正在备份或迁移数据，请稍后更换提示音".to_string())?;
        journal::require_settled(&paths::migration_work_dir())?;
        Ok(guard)
    }
}

impl Default for MigrationCoordinator {
    fn default() -> Self {
        Self {
            operation: Mutex::new(()),
            staged: Mutex::new(HashMap::new()),
            recovery: std::sync::Mutex::new(recovery::State::default()),
        }
    }
}

#[derive(Serialize)]
#[serde(rename_all = "camelCase")]
pub struct MigrationInventory {
    pub file_count: usize,
    pub total_bytes: u64,
    pub session_file_count: usize,
    pub attachment_file_count: usize,
    pub memory_file_count: usize,
    pub persona_file_count: usize,
    pub user_model_file_count: usize,
    pub managed_credential_count: usize,
    pub im_credential_count: usize,
    pub semantic_memory_count: usize,
    pub episodic_memory_count: usize,
    pub persona_modified: bool,
    pub has_meaningful_data: bool,
}

#[derive(Default, Deserialize)]
#[serde(rename_all = "camelCase")]
struct BridgeMigrationInventory {
    sessions: usize,
    semantic_memories: usize,
    episodic_memories: usize,
    persona_modified: bool,
    im_credentials: usize,
}

#[derive(Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct ExportMigrationPayload {
    pub output_path: String,
}

#[derive(Serialize)]
#[serde(rename_all = "camelCase")]
pub struct ExportMigrationResult {
    pub restore_warning: Option<String>,
    pub transfer_code: String,
    pub output_path: String,
    pub manifest: Manifest,
}

#[derive(Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct PreflightMigrationPayload {
    pub input_path: String,
    pub transfer_code: String,
}

#[derive(Serialize)]
#[serde(rename_all = "camelCase")]
pub struct PreflightMigrationResult {
    pub operation_id: String,
    pub manifest: Manifest,
    pub destination: MigrationInventory,
}

#[derive(Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct CommitMigrationPayload {
    pub operation_id: String,
}

#[derive(Clone, Serialize)]
#[serde(rename_all = "camelCase")]
pub struct MigrationAssetResult {
    pub group: String,
    pub status: String,
    pub item_count: usize,
    pub message: String,
}

#[derive(Clone, Serialize)]
#[serde(rename_all = "camelCase")]
pub struct MigrationCommitResult {
    pub paused_tasks: usize,
    pub completed_at: String,
    pub assets: Vec<MigrationAssetResult>,
}

#[tauri::command]
pub async fn get_migration_inventory(
    app: AppHandle,
    supervisor: State<'_, Arc<RuntimeServiceSupervisor>>,
    settings_state: State<'_, Arc<std::sync::Mutex<Settings>>>,
) -> Result<MigrationInventory, String> {
    ensure_supported_platform()?;
    let _permit = maintenance::admit()?;
    let bridge_inventory = read_bridge_inventory(&app, &supervisor).await?;
    let settings_modified = settings::migration_snapshot(&settings_state)? != Settings::default();
    inventory_snapshot(Some(bridge_inventory), settings_modified)
}

#[tauri::command]
pub async fn export_migration_package(
    app: AppHandle,
    payload: ExportMigrationPayload,
) -> Result<ExportMigrationResult, String> {
    // The background worker owns the admission permit even if a webview closes.
    tauri::async_runtime::spawn(export_owned(app, payload))
        .await
        .map_err(|e| format!("migration_export_task_failed: {e}"))?
}

async fn export_owned(
    app: AppHandle,
    payload: ExportMigrationPayload,
) -> Result<ExportMigrationResult, String> {
    let coordinator = app.state::<Arc<MigrationCoordinator>>();
    let supervisor = app.state::<Arc<RuntimeServiceSupervisor>>();
    let settings_state = app.state::<Arc<std::sync::Mutex<Settings>>>();
    ensure_supported_platform()?;
    maintenance::check_open()?;
    let _operation = coordinator
        .operation
        .try_lock()
        .map_err(|_| "migration_operation_in_progress".to_string())?;
    let output = PathBuf::from(&payload.output_path);
    if output.extension().and_then(|value| value.to_str()) != Some("agentfriend-transfer") {
        return Err("migration_output_extension_invalid".to_string());
    }
    let session = Session::begin(&app, &supervisor, false).await?;
    let result: Result<ExportMigrationResult, String> = async {
        let host = session.host(&settings_state);
        let im_credentials = host.read_im().await?;
        let settings = settings::migration_read_settings()?;
        if settings != settings::migration_snapshot(&settings_state)? {
            return Err("migration_state_changed".to_string());
        }
        let ui_continuity = ui_state::migration_snapshot(&app)?;
        let runtime_secrets = runtime_config::migration_snapshot_managed_secrets()?;
        let transfer_code = crypto::generate_transfer_code()?;
        let code_for_export = transfer_code.clone();
        let output_for_export = output.clone();
        let export_result = tokio::task::spawn_blocking(move || {
            let file_name = output_for_export
                .file_name()
                .and_then(|value| value.to_str())
                .ok_or_else(|| "migration_output_path_invalid".to_string())?;
            let candidate = output_for_export.with_file_name(format!(
                ".{file_name}.{:016x}.candidate",
                rand::random::<u64>()
            ));
            let mut sources = inventory::collect_backup_assets()?;
            sources.push(json_source(
                "state/settings.json",
                AssetGroup::Settings,
                &settings,
            )?);
            sources.push(json_source(
                "state/ui-continuity.json",
                AssetGroup::UiContinuity,
                &ui_continuity,
            )?);
            sources.push(json_source(
                "secrets/runtime.json",
                AssetGroup::RuntimeCredentials,
                &runtime_secrets,
            )?);
            sources.push(json_source(
                "secrets/im.json",
                AssetGroup::ImCredentials,
                &im_credentials,
            )?);
            let mut manifest = None;
            let encrypted = crypto::encrypt_with(&candidate, &code_for_export, |writer| {
                manifest = Some(archive::create_archive(writer, &sources)?);
                Ok(())
            });
            if let Err(error) = encrypted {
                let _ = fs::remove_file(&candidate);
                return Err(error);
            }
            let manifest = manifest.ok_or_else(|| "migration_manifest_missing".to_string())?;
            let mut verified = None;
            let verification = crypto::decrypt_with(&candidate, &code_for_export, |reader| {
                verified = Some(archive::verify_archive(reader)?);
                Ok(())
            });
            if let Err(error) = verification {
                let _ = fs::remove_file(&candidate);
                return Err(error);
            }
            if verified.as_ref() != Some(&manifest) {
                let _ = fs::remove_file(&candidate);
                return Err("migration_export_verification_failed".to_string());
            }
            if let Err(error) = replace_verified_file(&candidate, &output_for_export) {
                let _ = fs::remove_file(&candidate);
                return Err(error);
            }
            Ok(manifest)
        })
        .await
        .map_err(|error| format!("migration_export_task_failed: {error}"))
        .and_then(|result| result);

        Ok(ExportMigrationResult {
            transfer_code,
            output_path: output.to_string_lossy().into_owned(),
            manifest: export_result?,
            restore_warning: None,
        })
    }
    .await;
    let restore = session.finish(true).await;
    let mut exported = result?;
    exported.restore_warning = restore.err();
    Ok(exported)
}

#[tauri::command]
pub async fn preflight_migration_package(
    app: AppHandle,
    coordinator: State<'_, Arc<MigrationCoordinator>>,
    supervisor: State<'_, Arc<RuntimeServiceSupervisor>>,
    settings_state: State<'_, Arc<std::sync::Mutex<Settings>>>,
    payload: PreflightMigrationPayload,
) -> Result<PreflightMigrationResult, String> {
    preflight(app, coordinator, supervisor, settings_state, Some(payload)).await
}

#[tauri::command]
pub async fn preflight_latest_migration_backup(
    app: AppHandle,
    coordinator: State<'_, Arc<MigrationCoordinator>>,
    supervisor: State<'_, Arc<RuntimeServiceSupervisor>>,
    settings_state: State<'_, Arc<std::sync::Mutex<Settings>>>,
) -> Result<PreflightMigrationResult, String> {
    preflight(app, coordinator, supervisor, settings_state, None).await
}

async fn preflight(
    app: AppHandle,
    coordinator: State<'_, Arc<MigrationCoordinator>>,
    supervisor: State<'_, Arc<RuntimeServiceSupervisor>>,
    settings_state: State<'_, Arc<std::sync::Mutex<Settings>>>,
    package: Option<PreflightMigrationPayload>,
) -> Result<PreflightMigrationResult, String> {
    ensure_supported_platform()?;
    let _permit = maintenance::admit()?;
    let _operation = coordinator
        .operation
        .try_lock()
        .map_err(|_| "migration_operation_in_progress".to_string())?;
    journal::require_settled(&paths::migration_work_dir())?;
    let operation_id = format!(
        "{}-{:016x}",
        chrono::Utc::now().timestamp_millis(),
        rand::random::<u64>()
    );
    let root = paths::migration_work_dir().join(&operation_id);
    let staging = root.join("staging");
    fs::create_dir_all(paths::migration_work_dir())
        .map_err(|e| format!("migration_work_create_failed: {e}"))?;
    fs::create_dir(&root).map_err(|e| format!("migration_staging_create_failed: {e}"))?;
    fs::create_dir(&staging).map_err(|e| format!("migration_staging_create_failed: {e}"))?;
    let result: Result<PreflightMigrationResult, String> = async {
        let (mut extracted, source_backup) = tokio::task::spawn_blocking(move || {
            if let Some(payload) = package {
                let mut extracted = None;
                crypto::decrypt_with(
                    Path::new(&payload.input_path),
                    &payload.transfer_code,
                    |reader| {
                        extracted = Some(archive::extract_migration_archive(reader, &staging)?);
                        Ok(())
                    },
                )?;
                Ok::<_, String>((extracted.ok_or("migration_manifest_missing")?, None))
            } else {
                let original = backup::identity(&paths::migration_backups_dir())?;
                Ok((backup::extract_latest(&staging)?, Some(original)))
            }
        })
        .await
        .map_err(|e| format!("migration_preflight_task_failed: {e}"))??;
        let imported_secrets = take_secret_json(&mut extracted.secrets, "secrets/runtime.json")?;
        let imported_im = take_secret_json(&mut extracted.secrets, "secrets/im.json")?;
        let manifest = extracted.manifest;
        validate_manifest_semantics(&manifest)?;
        session_assets::check_pairs(&root.join("staging/assets/sessions"))?;
        let digest =
            asset_swap::digest(&root.join("staging"))?.ok_or("migration_staging_missing")?;
        let bridge_inventory = read_bridge_inventory(&app, &supervisor).await?;
        let settings_modified =
            settings::migration_snapshot(&settings_state)? != Settings::default();
        let destination = inventory_snapshot(Some(bridge_inventory), settings_modified)?;
        disk::ensure_available_space(&paths::user_data_dir(), destination.total_bytes)?;
        let mut staged = coordinator.staged.lock().await;
        for (_, previous) in staged.drain() {
            let _ = fs::remove_dir_all(previous.root);
        }
        staged.insert(
            operation_id.clone(),
            StagedImport {
                root: root.clone(),
                manifest: manifest.clone(),
                runtime_secrets: imported_secrets,
                im_credentials: imported_im,
                digest,
                source_backup,
            },
        );
        Ok(PreflightMigrationResult {
            operation_id,
            manifest,
            destination,
        })
    }
    .await;
    if result.is_err() {
        let _ = fs::remove_dir_all(root);
    }
    result
}

#[tauri::command]
pub async fn commit_migration_package(
    app: AppHandle,
    coordinator: State<'_, Arc<MigrationCoordinator>>,
    supervisor: State<'_, Arc<RuntimeServiceSupervisor>>,
    settings_state: State<'_, Arc<std::sync::Mutex<Settings>>>,
    payload: CommitMigrationPayload,
) -> Result<MigrationCommitResult, String> {
    ensure_supported_platform()?;
    maintenance::check_open()?;
    let _operation = coordinator
        .operation
        .try_lock()
        .map_err(|_| "migration_operation_in_progress".to_string())?;
    let staged = coordinator
        .staged
        .lock()
        .await
        .remove(&payload.operation_id)
        .ok_or_else(|| "migration_operation_not_found".to_string())?;
    let session = Session::begin(&app, &supervisor, false).await?;
    let result = session
        .host(&settings_state)
        .commit(&staged.root, None, &staged)
        .await;
    if result.is_ok() {
        maintenance::block();
    }
    let stop = session.finish(result.is_err()).await;
    let paused = result?;
    stop?;
    let mut commit_result = build_commit_result(
        &staged.manifest,
        &staged.runtime_secrets,
        &staged.im_credentials,
    );
    commit_result.paused_tasks = paused;
    persist_result(&app, &commit_result);
    restart_after_response(app);
    Ok(commit_result)
}

fn persist_result(app: &AppHandle, result: &MigrationCommitResult) {
    if let Err(error) = serde_json::to_value(result)
        .map_err(|e| format!("migration_result_serialize_failed: {e}"))
        .and_then(|value| ui_state::set_migration_result(app, value))
    {
        log::warn!("migration: result persistence failed: {error}");
    }
}

fn restart_after_response(app: AppHandle) {
    tauri::async_runtime::spawn(async move {
        tokio::time::sleep(Duration::from_millis(500)).await;
        app.restart();
    });
}

#[tauri::command]
pub fn get_latest_migration_backup() -> Result<Option<backup::BackupMetadata>, String> {
    ensure_supported_platform()?;
    backup::latest_metadata()
}

#[tauri::command]
pub async fn delete_latest_migration_backup(
    coordinator: State<'_, Arc<MigrationCoordinator>>,
) -> Result<(), String> {
    ensure_supported_platform()?;
    maintenance::check_open()?;
    let _operation = coordinator
        .operation
        .try_lock()
        .map_err(|_| "migration_operation_in_progress".to_string())?;
    journal::require_settled(&paths::migration_work_dir())?;
    backup::delete_latest()
}

#[tauri::command]
pub fn get_last_migration_result(app: AppHandle) -> Result<Option<serde_json::Value>, String> {
    ui_state::migration_result(&app)
}

#[tauri::command]
pub fn clear_last_migration_result(app: AppHandle) -> Result<(), String> {
    let _permit = maintenance::admit()?;
    ui_state::clear_migration_result(&app)
}

#[cfg(target_os = "windows")]
fn ensure_supported_platform() -> Result<(), String> {
    Ok(())
}

#[cfg(not(target_os = "windows"))]
fn ensure_supported_platform() -> Result<(), String> {
    Err("migration_platform_unsupported: Windows is required".to_string())
}

/// Order: coordinator -> desktop writers -> service operations -> process lock.
/// The ordinary workers are fully stopped before we ask for process exclusivity.
struct Session<'a> {
    app: &'a AppHandle,
    services: MigrationServices<'a>,
    exclusive: maintenance::Exclusive,
    permit: maintenance::Maintenance,
    wanted: [bool; 2],
    recovering: bool,
}

async fn resume(
    app: &AppHandle,
    services: &MigrationServices<'_>,
    wanted: [bool; 2],
) -> Result<(), String> {
    journal::require_settled(&paths::migration_work_dir())?;
    for (kind, wanted) in [RuntimeServiceKind::Bridge, RuntimeServiceKind::Voice]
        .into_iter()
        .zip(wanted)
    {
        if wanted && services.snapshot(kind).await.desired {
            services.start(Some(app), kind).await?;
        }
    }
    Ok(())
}

impl<'a> Session<'a> {
    async fn begin(
        app: &'a AppHandle,
        supervisor: &'a RuntimeServiceSupervisor,
        recovery: bool,
    ) -> Result<Self, String> {
        let permit = if recovery {
            maintenance::begin_recovery()?
        } else {
            maintenance::begin()?
        };
        let services = supervisor.reserve_data_migration().await;
        if !recovery {
            if let Err(error) = journal::require_settled(&paths::migration_work_dir()) {
                mark_startup_blocked(app, &error);
                return Err(error);
            }
        }
        let mut wanted = [false; 2];
        for (i, kind) in [RuntimeServiceKind::Voice, RuntimeServiceKind::Bridge]
            .into_iter()
            .enumerate()
        {
            let desired = services.snapshot(kind).await.desired;
            if let Err(error) = services.stop(Some(app), kind).await {
                drop(permit);
                // Only services whose shutdown was actually confirmed may restart.
                if !recovery {
                    let _ = resume(app, &services, wanted).await;
                }
                return Err(error);
            }
            wanted[1 - i] = desired;
        }
        let exclusive = match maintenance::exclusive() {
            Ok(value) => value,
            Err(error) => {
                drop(permit);
                if !recovery {
                    let _ = resume(app, &services, wanted).await;
                }
                return Err(error);
            }
        };
        Ok(Self {
            app,
            services,
            exclusive,
            permit,
            wanted,
            recovering: recovery,
        })
    }

    fn host<'b>(&'b self, settings: &'b Arc<std::sync::Mutex<Settings>>) -> Host<'b, 'a> {
        Host {
            app: self.app,
            services: &self.services,
            settings,
        }
    }

    async fn finish(self, restore: bool) -> Result<(), String> {
        let result = self
            .services
            .stop(Some(self.app), RuntimeServiceKind::Bridge)
            .await
            .map(|_| ())
            .and_then(|_| journal::require_settled(&paths::migration_work_dir()));
        if let Err(error) = &result {
            maintenance::block();
            // The recovery caller publishes the more precise original cause.
            if !self.recovering {
                mark_startup_blocked(self.app, error);
            }
        }
        drop(self.exclusive);
        drop(self.permit);
        result?;
        if restore {
            resume(self.app, &self.services, self.wanted).await?;
        }
        Ok(())
    }
}

pub(crate) fn mark_startup_blocked(app: &AppHandle, error: &str) {
    let coordinator = app.state::<Arc<MigrationCoordinator>>();
    if let Ok(mut state) = coordinator.recovery.lock() {
        state.block(error);
    }
    let _ = app.emit("migration://recovery-required", ());
    let _ = app.emit("migration://recovery-changed", ());
}

pub(crate) fn mark_startup_complete(app: &AppHandle) {
    let coordinator = app.state::<Arc<MigrationCoordinator>>();
    if let Ok(mut state) = coordinator.recovery.lock() {
        state.complete();
    }
    let _ = app.emit("migration://recovery-changed", ());
}

pub async fn recover_incomplete_transaction(
    app: &AppHandle,
    supervisor: &RuntimeServiceSupervisor,
    settings_state: &Arc<std::sync::Mutex<Settings>>,
) -> Result<bool, String> {
    if !cfg!(windows) {
        return Ok(false);
    }
    let coordinator = app.state::<Arc<MigrationCoordinator>>();
    let _operation = coordinator.operation.lock().await;
    let result = recover(app, supervisor, settings_state, None).await?;
    recovery::cleanup_cancelled_preflights(&paths::migration_work_dir());
    Ok(result)
}

async fn recover(
    app: &AppHandle,
    supervisor: &RuntimeServiceSupervisor,
    settings: &Arc<std::sync::Mutex<Settings>>,
    selected: Option<recovery::Selection>,
) -> Result<bool, String> {
    let work = paths::migration_work_dir();
    let seen = journal::scan(&work)?;
    if seen.pending.is_none() && selected.is_none() {
        recovery::cleanup(seen.settled);
        return Ok(false);
    }
    let session = Session::begin(app, supervisor, true).await?;
    let result: Result<bool, String> = async {
        let root = journal::scan(&work)?
            .pending
            .ok_or("migration_state_changed")?;
        if Some(&root) != seen.pending.as_ref() {
            return Err("migration_state_changed".to_owned());
        }
        let host = session.host(settings);
        if let Some(selection) = selected {
            let (review, staged) = selection.stage(app, &root)?;
            let paused = host.commit(&root, Some(review), &staged).await?;
            let mut summary = build_commit_result(
                &staged.manifest,
                &staged.runtime_secrets,
                &staged.im_credentials,
            );
            summary.paused_tasks = paused;
            persist_result(app, &summary);
        } else {
            host.recover(&root).await?;
        }
        journal::require_settled(&work)?;
        recovery::cleanup(journal::scan(&work)?.settled);
        Ok(true)
    }
    .await;
    let stop = session.finish(false).await;
    let recovered = result?;
    stop?;
    Ok(recovered)
}

#[tauri::command]
pub async fn get_migration_recovery_status(app: AppHandle) -> Result<recovery::Status, String> {
    recovery::status(&app)
}

async fn review(app: AppHandle, restore_token: Option<String>) -> Result<recovery::Status, String> {
    ensure_supported_platform()?;
    let coordinator = app.state::<Arc<MigrationCoordinator>>();
    let _operation = coordinator
        .operation
        .try_lock()
        .map_err(|_| "migration_operation_in_progress")?;
    let selection = coordinator
        .recovery
        .lock()
        .map_err(|_| "migration_state_unavailable")?
        .take(restore_token)?;
    let supervisor = app.state::<Arc<RuntimeServiceSupervisor>>();
    let settings = app.state::<Arc<std::sync::Mutex<Settings>>>();
    let result = async {
        settings::migration_read_settings()?;
        let recovered = recover(&app, &supervisor, &settings, selection).await?;
        if !recovered {
            // A prior stop or stale external writer can block startup even
            // without a journal. Confirm it is gone before offering restart.
            Session::begin(&app, &supervisor, true)
                .await?
                .finish(false)
                .await?;
        }
        Ok::<(), String>(())
    }
    .await;
    if let Err(error) = result {
        mark_startup_blocked(&app, &error);
    } else {
        maintenance::block();
        mark_startup_complete(&app);
        restart_after_response(app.clone());
    }
    recovery::status(&app)
}

#[tauri::command]
pub async fn retry_migration_recovery(app: AppHandle) -> Result<recovery::Status, String> {
    review(app, None).await
}

#[tauri::command]
pub async fn restore_confirmed_migration_backup(
    app: AppHandle,
    restore_token: String,
) -> Result<recovery::Status, String> {
    review(app, Some(restore_token)).await
}

pub(super) fn take_secret_json<T: for<'de> Deserialize<'de>>(
    secrets: &mut HashMap<String, Vec<u8>>,
    path: &str,
) -> Result<T, String> {
    let bytes = secrets
        .remove(path)
        .ok_or_else(|| format!("migration_secret_missing: {path}"))?;
    serde_json::from_slice(&bytes).map_err(|error| format!("migration_secret_invalid: {error}"))
}

fn inventory_snapshot(
    bridge: Option<BridgeMigrationInventory>,
    settings_modified: bool,
) -> Result<MigrationInventory, String> {
    let sources = inventory::collect_file_assets()?;
    let count = |group| {
        sources
            .iter()
            .filter(|source| source.group == group)
            .count()
    };
    let total_bytes = sources.iter().try_fold(0_u64, |sum, source| {
        let size = match &source.source {
            ArchivePayload::File(path) => path
                .metadata()
                .map_err(|e| format!("migration_asset_read_failed: {e}"))?
                .len(),
            ArchivePayload::Bytes(bytes) => bytes.len() as u64,
        };
        sum.checked_add(size)
            .ok_or("migration_asset_size_overflow".to_string())
    })?;
    let managed_credential_count = runtime_config::migration_snapshot_managed_secrets()?.len();
    let session_file_count = count(AssetGroup::Sessions);
    let attachment_file_count = count(AssetGroup::Attachments);
    let memory_file_count = count(AssetGroup::Memory);
    let persona_file_count = count(AssetGroup::Persona);
    let user_model_file_count = count(AssetGroup::UserAvatarModels);
    let file_count = sources.len();
    let bridge = bridge.unwrap_or_default();
    let cli_history_present = sources
        .iter()
        .any(|source| source.group == AssetGroup::CliHistory);
    let has_meaningful_data = bridge.sessions > 0
        || bridge.semantic_memories > 0
        || bridge.episodic_memories > 0
        || bridge.persona_modified
        || bridge.im_credentials > 0
        || settings_modified
        || attachment_file_count > 0
        || user_model_file_count > 0
        || count(AssetGroup::NotificationSounds) > 0
        || managed_credential_count > 0
        || cli_history_present;
    Ok(MigrationInventory {
        file_count,
        total_bytes,
        session_file_count,
        attachment_file_count,
        memory_file_count,
        persona_file_count,
        user_model_file_count,
        managed_credential_count,
        im_credential_count: bridge.im_credentials,
        semantic_memory_count: bridge.semantic_memories,
        episodic_memory_count: bridge.episodic_memories,
        persona_modified: bridge.persona_modified,
        has_meaningful_data,
    })
}

async fn read_bridge_inventory(
    app: &AppHandle,
    supervisor: &RuntimeServiceSupervisor,
) -> Result<BridgeMigrationInventory, String> {
    let value = supervisor.migration_inventory(Some(app)).await?;
    serde_json::from_value(value).map_err(|error| format!("migration_inventory_invalid: {error}"))
}

fn json_source(
    archive_path: &str,
    group: AssetGroup,
    value: &impl Serialize,
) -> Result<ArchiveSource, String> {
    Ok(ArchiveSource {
        source: ArchivePayload::Bytes(
            serde_json::to_vec(value)
                .map_err(|error| format!("migration_payload_serialize_failed: {error}"))?,
        ),
        archive_path: archive_path.to_string(),
        group,
    })
}

fn replace_verified_file(candidate: &Path, target: &Path) -> Result<(), String> {
    let previous = target.with_file_name(format!(
        ".{}.previous-{:016x}",
        target
            .file_name()
            .and_then(|value| value.to_str())
            .unwrap_or("migration-package"),
        rand::random::<u64>()
    ));
    if target.exists() {
        fs::rename(target, &previous)
            .map_err(|error| format!("migration_output_replace_prepare_failed: {error}"))?;
    }
    if let Err(error) = fs::rename(candidate, target) {
        if previous.exists() && !target.exists() {
            let _ = fs::rename(&previous, target);
        }
        return Err(format!("migration_output_replace_failed: {error}"));
    }
    let _ = fs::remove_file(previous);
    Ok(())
}

fn build_commit_result(
    manifest: &Manifest,
    imported_secrets: &BTreeMap<String, String>,
    imported_im: &serde_json::Value,
) -> MigrationCommitResult {
    let count = |group| {
        manifest
            .entries
            .iter()
            .filter(|entry| entry.group == group)
            .count()
    };
    let im_count = imported_im
        .get("credentials")
        .and_then(serde_json::Value::as_array)
        .map_or(0, Vec::len);
    let assets = [
        ("sessions", count(AssetGroup::Sessions), "历史会话已恢复"),
        (
            "attachments",
            count(AssetGroup::Attachments),
            "会话附件已恢复",
        ),
        (
            "memory",
            count(AssetGroup::Memory),
            "长期记忆已恢复并重建索引",
        ),
        (
            "persona",
            count(AssetGroup::Persona),
            "人格与内部状态已恢复",
        ),
        ("settings", count(AssetGroup::Settings), "持久设置已恢复"),
        (
            "notificationSounds",
            count(AssetGroup::NotificationSounds),
            "自定义提示音已恢复",
        ),
        (
            "userModels",
            count(AssetGroup::UserAvatarModels),
            "用户桌宠模型已恢复",
        ),
        (
            "apiCredentials",
            imported_secrets.len(),
            "API 凭据已写入系统凭证管理器",
        ),
        (
            "imCredentials",
            im_count,
            "QQ 本地凭据已按新设备重新加密；平台可用性将在连接时验证",
        ),
    ]
    .into_iter()
    .map(|(group, item_count, message)| MigrationAssetResult {
        group: group.to_string(),
        status: if item_count == 0 {
            "notPresent"
        } else {
            "success"
        }
        .to_string(),
        item_count,
        message: message.to_string(),
    })
    .collect();
    MigrationCommitResult {
        paused_tasks: 0,
        completed_at: chrono::Utc::now().to_rfc3339(),
        assets,
    }
}

pub(super) fn validate_manifest_semantics(manifest: &Manifest) -> Result<(), String> {
    let source_version = parse_app_version(&manifest.source_app_version)?;
    let current_version = parse_app_version(env!("AGENT_FRIEND_PRODUCT_VERSION"))?;
    if source_version > current_version {
        return Err("package_requires_newer_app".to_string());
    }
    for entry in &manifest.entries {
        let valid = match entry.group {
            AssetGroup::Sessions => entry
                .path
                .strip_prefix("assets/sessions/")
                .is_some_and(|name| session_assets::transferable(Path::new(name))),
            AssetGroup::Attachments => {
                entry.path.starts_with("assets/attachments/blobs/")
                    || entry.path.starts_with("assets/attachments/metadata/")
            }
            AssetGroup::Memory => entry.path.starts_with("assets/memory/"),
            AssetGroup::Persona => entry.path.starts_with("assets/personas/"),
            AssetGroup::NotificationSounds => entry
                .path
                .strip_prefix("assets/notification-sounds/")
                .is_some_and(crate::notification_sound::assets::valid_id),
            AssetGroup::Settings => entry.path == "state/settings.json",
            AssetGroup::RuntimeCredentials => entry.path == "secrets/runtime.json",
            AssetGroup::ImCredentials => entry.path == "secrets/im.json",
            AssetGroup::UserAvatarModels => {
                entry.path.starts_with("assets/avatar-models/")
                    && !entry.path.starts_with("assets/avatar-models/builtin/")
            }
            AssetGroup::CliHistory => entry.path == "assets/.cli_history",
            AssetGroup::UiContinuity => entry.path == "state/ui-continuity.json",
        };
        if !valid {
            return Err("archive_asset_policy_rejected".to_string());
        }
    }
    for required in [
        "state/settings.json",
        "state/ui-continuity.json",
        "secrets/runtime.json",
        "secrets/im.json",
    ] {
        if !manifest.entries.iter().any(|entry| entry.path == required) {
            return Err(format!("archive_required_asset_missing: {required}"));
        }
    }
    Ok(())
}

fn parse_app_version(value: &str) -> Result<(u64, u64, u64), String> {
    let core = value.split_once('-').map_or(value, |(core, _)| core);
    let mut parts = core.split('.');
    let major = parts
        .next()
        .and_then(|part| part.parse().ok())
        .ok_or_else(|| "package_app_version_invalid".to_string())?;
    let minor = parts
        .next()
        .and_then(|part| part.parse().ok())
        .ok_or_else(|| "package_app_version_invalid".to_string())?;
    let patch = parts
        .next()
        .and_then(|part| part.parse().ok())
        .ok_or_else(|| "package_app_version_invalid".to_string())?;
    if parts.next().is_some() {
        return Err("package_app_version_invalid".to_string());
    }
    Ok((major, minor, patch))
}

pub(super) fn read_json<T: for<'de> Deserialize<'de>>(path: &Path) -> Result<T, String> {
    let bytes =
        fs::read(path).map_err(|error| format!("migration_payload_read_failed: {error}"))?;
    serde_json::from_slice(&bytes).map_err(|error| format!("migration_payload_invalid: {error}"))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn sound_manifest_accepts_old_packages_and_rejects_unmanaged_paths() {
        use super::super::model::ManifestEntry;
        let mut manifest = Manifest::new(
            [
                ("state/settings.json", AssetGroup::Settings),
                ("state/ui-continuity.json", AssetGroup::UiContinuity),
                ("secrets/runtime.json", AssetGroup::RuntimeCredentials),
                ("secrets/im.json", AssetGroup::ImCredentials),
            ]
            .into_iter()
            .map(|(path, group)| ManifestEntry {
                path: path.into(),
                group,
                size: 0,
                sha256: String::new(),
            })
            .collect(),
        );
        assert!(validate_manifest_semantics(&manifest).is_ok());
        manifest.entries.push(ManifestEntry {
            path: format!("assets/notification-sounds/{}.wav", "a".repeat(64)),
            group: AssetGroup::NotificationSounds,
            size: 0,
            sha256: String::new(),
        });
        assert!(validate_manifest_semantics(&manifest).is_ok());
        manifest.entries.last_mut().unwrap().path =
            "assets/notification-sounds/../secrets.wav".into();
        assert_eq!(
            validate_manifest_semantics(&manifest),
            Err("archive_asset_policy_rejected".into())
        );
    }

    #[test]
    fn future_app_versions_are_rejected_before_commit() {
        let mut manifest = Manifest::new(Vec::new());
        manifest.source_app_version = "999.0.0".to_string();
        assert_eq!(
            validate_manifest_semantics(&manifest),
            Err("package_requires_newer_app".to_string())
        );
    }

    #[test]
    fn app_version_parser_rejects_ambiguous_values() {
        assert_eq!(parse_app_version("0.1.5"), Ok((0, 1, 5)));
        assert!(parse_app_version("0.1").is_err());
        assert!(parse_app_version("0.1.5.1").is_err());
    }
}
