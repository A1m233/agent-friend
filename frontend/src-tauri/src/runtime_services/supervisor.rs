use super::discovery::Discovery;
use super::model::{
    BackgroundDemandSnapshot, ExpectedService, RuntimeServiceError, RuntimeServiceKind,
    RuntimeServicePhase, RuntimeServiceSnapshot,
};
use super::process::{ProcessJob as PackagedProcessJob, ServiceProcess};
use crate::{install_contract, paths, runtime_observability::RuntimeObserver};
use rand::{rngs::OsRng, RngCore};
use std::{
    collections::HashMap,
    io::{BufRead, BufReader},
    net::{IpAddr, Ipv4Addr, SocketAddr, TcpStream},
    path::{Path, PathBuf},
    process::{Child, Command, Stdio},
    sync::{mpsc, Arc},
    thread,
    time::Duration,
};
use tauri::{AppHandle, Emitter};
use tokio::sync::{watch, Mutex, RwLock, RwLockWriteGuard};

mod lifecycle;
#[cfg(test)]
mod lifecycle_tests;
mod recovery;
mod updates;
mod voice;
use lifecycle::{BridgeBoot, Readiness, Shutdown, StopPurpose, StopRequest};

const EVENT_CHANGED: &str = "runtime-service://changed";
const READINESS_TIMEOUT: Duration = Duration::from_secs(60);
const PACKAGED_VOICE_READINESS_TIMEOUT: Duration = Duration::from_secs(10);
const POLL_DELAY: Duration = Duration::from_millis(200);
const DEFAULT_RUNTIME_START_REASON: &str = "desktop_start";
const CONTROLLED_RUNTIME_RESTART_REASON: &str = "controlled_restart";

fn validate_runtime_start_reason(reason: &str) -> Result<&str, String> {
    match reason {
        "desktop_start"
        | "controlled_restart"
        | "default_model_changed"
        | "model_provider_changed"
        | "request_settings_changed"
        | "service_recovery"
        | "host_resume_unknown"
        | "direct_start" => Ok(reason),
        _ => Err(format!("unsupported_runtime_start_reason: {reason}")),
    }
}

struct ServiceSlot {
    snapshot: RuntimeServiceSnapshot,
    recovery: recovery::Recovery,
    maintenance: bool,
    child: Option<ServiceProcess>,
    token: Option<String>,
    // A blocked restart advances the operation generation, but the same
    // process and its original boot identity may still own the service.
    bridge_boot: Option<BridgeBoot>,
}

impl ServiceSlot {
    fn new(service: RuntimeServiceKind) -> Self {
        Self {
            snapshot: RuntimeServiceSnapshot::stopped(service),
            recovery: recovery::Recovery::default(),
            maintenance: false,
            child: None,
            token: None,
            bridge_boot: None,
        }
    }

    fn begin(&mut self, phase: RuntimeServicePhase) -> u64 {
        self.snapshot.generation += 1;
        self.snapshot.phase = phase;
        self.snapshot.operation_id = Some(format!(
            "{}-{}",
            self.snapshot.service.module(),
            self.snapshot.generation
        ));
        self.snapshot.error = None;
        self.snapshot.generation
    }

    fn fail(&mut self, phase: RuntimeServicePhase, code: &str, message: String) {
        self.snapshot.phase = phase;
        let error = RuntimeServiceError {
            code: code.to_string(),
            message,
            retryable: true,
        };
        self.snapshot.error = Some(error.clone());
        self.snapshot.last_error = Some(error);
    }

    fn confirmed_activity_block(&mut self) -> String {
        let error = RuntimeServiceError {
            code: "service_activity_blocked".to_string(),
            message: format!(
                "active work blocks {} restart",
                self.snapshot.service.module()
            ),
            retryable: true,
        };
        let result = format!("{}: {}", error.code, error.message);
        self.snapshot.phase = RuntimeServicePhase::Ready;
        self.snapshot.error = None;
        self.snapshot.last_error = Some(error);
        result
    }
}

pub struct RuntimeServiceSupervisor {
    migration: Arc<RwLock<()>>,
    migration_work_dir: PathBuf,
    slots: HashMap<RuntimeServiceKind, Arc<Mutex<ServiceSlot>>>,
    operations: HashMap<RuntimeServiceKind, Arc<Mutex<()>>>,
    changes: HashMap<RuntimeServiceKind, watch::Sender<RuntimeServiceSnapshot>>,
    probe: watch::Sender<()>,
    bootstrapping: watch::Sender<bool>,
    discovery: Discovery,
    tunnel: Mutex<Option<voice::VoiceTunnel>>,
    client: reqwest::Client,
    #[cfg(test)]
    control_url: Option<String>,
    process_job: Option<Arc<PackagedProcessJob>>,
    observed_readiness: Mutex<HashMap<RuntimeServiceKind, serde_json::Value>>,
    observer: Option<Arc<RuntimeObserver>>,
}

#[derive(Clone, Debug)]
pub(super) enum RuntimeLaunchContext {
    #[cfg(test)]
    Fixture {
        port: u16,
        scenario: &'static str,
    },
    Source(PathBuf),
    Packaged {
        activation: Activation,
        launcher: PathBuf,
        memory_model_dir: PathBuf,
        identity: install_contract::BuildIdentity,
        identity_sha256: String,
        version_history: serde_json::Value,
        profile: install_contract::InstallProfile,
    },
}

#[derive(Clone, Debug)]
pub(super) struct Activation {
    install_root: PathBuf,
    payload_root: PathBuf,
    receipt: install_contract::ActiveInstallReceipt,
    invalid: Arc<std::sync::atomic::AtomicBool>,
}

impl RuntimeLaunchContext {
    pub(super) fn validate_activation(&self) -> Result<(), String> {
        if let Self::Packaged { activation, .. } = self {
            use std::sync::atomic::Ordering;
            if activation.invalid.load(Ordering::Acquire) {
                return Err("install_integrity_active_changed".into());
            }
            if let Err(error) = install_contract::check_active_receipt(
                &activation.install_root,
                &activation.receipt,
            ) {
                activation.invalid.store(true, Ordering::Release);
                return Err(error);
            }
        }
        Ok(())
    }
}

/// Serializes directory replacement with in-flight desktop service operations.
pub(crate) struct MigrationServices<'a> {
    supervisor: &'a RuntimeServiceSupervisor,
    _reservation: RwLockWriteGuard<'a, ()>,
}

impl std::ops::Deref for MigrationServices<'_> {
    type Target = RuntimeServiceSupervisor;
    fn deref(&self) -> &Self::Target {
        self.supervisor
    }
}

impl MigrationServices<'_> {
    pub(crate) async fn start_maintenance(&self, app: Option<&AppHandle>) -> Result<(), String> {
        let service = RuntimeServiceKind::Bridge;
        let operation = self.supervisor.operation(service);
        let _operation = operation.lock().await;
        // A prior migration attempt may have stopped admission but failed
        // to finish shutting down. Retry the stop before replacing anything.
        self.supervisor
            .stop_locked(app, service, StopPurpose::Migration)
            .await?;
        self.supervisor
            .start_locked(app, service, DEFAULT_RUNTIME_START_REASON, true)
            .await?;
        Ok(())
    }

    pub(crate) async fn start(
        &self,
        app: Option<&AppHandle>,
        service: RuntimeServiceKind,
    ) -> Result<RuntimeServiceSnapshot, String> {
        crate::data_migration::journal::require_settled(&self.supervisor.migration_work_dir)?;
        self.supervisor
            .start_owned(app, service, DEFAULT_RUNTIME_START_REASON)
            .await
    }

    pub(crate) async fn stop(
        &self,
        app: Option<&AppHandle>,
        service: RuntimeServiceKind,
    ) -> Result<RuntimeServiceSnapshot, String> {
        self.supervisor
            .stop_owned(app, service, StopPurpose::Migration)
            .await
    }
}

impl RuntimeServiceSupervisor {
    pub(crate) fn for_desktop(
        identity: &crate::desktop_instance::DesktopInstanceIdentity,
        resource_dir: Option<PathBuf>,
        observer: Arc<RuntimeObserver>,
    ) -> Self {
        let repo_root = identity
            .worktree
            .as_ref()
            .and_then(|path| path.canonicalize().ok());
        let packaged = identity.build_identity.is_some();
        let process_job = if packaged {
            PackagedProcessJob::new().map(|job| Some(Arc::new(job)))
        } else {
            Ok(None)
        };
        let job_error = process_job
            .as_ref()
            .err()
            .map(|error| format!("runtime_job_create_failed: {error}"));
        let worker_observer = observer.clone();
        let discovery = Discovery::new(move |shutdown| {
            let phase = worker_observer.phase("runtime-discovery", serde_json::json!({}));
            let result = (|| {
                if let Some(error) = &job_error {
                    return Err(error.clone());
                }
                if !packaged {
                    if let Some(path) = &repo_root {
                        return Ok(RuntimeLaunchContext::Source(path.clone()));
                    }
                }
                discover_packaged_runtime(resource_dir.as_deref(), Some(&worker_observer), &|| {
                    Discovery::check_cancelled(shutdown)
                })?
                .ok_or_else(|| "runtime_unavailable: packaged build identity is unavailable".into())
            })();
            phase.finish(result.is_ok());
            result
        });
        Self::with_discovery(
            discovery,
            process_job.ok().flatten(),
            paths::migration_work_dir(),
            Some(observer),
        )
    }

    #[cfg(test)]
    fn unavailable(reason: &str, migration_work_dir: PathBuf) -> Self {
        let reason = reason.to_owned();
        Self::with_discovery(
            Discovery::new(move |_| Err(reason.clone())),
            None,
            migration_work_dir,
            None,
        )
    }

    fn with_discovery(
        discovery: Discovery,
        process_job: Option<Arc<PackagedProcessJob>>,
        migration_work_dir: PathBuf,
        observer: Option<Arc<RuntimeObserver>>,
    ) -> Self {
        let host_id = observer
            .as_ref()
            .map(|observer| observer.process_session_id().to_owned())
            .unwrap_or_else(generate_token);
        let mut changes = HashMap::new();
        let slots = [RuntimeServiceKind::Bridge, RuntimeServiceKind::Voice]
            .into_iter()
            .map(|service| {
                let mut slot = ServiceSlot::new(service);
                slot.snapshot.host_id = host_id.clone();
                changes.insert(service, watch::channel(slot.snapshot.clone()).0);
                (service, Arc::new(Mutex::new(slot)))
            })
            .collect();
        let operations = [RuntimeServiceKind::Bridge, RuntimeServiceKind::Voice]
            .into_iter()
            .map(|service| (service, Arc::new(Mutex::new(()))))
            .collect();
        Self {
            migration: Arc::new(RwLock::new(())),
            migration_work_dir,
            slots,
            operations,
            changes,
            probe: watch::channel(()).0,
            bootstrapping: watch::channel(false).0,
            discovery,
            tunnel: Mutex::new(None),
            client: reqwest::Client::new(),
            #[cfg(test)]
            control_url: None,
            process_job,
            observed_readiness: Mutex::new(HashMap::new()),
            observer,
        }
    }

    pub(crate) async fn reserve_data_migration(&self) -> MigrationServices<'_> {
        MigrationServices {
            supervisor: self,
            _reservation: self.migration.write().await,
        }
    }

    pub(crate) fn begin_verification(&self) {
        self.discovery.begin();
    }

    pub(crate) fn cancel_startup(&self) {
        self.discovery.shutdown();
    }

    pub(super) fn retry_failed_verification(&self) {
        self.discovery.retry_if_invalid();
    }

    /// Reuse the same verified activation used to launch Bridge and Voice.
    pub(crate) async fn verified_update_identity(
        &self,
    ) -> Result<Option<(install_contract::BuildIdentity, serde_json::Value)>, String> {
        let verified = self.discovery.verified().await?;
        verified.validate_activation()?;
        match verified.as_ref() {
            RuntimeLaunchContext::Packaged {
                identity,
                version_history,
                ..
            } => Ok(Some((identity.clone(), version_history.clone()))),
            _ => Ok(None),
        }
    }

    pub(crate) async fn verify_before_recovery(&self, app: &AppHandle) -> Result<(), String> {
        let mut retry = self.discovery.retry_signal();
        let mut shutdown = self.discovery.shutdown_signal();
        loop {
            Discovery::check_cancelled(&shutdown)?;
            let Err(error) = self.discovery.verified().await else {
                return Ok(());
            };
            Discovery::check_cancelled(&shutdown)?;
            log::error!("runtime startup verification failed: {error}");
            self.publish_startup_error(
                app,
                RuntimeServicePhase::Unavailable,
                "install_integrity_unavailable",
                &error,
            )
            .await;
            tokio::select! {
                changed = retry.changed() => changed.map_err(|_| "runtime_verification_interrupted")?,
                _ = shutdown.changed() => return Err("runtime_startup_cancelled".into()),
            }
        }
    }

    pub(crate) async fn publish_startup_error(
        &self,
        app: &AppHandle,
        phase: RuntimeServicePhase,
        code: &str,
        error: &str,
    ) {
        for service in [RuntimeServiceKind::Bridge, RuntimeServiceKind::Voice] {
            let slot_ref = self.slot(service);
            let mut slot = slot_ref.lock().await;
            if phase == RuntimeServicePhase::Unavailable && slot.snapshot.generation > 0 {
                // An explicit start already owns the phase and result of this generation.
                continue;
            }
            slot.fail(phase, code, error.to_owned());
            self.publish(Some(app), &mut slot);
        }
    }

    /// Moves the admission guard into the blocking worker so cancellation of the
    /// webview request cannot release it halfway through copying avatar assets.
    pub(crate) async fn with_avatar_seeds<T: Send + 'static>(
        &self,
        work: impl FnOnce(Option<&Path>) -> Result<T, String> + Send + 'static,
    ) -> Result<T, String> {
        let context = self.discovery.verified().await?;
        self.with_avatar_data(move || {
            context.validate_activation()?;
            let root = match context.as_ref() {
                RuntimeLaunchContext::Packaged { activation, .. } => {
                    Some(activation.payload_root.as_path())
                }
                RuntimeLaunchContext::Source(_) => None,
                #[cfg(test)]
                RuntimeLaunchContext::Fixture { .. } => None,
            };
            work(root)
        })
        .await
    }

    /// User assets have their own lifetime; reading them never selects an installation.
    pub(crate) async fn with_avatar_data<T: Send + 'static>(
        &self,
        work: impl FnOnce() -> Result<T, String> + Send + 'static,
    ) -> Result<T, String> {
        let admission = self.migration.clone().read_owned().await;
        crate::data_migration::journal::require_settled(&self.migration_work_dir)?;
        self.discovery.check_open()?;
        let shutdown = self.discovery.shutdown_signal();
        tauri::async_runtime::spawn_blocking(move || {
            let _admission = admission;
            Discovery::check_cancelled(&shutdown)?;
            work()
        })
        .await
        .map_err(|error| format!("avatar_resource_task_failed: {error}"))?
    }

    fn slot(&self, service: RuntimeServiceKind) -> Arc<Mutex<ServiceSlot>> {
        self.slots
            .get(&service)
            .expect("known service kind")
            .clone()
    }

    fn operation(&self, service: RuntimeServiceKind) -> Arc<Mutex<()>> {
        self.operations
            .get(&service)
            .expect("known service kind")
            .clone()
    }

    pub async fn snapshot(&self, service: RuntimeServiceKind) -> RuntimeServiceSnapshot {
        self.slot(service).lock().await.snapshot.clone()
    }

    // Keep network waits outside the slot. In particular a stalled management
    // request must not prevent exit from revoking a pending restart.
    async fn bridge_token(&self, migration: bool) -> Option<String> {
        let slot_ref = self.slot(RuntimeServiceKind::Bridge);
        let slot = slot_ref.lock().await;
        self.discovery.check_open().ok()?;
        if slot.snapshot.phase == RuntimeServicePhase::Ready
            || (migration
                && slot.snapshot.phase == RuntimeServicePhase::Starting
                && slot
                    .bridge_boot
                    .as_ref()
                    .is_some_and(|boot| boot.maintenance))
        {
            slot.token.clone()
        } else {
            None
        }
    }

    pub async fn background_demand(&self) -> Result<BackgroundDemandSnapshot, String> {
        let token = self
            .bridge_token(false)
            .await
            .ok_or_else(|| "bridge_demand_unavailable: bridge is not owned or ready".to_string())?;
        let response = self
            .client
            .get(format!(
                "{}/internal/lifecycle/background-demand",
                RuntimeServiceKind::Bridge.base_url()
            ))
            .header("X-Agent-Friend-Lifecycle-Token", token)
            .timeout(Duration::from_secs(1))
            .send()
            .await
            .map_err(|error| format!("bridge_demand_unavailable: {error}"))?;
        if !response.status().is_success() {
            return Err(format!(
                "bridge_demand_unavailable: HTTP {}",
                response.status()
            ));
        }
        response
            .json()
            .await
            .map_err(|error| format!("bridge_demand_unavailable: invalid response: {error}"))
    }

    pub async fn validate_runtime_credential(
        &self,
        group_id: &str,
        operation_id: &str,
    ) -> Result<serde_json::Value, String> {
        let operation = self.operation(RuntimeServiceKind::Bridge);
        let _operation = operation.lock().await;
        let token = self
            .bridge_token(false)
            .await
            .ok_or_else(|| "credential_validation_bridge_not_ready".to_string())?;
        let response = self
            .client
            .post(format!(
                "{}/internal/runtime-credentials/validate",
                RuntimeServiceKind::Bridge.base_url()
            ))
            .header("X-Agent-Friend-Lifecycle-Token", token)
            .json(&serde_json::json!({
                "groupId": group_id,
                "operationId": operation_id,
            }))
            .timeout(Duration::from_secs(10))
            .send()
            .await
            .map_err(|error| format!("credential_validation_unavailable: {error}"))?;
        if !response.status().is_success() {
            return Err(format!(
                "credential_validation_unavailable: HTTP {}",
                response.status()
            ));
        }
        response
            .json()
            .await
            .map_err(|error| format!("credential_validation_invalid_response: {error}"))
    }

    pub async fn model_connection_operation(
        &self,
        action: &str,
        body: serde_json::Value,
    ) -> Result<serde_json::Value, String> {
        if !matches!(action, "prepare" | "finish" | "inspect") {
            return Err("invalid_model_connection_action".into());
        }
        // Preserve serialization with normal restarts, without holding a
        // snapshot lock (or blocking the final exit path) over network I/O.
        let operation = self.operation(RuntimeServiceKind::Bridge);
        let _operation = operation.lock().await;
        let token = self
            .bridge_token(false)
            .await
            .ok_or("model_connection_bridge_not_ready")?;
        let response = self
            .client
            .post(format!(
                "{}/internal/model-connections/{action}",
                RuntimeServiceKind::Bridge.base_url()
            ))
            .header("X-Agent-Friend-Lifecycle-Token", token)
            .json(&body)
            .timeout(Duration::from_secs(120))
            .send()
            .await
            .map_err(|_| "model_connection_request_failed")?;
        let status = response.status();
        let value: serde_json::Value = response
            .json()
            .await
            .map_err(|_| "model_connection_invalid_response")?;
        if !status.is_success() {
            return Err(value
                .pointer("/detail/code")
                .and_then(|code| code.as_str())
                .unwrap_or("model_connection_failed")
                .to_string());
        }
        Ok(value)
    }

    pub async fn todo_operation(
        &self,
        body: serde_json::Value,
    ) -> Result<serde_json::Value, String> {
        let token = self
            .bridge_token(false)
            .await
            .ok_or("todo_bridge_not_ready")?;
        let response = self
            .client
            .post(format!(
                "{}/internal/todos/mutate",
                RuntimeServiceKind::Bridge.base_url()
            ))
            .header("X-Agent-Friend-Lifecycle-Token", token)
            .json(&body)
            .timeout(Duration::from_secs(30))
            .send()
            .await
            .map_err(|_| "todo_request_failed")?;
        let status = response.status();
        let value: serde_json::Value =
            response.json().await.map_err(|_| "todo_invalid_response")?;
        // Preserve business error codes (not credentials) for conflict recovery in the form.
        if !status.is_success() && value.get("error").is_none() {
            return Err("todo_request_rejected".into());
        }
        Ok(value)
    }

    pub async fn migration_snapshot_im_credentials(&self) -> Result<serde_json::Value, String> {
        let token = self
            .bridge_token(true)
            .await
            .ok_or_else(|| "migration_bridge_not_ready".to_string())?;
        let response = self
            .client
            .get(format!(
                "{}/internal/migration/im-credentials",
                RuntimeServiceKind::Bridge.base_url()
            ))
            .header("X-Agent-Friend-Lifecycle-Token", token)
            .send()
            .await
            .map_err(|error| format!("migration_im_snapshot_failed: {error}"))?;
        if !response.status().is_success() {
            return Err(format!(
                "migration_im_snapshot_failed: HTTP {}",
                response.status()
            ));
        }
        response
            .json()
            .await
            .map_err(|error| format!("migration_im_snapshot_invalid: {error}"))
    }

    pub(crate) async fn migration_inventory(
        &self,
        app: Option<&AppHandle>,
    ) -> Result<serde_json::Value, String> {
        let migration = self.reserve_data_migration().await;
        crate::data_migration::journal::require_settled(&self.migration_work_dir)?;
        let temporary =
            self.snapshot(RuntimeServiceKind::Bridge).await.phase != RuntimeServicePhase::Ready;
        if temporary {
            migration.start_maintenance(app).await?;
        }
        let result = self.read_migration_inventory().await;
        if temporary {
            migration.stop(app, RuntimeServiceKind::Bridge).await?;
        }
        result
    }

    pub(crate) async fn read_migration_inventory(&self) -> Result<serde_json::Value, String> {
        let token = self
            .bridge_token(true)
            .await
            .ok_or_else(|| "migration_bridge_not_ready".to_string())?;
        let response = self
            .client
            .get(format!(
                "{}/internal/migration/inventory",
                self.lifecycle_url(RuntimeServiceKind::Bridge)
            ))
            .header("X-Agent-Friend-Lifecycle-Token", token)
            .send()
            .await
            .map_err(|error| format!("migration_inventory_failed: {error}"))?;
        if !response.status().is_success() {
            return Err(format!(
                "migration_inventory_failed: HTTP {}",
                response.status()
            ));
        }
        response
            .json()
            .await
            .map_err(|error| format!("migration_inventory_invalid: {error}"))
    }

    pub(crate) async fn migration_post(
        &self,
        route: &str,
        body: &serde_json::Value,
    ) -> Result<serde_json::Value, String> {
        if !matches!(
            route,
            "im-credentials/replace" | "prepare-local-work" | "retire-local-work"
        ) {
            return Err("unknown_migration_operation".to_owned());
        }
        let token = self.maintenance_token().await?;
        let response = self
            .client
            .post(format!(
                "{}/internal/migration/{route}",
                self.lifecycle_url(RuntimeServiceKind::Bridge)
            ))
            .header("X-Agent-Friend-Lifecycle-Token", token)
            .json(body)
            .send()
            .await
            .map_err(|error| format!("migration_operation_failed: {route}: {error}"))?;
        if !response.status().is_success() {
            return Err(format!(
                "migration_operation_failed: {route}: HTTP {}",
                response.status()
            ));
        }
        response
            .json()
            .await
            .map_err(|error| format!("migration_result_invalid: {route}: {error}"))
    }

    async fn maintenance_token(&self) -> Result<String, String> {
        let slot_ref = self.slot(RuntimeServiceKind::Bridge);
        let slot = slot_ref.lock().await;
        self.discovery.check_open()?;
        if slot.snapshot.phase == RuntimeServicePhase::Starting
            && slot
                .bridge_boot
                .as_ref()
                .is_some_and(|boot| boot.maintenance)
        {
            return slot
                .token
                .clone()
                .ok_or_else(|| "migration_bridge_not_ready".to_owned());
        }
        Err("migration_bridge_not_ready".to_owned())
    }

    pub async fn migration_rebuild_memory_index(&self) -> Result<(), String> {
        let token = self.maintenance_token().await?;
        let response = self
            .client
            .post(format!(
                "{}/internal/migration/memory-index/rebuild",
                RuntimeServiceKind::Bridge.base_url()
            ))
            .header("X-Agent-Friend-Lifecycle-Token", token)
            .send()
            .await
            .map_err(|error| format!("migration_memory_index_rebuild_failed: {error}"))?;
        if response.status().is_success() {
            Ok(())
        } else {
            Err(format!(
                "migration_memory_index_rebuild_failed: HTTP {}",
                response.status()
            ))
        }
    }

    pub async fn start(
        &self,
        app: Option<&AppHandle>,
        service: RuntimeServiceKind,
    ) -> Result<RuntimeServiceSnapshot, String> {
        self.start_with_reason(app, service, DEFAULT_RUNTIME_START_REASON)
            .await
    }

    pub async fn start_with_reason(
        &self,
        app: Option<&AppHandle>,
        service: RuntimeServiceKind,
        start_reason: &str,
    ) -> Result<RuntimeServiceSnapshot, String> {
        self.await_bootstrap(service, None).await?;
        let _admission = self.migration.read().await;
        crate::maintenance::check_open()?;
        self.start_owned(app, service, start_reason).await
    }

    async fn start_owned(
        &self,
        app: Option<&AppHandle>,
        service: RuntimeServiceKind,
        start_reason: &str,
    ) -> Result<RuntimeServiceSnapshot, String> {
        let operation_ref = self.operation(service);
        let _operation = operation_ref.lock().await;
        self.ensure_locked(app, service, start_reason, false).await
    }

    async fn start_locked(
        &self,
        app: Option<&AppHandle>,
        service: RuntimeServiceKind,
        start_reason: &str,
        maintenance: bool,
    ) -> Result<RuntimeServiceSnapshot, String> {
        self.discovery.check_open()?;
        let start_reason = validate_runtime_start_reason(start_reason)?;
        let voice_public_url = if service == RuntimeServiceKind::Voice {
            self.tunnel
                .lock()
                .await
                .as_ref()
                .map(|tunnel| tunnel.public_url.clone())
        } else {
            None
        };
        let slot_ref = self.slot(service);
        let mut slot = slot_ref.lock().await;
        if !maintenance && slot.snapshot.phase == RuntimeServicePhase::Ready {
            return Ok(slot.snapshot.clone());
        }
        if slot.child.is_some() {
            return Err(
                "service_process_still_owned: stop the previous generation before starting".into(),
            );
        }
        let generation = slot.begin(RuntimeServicePhase::Starting);
        slot.maintenance = maintenance;
        slot.snapshot.boot_generation = generation;
        slot.snapshot.instance_id = None;
        slot.bridge_boot = None;
        let context = serde_json::json!({"service": service.command(), "generation": generation});
        let start_phase = self
            .observer
            .as_ref()
            .map(|observer| observer.phase("service-start", context.clone()));
        self.publish(app, &mut slot);

        drop(slot);
        let verified = self.discovery.verified().await;
        let port_busy = verified
            .as_ref()
            .is_ok_and(|context| port_is_occupied(context.port(service)));
        let mut slot = slot_ref.lock().await;
        self.discovery.check_open()?;
        if slot.snapshot.generation != generation {
            return Err("service operation was superseded".to_owned());
        }
        let launch_context = match verified {
            Ok(context) => context,
            Err(error) => {
                slot.fail(
                    RuntimeServicePhase::Unavailable,
                    "install_integrity_unavailable",
                    error,
                );
                self.publish(app, &mut slot);
                return Err(error_message(&slot.snapshot));
            }
        };

        let service_port = launch_context.port(service);
        if port_busy {
            slot.fail(
                RuntimeServicePhase::Failed,
                "port_conflict",
                format!(
                    "port {} is already occupied by a process not owned by this supervisor",
                    service_port
                ),
            );
            self.publish(app, &mut slot);
            return Err(error_message(&slot.snapshot));
        }

        let token = generate_token();
        let spawn_phase = self
            .observer
            .as_ref()
            .map(|observer| observer.phase("service-spawn", context.clone()));
        let spawned = Discovery::while_open(&self.discovery.shutdown_signal(), || {
            let _permit = if maintenance {
                None
            } else {
                Some(crate::maintenance::admit()?)
            };
            launch_context.validate_activation()?;
            spawn_service(
                &launch_context,
                service,
                &token,
                voice_public_url.as_deref(),
                self.process_job.as_deref(),
                generation,
                start_reason,
                maintenance,
            )
        });
        if let Some(phase) = spawn_phase {
            phase.finish(spawned.is_ok());
        }
        match spawned {
            Ok(child) => {
                child.register_crash_observer(service.command(), generation);
                slot.child = Some(child);
                slot.token = Some(token.clone());
            }
            Err(error) => {
                slot.fail(RuntimeServicePhase::Failed, "launch_failed", error);
                self.publish(app, &mut slot);
                return Err(error_message(&slot.snapshot));
            }
        }
        drop(slot);

        let readiness_phase = self
            .observer
            .as_ref()
            .map(|observer| observer.phase("service-readiness", context));
        let timeout = launch_context.readiness_timeout(service);
        let deadline = tokio::time::Instant::now() + timeout;
        let mut shutdown = self.discovery.shutdown_signal();
        while tokio::time::Instant::now() < deadline {
            Discovery::check_cancelled(&shutdown)?;
            let mut slot = slot_ref.lock().await;
            if slot.snapshot.generation != generation {
                return Err("service operation was superseded".to_string());
            }
            if let Some(child) = slot.child.as_mut() {
                if let Ok(Some(status)) = child.try_wait() {
                    slot.child = None;
                    slot.token = None;
                    slot.fail(
                        RuntimeServicePhase::Failed,
                        "process_exited_early",
                        format!("service exited before readiness: {status}"),
                    );
                    self.publish(app, &mut slot);
                    return Err(error_message(&slot.snapshot));
                }
            }
            drop(slot);
            let readiness = tokio::select! {
                _ = shutdown.changed() => return Err("runtime_startup_cancelled".into()),
                result = tokio::time::timeout_at(deadline, self.readiness(service, &token, &launch_context, generation, maintenance)) => match result {
                    Ok(readiness) => readiness,
                    Err(_) => break,
                },
            };
            match readiness {
                Ok(Some(ready)) => {
                    let mut slot = slot_ref.lock().await;
                    if slot.snapshot.generation != generation {
                        return Err("service operation was superseded".to_string());
                    }
                    match slot.child.as_mut().map(ServiceProcess::try_wait) {
                        Some(Ok(None)) => {}
                        Some(Ok(Some(_))) => {
                            slot.child = None;
                            slot.token = None;
                            slot.fail(
                                RuntimeServicePhase::Failed,
                                "process_exited_early",
                                "service exited during readiness".to_string(),
                            );
                            self.publish(app, &mut slot);
                            return Err(error_message(&slot.snapshot));
                        }
                        _ => {
                            slot.fail(
                                RuntimeServicePhase::Blocked,
                                "process_status_unconfirmed",
                                "cannot confirm process at readiness".to_string(),
                            );
                            self.publish(app, &mut slot);
                            return Err(error_message(&slot.snapshot));
                        }
                    }
                    Discovery::while_open(&shutdown, || {
                        slot.bridge_boot = ready.bridge_boot;
                        slot.snapshot.instance_id = Some(ready.instance_id);
                        // Only internal migration calls may use this Bridge.
                        if !maintenance {
                            slot.snapshot.phase = RuntimeServicePhase::Ready;
                        }
                        slot.snapshot.error = None;
                        Ok(())
                    })?;
                    self.publish(app, &mut slot);
                    if let Some(phase) = readiness_phase {
                        phase.finish(true);
                    }
                    if let Some(phase) = start_phase {
                        phase.finish(true);
                    }
                    return Ok(slot.snapshot.clone());
                }
                Err(error) if error.starts_with("runtime_identity_mismatch") => {
                    let mut slot = slot_ref.lock().await;
                    if slot.snapshot.generation != generation {
                        return Err("service operation was superseded".to_owned());
                    }
                    if let Err(error) = terminate_service(&mut slot.child) {
                        slot.fail(
                            RuntimeServicePhase::Failed,
                            "process_tree_stop_failed",
                            error,
                        );
                        self.publish(app, &mut slot);
                        return Err(error_message(&slot.snapshot));
                    }
                    slot.token = None;
                    slot.fail(
                        RuntimeServicePhase::Failed,
                        "runtime_identity_mismatch",
                        error,
                    );
                    self.publish(app, &mut slot);
                    return Err(error_message(&slot.snapshot));
                }
                Ok(None) | Err(_) => {
                    tokio::time::sleep_until(
                        deadline.min(tokio::time::Instant::now() + POLL_DELAY),
                    )
                    .await;
                }
            }
        }

        let mut slot = slot_ref.lock().await;
        if slot.snapshot.generation != generation {
            return Err("service operation was superseded".to_string());
        }
        if let Err(error) = terminate_service(&mut slot.child) {
            slot.fail(
                RuntimeServicePhase::Failed,
                "process_tree_stop_failed",
                error,
            );
            self.publish(app, &mut slot);
            return Err(error_message(&slot.snapshot));
        }
        slot.token = None;
        slot.fail(
            RuntimeServicePhase::Failed,
            "readiness_timeout",
            format!(
                "service did not become ready within {} seconds",
                timeout.as_secs()
            ),
        );
        self.publish(app, &mut slot);
        Err(error_message(&slot.snapshot))
    }

    pub async fn stop(
        &self,
        app: Option<&AppHandle>,
        service: RuntimeServiceKind,
    ) -> Result<RuntimeServiceSnapshot, String> {
        let _admission = self.migration.read().await;
        crate::maintenance::check_open()?;
        self.stop_owned(app, service, StopPurpose::Stop).await
    }

    async fn stop_owned(
        &self,
        app: Option<&AppHandle>,
        service: RuntimeServiceKind,
        purpose: StopPurpose,
    ) -> Result<RuntimeServiceSnapshot, String> {
        let operation_ref = self.operation(service);
        let _operation = operation_ref.lock().await;
        if purpose == StopPurpose::Stop {
            self.slot(service).lock().await.withdraw();
        }
        let result = self.stop_locked(app, service, purpose).await?;
        if service == RuntimeServiceKind::Voice {
            self.retire_tunnel(app).await?;
        }
        Ok(result)
    }

    async fn stop_locked(
        &self,
        app: Option<&AppHandle>,
        service: RuntimeServiceKind,
        purpose: StopPurpose,
    ) -> Result<RuntimeServiceSnapshot, String> {
        let slot_ref = self.slot(service);
        let mut slot = slot_ref.lock().await;
        if purpose != StopPurpose::Exit {
            self.discovery.check_open()?;
        }
        // A lost shutdown response can leave a handle to an already exited
        // tree. Reap only that owned generation before retrying the operation.
        if let Some(child) = slot.child.as_mut() {
            if let Ok(Some(_)) = child.try_wait() {
                slot.child = None;
            }
        }
        if slot.child.is_none() {
            slot.token = None;
            slot.bridge_boot = None;
            slot.snapshot.phase = RuntimeServicePhase::Stopped;
            slot.snapshot.error = None;
            self.publish(app, &mut slot);
            return Ok(slot.snapshot.clone());
        }
        let purpose = if purpose == StopPurpose::ConfigRestart
            && slot.snapshot.phase != RuntimeServicePhase::Ready
        {
            StopPurpose::Stop
        } else {
            purpose
        };
        let mut generation = slot.begin(RuntimeServicePhase::Quiescing);
        self.publish(app, &mut slot);
        let Some(token) = slot.token.clone() else {
            slot.fail(
                RuntimeServicePhase::Blocked,
                "control_request_failed",
                "owned service is missing its lifecycle token".into(),
            );
            self.publish(app, &mut slot);
            return Err(error_message(&slot.snapshot));
        };
        let request = StopRequest {
            service,
            purpose,
            generation,
            boot_generation: slot.snapshot.boot_generation,
            instance_id: slot.snapshot.instance_id.clone(),
            bridge_boot: slot.bridge_boot.clone(),
            token,
        };
        drop(slot);

        let response = self.request_shutdown(&request).await;
        let mut slot = slot_ref.lock().await;
        if slot.snapshot.generation != generation {
            return Err("service operation was superseded".to_string());
        }
        match response {
            Ok(Shutdown::Accepted) => {}
            Ok(Shutdown::ActivityBlocked) => {
                if !slot
                    .child
                    .as_mut()
                    .is_some_and(|child| matches!(child.try_wait(), Ok(None)))
                {
                    slot.fail(
                        RuntimeServicePhase::Blocked,
                        "process_not_confirmed",
                        "owned service no longer confirmed running after readiness".into(),
                    );
                    self.publish(app, &mut slot);
                    return Err(error_message(&slot.snapshot));
                }
                let error = Discovery::while_open(&self.discovery.shutdown_signal(), || {
                    Ok(slot.confirmed_activity_block())
                })?;
                self.publish(app, &mut slot);
                return Err(error);
            }
            Err(error) => {
                let mut message = error.message;
                if error.uncertain
                    && request.bridge_boot.is_some()
                    && self.discovery.check_open().is_ok()
                {
                    // The resume response may have been lost after admission
                    // reopened. Fence that request even if its caller timed out.
                    generation = slot.begin(RuntimeServicePhase::Quiescing);
                    drop(slot);
                    if let Err(cause) = self.revoke_resume(&request, generation).await {
                        message.push_str(&format!("; quiesce unconfirmed: {cause}"));
                    }
                    slot = slot_ref.lock().await;
                    if slot.snapshot.generation != generation {
                        return Err("service operation was superseded".to_string());
                    }
                }
                slot.fail(RuntimeServicePhase::Blocked, error.code, message);
                self.publish(app, &mut slot);
                return Err(error_message(&slot.snapshot));
            }
        }

        slot.snapshot.phase = RuntimeServicePhase::Stopping;
        self.publish(app, &mut slot);
        drop(slot);
        for _ in 0..25 {
            let mut slot = slot_ref.lock().await;
            if slot.snapshot.generation != generation {
                return Err("service operation was superseded".to_string());
            }
            if let Some(child) = slot.child.as_mut() {
                match child.try_wait() {
                    Ok(Some(_)) => {
                        slot.child = None;
                        slot.token = None;
                        slot.bridge_boot = None;
                        slot.snapshot.phase = RuntimeServicePhase::Stopped;
                        slot.snapshot.error = None;
                        self.publish(app, &mut slot);
                        return Ok(slot.snapshot.clone());
                    }
                    Ok(None) => {}
                    Err(error) => {
                        slot.fail(
                            RuntimeServicePhase::Failed,
                            "process_wait_failed",
                            error.to_string(),
                        );
                        self.publish(app, &mut slot);
                        return Err(error_message(&slot.snapshot));
                    }
                }
            }
            drop(slot);
            tokio::time::sleep(POLL_DELAY).await;
        }

        let mut slot = slot_ref.lock().await;
        if slot.snapshot.generation != generation {
            return Err("service operation was superseded".to_string());
        }
        if let Err(error) = terminate_service(&mut slot.child) {
            slot.fail(
                RuntimeServicePhase::Failed,
                "process_tree_stop_failed",
                error,
            );
            self.publish(app, &mut slot);
            return Err(error_message(&slot.snapshot));
        }
        slot.token = None;
        slot.bridge_boot = None;
        // The service already accepted the authenticated shutdown request and did not report
        // blocking activity. Once the supervisor has confirmed the entire owned tree exited, the requested
        // terminal state is reached even if graceful shutdown exceeded the deadline.
        log::warn!(
            "runtime service {} required forced termination after shutdown timeout",
            service.module()
        );
        slot.snapshot.phase = RuntimeServicePhase::Stopped;
        slot.snapshot.error = None;
        self.publish(app, &mut slot);
        Ok(slot.snapshot.clone())
    }

    pub async fn restart(
        &self,
        app: Option<&AppHandle>,
        service: RuntimeServiceKind,
    ) -> Result<RuntimeServiceSnapshot, String> {
        self.restart_with_reason(app, service, CONTROLLED_RUNTIME_RESTART_REASON)
            .await
    }

    pub async fn restart_with_reason(
        &self,
        app: Option<&AppHandle>,
        service: RuntimeServiceKind,
        start_reason: &str,
    ) -> Result<RuntimeServiceSnapshot, String> {
        self.restart_checked(app, service, start_reason, None).await
    }

    pub(super) async fn restart_checked(
        &self,
        app: Option<&AppHandle>,
        service: RuntimeServiceKind,
        start_reason: &str,
        expected: Option<ExpectedService>,
    ) -> Result<RuntimeServiceSnapshot, String> {
        validate_runtime_start_reason(start_reason)?;
        let _admission = self.migration.read().await;
        crate::maintenance::check_open()?;
        crate::data_migration::journal::require_settled(&self.migration_work_dir)?;
        let operation = self.operation(service);
        let _operation = operation.lock().await;
        if let Some(expected) = expected {
            self.require_expected(service, &expected).await?;
            self.retry_failed_verification();
        }
        if self.slot(service).lock().await.recovery.manual_stop {
            return Err("service_stopped: explicitly stopped".into());
        }
        self.stop_locked(app, service, StopPurpose::for_restart(start_reason))
            .await?;
        if service == RuntimeServiceKind::Voice {
            self.retire_tunnel(app).await?;
        }
        self.ensure_locked(app, service, start_reason, true).await
    }

    pub async fn cleanup_owned_children(&self) {
        self.cancel_startup();
        // Exit supersedes in-flight restarts, including one awaiting a drain
        // response. Do not queue behind the operation it needs to revoke.
        let drain = self.stop_locked(None, RuntimeServiceKind::Bridge, StopPurpose::Exit);
        match tokio::time::timeout(Duration::from_secs(16), drain).await {
            Ok(Ok(_)) => {}
            Ok(Err(error)) => log::warn!("bridge exit drain failed: {error}"),
            Err(_) => log::warn!("bridge exit drain timed out"),
        }
        for service in [RuntimeServiceKind::Bridge, RuntimeServiceKind::Voice] {
            let slot_ref = self.slot(service);
            let mut slot = slot_ref.lock().await;
            slot.withdraw();
            match terminate_service(&mut slot.child) {
                Ok(()) => {
                    slot.token = None;
                    slot.bridge_boot = None;
                    slot.snapshot.phase = RuntimeServicePhase::Stopped;
                    slot.snapshot.instance_id = None;
                }
                Err(error) => {
                    log::error!("failed to stop {} process tree: {error}", service.module());
                    slot.fail(
                        RuntimeServicePhase::Failed,
                        "process_tree_stop_failed",
                        error,
                    );
                }
            }
            self.publish(None, &mut slot);
        }
        if let Err(error) = self.retire_tunnel(None).await {
            log::error!("voice tunnel cleanup failed: {error}");
        }
    }

    fn cloudflared_executable(context: &RuntimeLaunchContext) -> Result<PathBuf, String> {
        match context {
            #[cfg(test)]
            RuntimeLaunchContext::Fixture { .. } => unreachable!(),
            RuntimeLaunchContext::Source(_) => std::env::var_os("AGENT_FRIEND_CLOUDFLARED_PATH")
                .map(PathBuf::from)
                .ok_or_else(|| {
                    "tunnel_binary_missing: AGENT_FRIEND_CLOUDFLARED_PATH is not configured"
                        .to_string()
                }),
            RuntimeLaunchContext::Packaged { launcher, .. } => {
                let executable = launcher
                    .parent()
                    .and_then(Path::parent)
                    .map(|root| root.join("vendor").join("cloudflared.exe"))
                    .ok_or_else(|| {
                        "tunnel_binary_missing: invalid packaged runtime layout".to_string()
                    })?;
                if !executable.is_file() {
                    return Err(format!(
                        "tunnel_binary_missing: packaged cloudflared is missing: {}",
                        executable.display()
                    ));
                }
                Ok(executable)
            }
        }
    }

    async fn readiness(
        &self,
        service: RuntimeServiceKind,
        token: &str,
        launch_context: &RuntimeLaunchContext,
        generation: u64,
        maintenance: bool,
    ) -> Result<Option<Readiness>, String> {
        let response = self
            .client
            .get(format!(
                "{}/internal/lifecycle/readiness",
                self.lifecycle_url(service)
            ))
            .header("X-Agent-Friend-Lifecycle-Token", token)
            .send()
            .await
            .map_err(|error| error.to_string())?;
        if !response.status().is_success() {
            return Ok(None);
        }
        let body: serde_json::Value = response.json().await.map_err(|error| error.to_string())?;
        self.observed_readiness.lock().await.insert(
            service,
            serde_json::json!({
                "service": body.get("service"),
                "buildId": body.get("buildId"),
                "profileId": body.get("profileId"),
                "buildIdentitySha256": body.get("buildIdentitySha256"),
                "status": body.get("status"),
            }),
        );
        Readiness::verify(&body, service, launch_context, generation, maintenance)
    }

    fn lifecycle_url(&self, service: RuntimeServiceKind) -> String {
        #[cfg(test)]
        if let Some(url) = &self.control_url {
            return url.clone();
        }
        service.base_url()
    }

    pub async fn install_integrity_runtime_evidence(&self) -> serde_json::Value {
        let observed = self.observed_readiness.lock().await;
        serde_json::json!({
            "observedReadiness": {
                "bridge": observed.get(&RuntimeServiceKind::Bridge),
                "voice": observed.get(&RuntimeServiceKind::Voice),
            },
            "jobObject": {
                "packaged": install_contract::embedded_identity().is_ok_and(|value| value.is_some()),
                "created": self.process_job.is_some(),
                "assignedCount": self.process_job.as_ref().map(|job| job.assigned_count()).unwrap_or(0),
            }
        })
    }
}

fn validate_readiness_identity(
    body: &serde_json::Value,
    service: RuntimeServiceKind,
    launch_context: &RuntimeLaunchContext,
) -> Result<(), String> {
    if body["service"] != service.command() {
        return Err("runtime_identity_mismatch: unexpected service".into());
    }
    if let RuntimeLaunchContext::Packaged {
        identity,
        identity_sha256,
        ..
    } = launch_context
    {
        let observed = (
            body.get("service").and_then(|value| value.as_str()),
            body.get("buildId").and_then(|value| value.as_str()),
            body.get("profileId").and_then(|value| value.as_str()),
            body.get("buildIdentitySha256")
                .and_then(|value| value.as_str()),
        );
        let expected = (
            service.command(),
            identity.build_id.as_str(),
            identity.profile_id.as_str(),
            identity_sha256.as_str(),
        );
        if observed
            != (
                Some(expected.0),
                Some(expected.1),
                Some(expected.2),
                Some(expected.3),
            )
        {
            return Err(format!(
                    "runtime_identity_mismatch: expected service/build/profile/hash {:?}, observed {:?}",
                    expected, observed
                ));
        }
    }
    Ok(())
}

fn discover_packaged_runtime(
    resource_dir: Option<&Path>,
    observer: Option<&Arc<RuntimeObserver>>,
    check: &(dyn Fn() -> Result<(), String> + Sync),
) -> Result<Option<RuntimeLaunchContext>, String> {
    let phase =
        observer.map(|observer| observer.phase("payload-verification", serde_json::json!({})));
    let mut metrics = install_contract::VerificationMetrics::default();
    let result = install_contract::discover_active_payload_with_metrics_cancellable(
        resource_dir,
        &mut metrics,
        check,
    );
    if let Some(phase) = phase {
        phase.finish_with_context(
            result.is_ok(),
            serde_json::json!({
                "verification": metrics,
                "applicable": !matches!(&result, Ok(None)),
            }),
        );
    }
    let Some(active) = result? else {
        return Ok(None);
    };
    let version_history = install_contract::version_history::resolve(
        &active.install_root,
        &active.receipt,
        &active.identity,
    );
    let runtime_root = active.runtime_root;
    let launcher = runtime_root.join("python").join("agent-friend-runtime.exe");
    let memory_model_dir = runtime_root.join("models").join("bge-small-zh-v1.5");
    let managed_python_root = runtime_root.join("execution-environments").join("python");
    if launcher.is_file()
        && memory_model_dir.is_dir()
        && managed_python_root.join("identity.json").is_file()
        && managed_python_root
            .join("base")
            .join("python.exe")
            .is_file()
        && managed_python_root.join("bin").join("uv.exe").is_file()
    {
        Ok(Some(RuntimeLaunchContext::Packaged {
            activation: Activation {
                install_root: active.install_root,
                payload_root: active.payload_root,
                receipt: active.receipt,
                invalid: Default::default(),
            },
            launcher,
            memory_model_dir,
            identity: active.identity,
            identity_sha256: active.identity_sha256,
            version_history,
            profile: active.profile,
        }))
    } else {
        Err("install_integrity_required_runtime_missing".to_string())
    }
}

impl RuntimeLaunchContext {
    fn readiness_timeout(&self, service: RuntimeServiceKind) -> Duration {
        match (self, service) {
            (Self::Packaged { .. }, RuntimeServiceKind::Voice) => PACKAGED_VOICE_READINESS_TIMEOUT,
            _ => READINESS_TIMEOUT,
        }
    }

    fn port(&self, service: RuntimeServiceKind) -> u16 {
        match self {
            #[cfg(test)]
            Self::Fixture { port, .. } => *port,
            Self::Packaged { profile, .. } => match service {
                RuntimeServiceKind::Bridge => profile.bridge_port,
                RuntimeServiceKind::Voice => profile.voice_port,
            },
            Self::Source(_) => service.port(),
        }
    }
}

fn spawn_service(
    context: &RuntimeLaunchContext,
    service: RuntimeServiceKind,
    token: &str,
    voice_public_url: Option<&str>,
    process_job: Option<&PackagedProcessJob>,
    supervisor_generation: u64,
    start_reason: &str,
    maintenance: bool,
) -> Result<ServiceProcess, String> {
    let mut command = match context {
        #[cfg(test)]
        RuntimeLaunchContext::Fixture { port, scenario } => {
            lifecycle_tests::command(*port, scenario, service)
        }
        RuntimeLaunchContext::Source(root) => {
            let mut command = super::source::command(root, service)?;
            command
                .env_remove("AGENT_FRIEND_BUILD_IDENTITY_JSON")
                .env_remove(install_contract::version_history::ENV_NAME);
            command
        }
        RuntimeLaunchContext::Packaged {
            launcher,
            memory_model_dir,
            identity,
            profile,
            version_history,
            ..
        } => {
            let mut command = Command::new(launcher);
            let codex_executable = launcher
                .parent()
                .and_then(Path::parent)
                .unwrap_or_else(|| Path::new("."))
                .join("vendor")
                .join("codex")
                .join("bin")
                .join("codex.exe");
            let execution_environment_root = launcher
                .parent()
                .and_then(Path::parent)
                .unwrap_or_else(|| Path::new("."))
                .join("execution-environments");
            command
                .args([service.command(), "--config-mode", "desktop"])
                .current_dir(launcher.parent().unwrap_or_else(|| Path::new(".")))
                .env("AGENT_FRIEND_MEMORY_MODEL_DIR", memory_model_dir)
                .env("AGENT_FRIEND_CODEX_EXECUTABLE", codex_executable)
                .env(
                    "AGENT_FRIEND_EXECUTION_ENVIRONMENT_ROOT",
                    execution_environment_root,
                )
                .env("AGENT_BRIDGE_DEV_MODE", "false")
                .env("AGENT_BRIDGE_PORT", profile.bridge_port.to_string())
                .env("VOICE_BRIDGE_PORT", profile.voice_port.to_string())
                .env(
                    "AGENT_BRIDGE_VOICE_BRIDGE_BASE_URL",
                    format!("http://127.0.0.1:{}", profile.voice_port),
                )
                .env(
                    "VOICE_BRIDGE_AGENT_BRIDGE_URL",
                    format!("http://127.0.0.1:{}", profile.bridge_port),
                )
                .env("AGENT_FRIEND_KEYRING_SERVICE", &profile.keyring_service)
                .env(
                    "AGENT_FRIEND_SETTINGS_BUNDLE_ID",
                    &profile.settings_namespace,
                )
                .env("AGENT_FRIEND_DATA_DIR", paths::user_data_dir())
                .env("AGENT_FRIEND_LOG_DIR", paths::log_dir())
                .env(
                    "AGENT_FRIEND_BUILD_IDENTITY_JSON",
                    serde_json::to_string(identity)
                        .map_err(|error| format!("runtime_identity_serialize_failed: {error}"))?,
                )
                .env(
                    install_contract::version_history::ENV_NAME,
                    version_history.to_string(),
                );
            command.stdout(Stdio::piped()).stderr(Stdio::piped());
            configure_packaged_process(&mut command);
            command
        }
    };
    if let Some(public_url) = voice_public_url {
        command.env("VOICE_BRIDGE_PUBLIC_URL", public_url);
    }
    command.env_remove("AGENT_FRIEND_BRIDGE_MIGRATION_ONLY");
    command.env_remove("AGENT_FRIEND_MAINTENANCE_OWNER");
    if maintenance {
        command.env("AGENT_FRIEND_BRIDGE_MIGRATION_ONLY", "1");
        if let Some(owner) = crate::maintenance::owner_token() {
            command.env("AGENT_FRIEND_MAINTENANCE_OWNER", owner);
        }
    }
    command
        .env(
            "AGENT_FRIEND_MEMORY_INSPECTOR_ENABLED",
            if crate::owner_capabilities::local_capabilities().memory_inspector {
                "true"
            } else {
                "false"
            },
        )
        .env("AGENT_FRIEND_LIFECYCLE_TOKEN", token)
        .env(
            "AGENT_FRIEND_BRIDGE_SUPERVISOR_GENERATION",
            supervisor_generation.to_string(),
        )
        .env("AGENT_FRIEND_BRIDGE_START_REASON", start_reason)
        .env("PYTHONUTF8", "1")
        .env("PYTHONIOENCODING", "utf-8")
        .stdin(Stdio::null());
    let mut process = ServiceProcess::spawn(&mut command, process_job)
        .map_err(|error| format!("failed to launch {}: {error}", service.module()))?;
    if matches!(context, RuntimeLaunchContext::Packaged { .. }) {
        let name = match service {
            RuntimeServiceKind::Bridge => "runtime-bridge.log",
            RuntimeServiceKind::Voice => "runtime-voice.log",
        };
        process.capture_output(&paths::log_dir().join(name))?;
    }
    Ok(process)
}

fn spawn_quick_tunnel(
    executable: &Path,
    port: u16,
    process_job: Option<&PackagedProcessJob>,
    context: &RuntimeLaunchContext,
    shutdown: &tokio::sync::watch::Receiver<bool>,
) -> Result<(Child, String), String> {
    let mut command = Command::new(executable);
    command
        .args([
            "tunnel",
            "--no-autoupdate",
            "--url",
            &format!("http://127.0.0.1:{port}"),
        ])
        .stdin(Stdio::null())
        .stdout(Stdio::null())
        .stderr(Stdio::piped());
    configure_packaged_process(&mut command);
    let mut child = Discovery::while_open(shutdown, || {
        context.validate_activation()?;
        command
            .spawn()
            .map_err(|error| format!("tunnel_start_failed: failed to launch cloudflared: {error}"))
    })?;
    if let Some(job) = process_job {
        if let Err(error) = job.assign(&child) {
            let _ = child.kill();
            let _ = child.wait();
            return Err(format!("tunnel_start_failed: job assign failed: {error}"));
        }
    }
    let stderr = child
        .stderr
        .take()
        .ok_or_else(|| "tunnel_start_failed: cloudflared stderr pipe is unavailable".to_string())?;
    let (sender, receiver) = mpsc::channel();
    thread::spawn(move || {
        let mut sent = false;
        for line in BufReader::new(stderr).lines().map_while(Result::ok) {
            log::info!("cloudflared: {line}");
            if !sent {
                if let Some(url) = quick_tunnel_url(&line) {
                    let _ = sender.send(url);
                    sent = true;
                }
            }
        }
    });
    match receiver.recv_timeout(Duration::from_secs(25)) {
        Ok(url) => Ok((child, url)),
        Err(mpsc::RecvTimeoutError::Timeout) => {
            let _ = child.kill();
            let _ = child.wait();
            Err(
                "tunnel_url_timeout: cloudflared did not provide a Quick Tunnel URL within 25 seconds"
                    .to_string(),
            )
        }
        Err(mpsc::RecvTimeoutError::Disconnected) => {
            let status = child
                .try_wait()
                .ok()
                .flatten()
                .map(|value| value.to_string())
                .unwrap_or_else(|| "unknown status".to_string());
            let _ = child.kill();
            let _ = child.wait();
            Err(format!(
                "tunnel_exited_early: cloudflared exited before providing a Quick Tunnel URL: {status}"
            ))
        }
    }
}

fn quick_tunnel_url(line: &str) -> Option<String> {
    line.split_whitespace()
        .map(|part| {
            part.trim_matches(|character: char| {
                matches!(character, '|' | ',' | ';' | '(' | ')' | '[' | ']')
            })
        })
        .find(|part| part.starts_with("https://") && part.contains(".trycloudflare.com"))
        .map(ToString::to_string)
}

#[cfg(target_os = "windows")]
fn configure_packaged_process(command: &mut Command) {
    use std::os::windows::process::CommandExt;
    const CREATE_NO_WINDOW: u32 = 0x0800_0000;
    command.creation_flags(CREATE_NO_WINDOW);
}

#[cfg(not(target_os = "windows"))]
fn configure_packaged_process(_command: &mut Command) {}

fn port_is_occupied(port: u16) -> bool {
    TcpStream::connect_timeout(
        &SocketAddr::new(IpAddr::V4(Ipv4Addr::LOCALHOST), port),
        Duration::from_millis(150),
    )
    .is_ok()
}

fn generate_token() -> String {
    let mut bytes = [0_u8; 32];
    OsRng.fill_bytes(&mut bytes);
    bytes.iter().map(|byte| format!("{byte:02x}")).collect()
}

fn terminate_service(child: &mut Option<ServiceProcess>) -> Result<(), String> {
    if let Some(owned) = child.as_mut() {
        owned.terminate().map_err(|error| error.to_string())?;
    }
    *child = None;
    Ok(())
}

fn emit(app: Option<&AppHandle>, snapshot: &RuntimeServiceSnapshot) {
    if let Some(app) = app {
        if let Err(error) = app.emit(EVENT_CHANGED, snapshot.clone()) {
            log::warn!("runtime service state event failed: {error}");
        }
    }
}

fn error_message(snapshot: &RuntimeServiceSnapshot) -> String {
    snapshot
        .error
        .as_ref()
        .map(|error| format!("{}: {}", error.code, error.message))
        .unwrap_or_else(|| "runtime service operation failed".to_string())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn token_is_random_and_not_empty() {
        let first = generate_token();
        let second = generate_token();
        assert_eq!(first.len(), 64);
        assert_ne!(first, second);
    }

    #[test]
    fn service_mapping_is_explicit() {
        assert_eq!(RuntimeServiceKind::Bridge.module(), "agent_bridge");
        assert_eq!(RuntimeServiceKind::Bridge.port(), 18800);
        assert_eq!(RuntimeServiceKind::Voice.module(), "voice_bridge");
        assert_eq!(RuntimeServiceKind::Voice.port(), 18900);
    }

    #[test]
    fn runtime_start_reason_allowlist_distinguishes_configuration_epochs() {
        for reason in [
            "controlled_restart",
            "default_model_changed",
            "model_provider_changed",
            "request_settings_changed",
            "host_resume_unknown",
        ] {
            assert_eq!(validate_runtime_start_reason(reason), Ok(reason));
        }
        assert!(validate_runtime_start_reason("guessed_crash").is_err());
    }

    #[test]
    fn starting_a_retry_keeps_the_previous_failure_for_diagnostics() {
        let mut slot = ServiceSlot::new(RuntimeServiceKind::Bridge);
        slot.begin(RuntimeServicePhase::Starting);
        slot.fail(
            RuntimeServicePhase::Failed,
            "process_exited_early",
            "service exited".to_string(),
        );

        slot.begin(RuntimeServicePhase::Starting);

        assert!(slot.snapshot.error.is_none());
        assert_eq!(
            slot.snapshot
                .last_error
                .as_ref()
                .map(|error| error.code.as_str()),
            Some("process_exited_early")
        );
    }

    #[test]
    fn confirmed_activity_block_preserves_last_error() {
        let mut slot = ServiceSlot::new(RuntimeServiceKind::Voice);
        slot.begin(RuntimeServicePhase::Starting);
        slot.snapshot.phase = RuntimeServicePhase::Ready;

        let error = slot.confirmed_activity_block();

        assert!(error.contains("service_activity_blocked"));
        assert_eq!(slot.snapshot.phase, RuntimeServicePhase::Ready);
        assert!(slot.snapshot.error.is_none());
        assert_eq!(
            slot.snapshot
                .last_error
                .as_ref()
                .map(|item| item.code.as_str()),
            Some("service_activity_blocked")
        );
    }

    #[test]
    fn missing_source_root_is_explicitly_unavailable() {
        tauri::async_runtime::block_on(async {
            let supervisor = RuntimeServiceSupervisor::unavailable(
                "runtime_unavailable",
                std::env::temp_dir().join(format!("af-no-migration-{}", rand::random::<u64>())),
            );
            let error = supervisor
                .start(None, RuntimeServiceKind::Bridge)
                .await
                .expect_err("missing root must fail");
            assert!(error.contains("runtime_unavailable"));
            assert_eq!(
                supervisor.snapshot(RuntimeServiceKind::Bridge).await.phase,
                RuntimeServicePhase::Unavailable
            );
        });
    }

    #[tokio::test]
    async fn migration_waits_for_in_flight_starts_and_blocks_restart_until_recovery() {
        let work =
            std::env::temp_dir().join(format!("af-runtime-migration-{}", rand::random::<u64>()));
        let supervisor =
            RuntimeServiceSupervisor::unavailable("fixture runtime unavailable", work.clone());
        let operation = supervisor.operation(RuntimeServiceKind::Bridge);
        let hold = operation.lock().await;
        let start = supervisor.start(None, RuntimeServiceKind::Bridge);
        tokio::pin!(start);
        tokio::select! {
            biased;
            result = &mut start => panic!("in-flight start unexpectedly finished: {result:?}"),
            _ = std::future::ready(()) => {}
        }
        let migration = supervisor.reserve_data_migration();
        tokio::pin!(migration);
        tokio::select! {
            biased;
            _ = &mut migration => panic!("migration overtook the in-flight start"),
            _ = std::future::ready(()) => {}
        }
        drop(hold);
        assert!(start
            .await
            .unwrap_err()
            .contains("fixture runtime unavailable"));
        let guard = migration.await;
        let restart = supervisor.restart(None, RuntimeServiceKind::Bridge);
        tokio::pin!(restart);
        tokio::select! {
            biased;
            result = &mut restart => panic!("restart during migration: {result:?}"),
            _ = std::future::ready(()) => {}
        }
        let previous_generation = supervisor
            .snapshot(RuntimeServiceKind::Bridge)
            .await
            .generation;
        let operation = work.join("op");
        std::fs::create_dir_all(&operation).unwrap();
        std::fs::write(
            operation.join("journal.json"),
            br#"{"schemaVersion":1,"phase":"filesSwapping"}"#,
        )
        .unwrap();
        drop(guard);
        assert!(restart
            .await
            .unwrap_err()
            .contains("migration_recovery_required"));
        assert!(supervisor
            .start(None, RuntimeServiceKind::Bridge)
            .await
            .unwrap_err()
            .contains("migration_recovery_required"));
        assert_eq!(
            supervisor
                .snapshot(RuntimeServiceKind::Bridge)
                .await
                .generation,
            previous_generation
        );
        std::fs::remove_dir_all(work).unwrap();
    }

    #[test]
    fn parses_quick_tunnel_url_from_cloudflared_output() {
        assert_eq!(
            quick_tunnel_url("INF | https://quiet-tree.trycloudflare.com |"),
            Some("https://quiet-tree.trycloudflare.com".to_string())
        );
        assert_eq!(quick_tunnel_url("INF retrying connection"), None);
    }

    #[test]
    fn packaged_paths_are_stable_and_do_not_require_python() {
        let context = RuntimeLaunchContext::Packaged {
            activation: test_activation(),
            launcher: PathBuf::from(
                "C:/Program Files/agent-friend/packages/build-123/runtime/python/agent-friend-runtime.exe",
            ),
            memory_model_dir: PathBuf::from(
                "C:/Program Files/agent-friend/packages/build-123/runtime/models/bge-small-zh-v1.5",
            ),
            identity: install_contract::BuildIdentity {
                schema_version: 1,
                product_version: "1.2.3".to_string(),
                build_id: "build-123".to_string(),
                source_commit: "a".repeat(40),
                source_tree_sha256: "b".repeat(64),
                dirty: false,
                build_mode: "formal".to_string(),
                distribution: "ordinary".to_string(),
                profile_id: "production".to_string(),
            },
            identity_sha256: "c".repeat(64),
            version_history: serde_json::Value::Null,
            profile: install_contract::embedded_profile().unwrap(),
        };
        match context {
            RuntimeLaunchContext::Packaged {
                launcher,
                memory_model_dir,
                ..
            } => {
                assert!(launcher.ends_with("agent-friend-runtime.exe"));
                assert!(memory_model_dir.ends_with("bge-small-zh-v1.5"));
            }
            _ => panic!("expected packaged context"),
        }
    }

    #[test]
    fn packaged_runtime_without_embedded_identity_is_not_guessed_from_paths() {
        let resource_dir = std::env::temp_dir().join(format!(
            "agent-friend-resource-discovery-{}",
            rand::random::<u64>()
        ));
        let runtime = resource_dir
            .join("packages")
            .join("build-123")
            .join("runtime");
        let launcher = runtime.join("python").join("agent-friend-runtime.exe");
        let model = runtime.join("models").join("bge-small-zh-v1.5");
        std::fs::create_dir_all(launcher.parent().unwrap()).unwrap();
        std::fs::create_dir_all(&model).unwrap();
        std::fs::write(&launcher, b"test").unwrap();

        let context = discover_packaged_runtime(Some(&resource_dir), None, &|| Ok(())).unwrap();

        assert!(context.is_none());
        std::fs::remove_dir_all(resource_dir).unwrap();
    }

    fn test_activation() -> Activation {
        Activation {
            install_root: PathBuf::new(),
            payload_root: PathBuf::from("packages/build-123"),
            receipt: install_contract::ActiveInstallReceipt {
                schema_version: 1,
                profile_id: "production".into(),
                build_identity_sha256: "c".repeat(64),
                build_id: "build-123".into(),
                payload_relative_path: "packages/build-123".into(),
                payload_manifest_sha256: "e".repeat(64),
                activated_at: "test-activation".into(),
                transaction_id: "first".into(),
                version_history: None,
            },
            invalid: Default::default(),
        }
    }

    fn packaged_test_context() -> RuntimeLaunchContext {
        RuntimeLaunchContext::Packaged {
            activation: test_activation(),
            launcher: PathBuf::from("runtime.exe"),
            memory_model_dir: PathBuf::from("model"),
            identity: install_contract::BuildIdentity {
                schema_version: 1,
                product_version: "1.2.3".to_string(),
                build_id: "build-123".to_string(),
                source_commit: "a".repeat(40),
                source_tree_sha256: "b".repeat(64),
                dirty: false,
                build_mode: "formal".to_string(),
                distribution: "ordinary".to_string(),
                profile_id: "production".to_string(),
            },
            identity_sha256: "c".repeat(64),
            version_history: serde_json::Value::Null,
            profile: install_contract::embedded_profile().unwrap(),
        }
    }

    #[test]
    fn changed_activation_invalidates_every_copy_of_the_verified_context() {
        let root = std::env::temp_dir().join(format!("af-activation-{}", rand::random::<u64>()));
        std::fs::create_dir_all(&root).unwrap();
        let mut context = packaged_test_context();
        let RuntimeLaunchContext::Packaged { activation, .. } = &mut context else {
            unreachable!()
        };
        activation.install_root = root.clone();
        let receipt = activation.receipt.clone();
        let path = root.join(install_contract::ACTIVE_INSTALL_FILE);
        let write = |receipt: &install_contract::ActiveInstallReceipt| {
            std::fs::write(&path, serde_json::to_vec(receipt).unwrap()).unwrap()
        };
        write(&receipt);
        context.validate_activation().unwrap();
        let other_consumer = context.clone();
        let mut replaced = receipt.clone();
        replaced.transaction_id = "second".into();
        write(&replaced);
        assert!(context.validate_activation().is_err());
        write(&receipt);
        assert!(other_consumer.validate_activation().is_err());
        std::fs::remove_file(path).unwrap();
        std::fs::remove_dir(root).unwrap();
    }

    #[tokio::test]
    async fn reading_user_avatar_assets_does_not_request_an_installation_or_start_a_service() {
        let root = std::env::temp_dir().join(format!("af-avatar-read-{}", rand::random::<u64>()));
        let supervisor = RuntimeServiceSupervisor::with_discovery(
            Discovery::new(|_| panic!("a local user asset read started payload verification")),
            None,
            root,
            None,
        );
        assert_eq!(supervisor.with_avatar_data(|| Ok(17)).await.unwrap(), 17);
        assert_eq!(
            supervisor
                .snapshot(RuntimeServiceKind::Bridge)
                .await
                .generation,
            0
        );
        supervisor.cancel_startup();
        assert!(supervisor
            .with_avatar_data(|| -> Result<(), String> { panic!("exit allowed avatar read") })
            .await
            .is_err());
    }

    #[tokio::test]
    async fn verified_avatar_work_cannot_overtake_or_outlive_migration_admission() {
        let root =
            std::env::temp_dir().join(format!("af-avatar-migration-{}", rand::random::<u64>()));
        let supervisor = Arc::new(RuntimeServiceSupervisor::with_discovery(
            Discovery::new(|_| Ok(RuntimeLaunchContext::Source("repo".into()))),
            None,
            root.clone(),
            None,
        ));
        let (entered, mut active) = tokio::sync::mpsc::unbounded_channel();
        let (release, wait) = mpsc::channel();
        let task_supervisor = supervisor.clone();
        let request = tokio::spawn(async move {
            task_supervisor
                .with_avatar_seeds(move |root| {
                    assert!(root.is_none());
                    entered.send(()).unwrap();
                    wait.recv().unwrap();
                    Ok(())
                })
                .await
        });
        active.recv().await.unwrap();
        request.abort();
        let migration = supervisor.reserve_data_migration();
        tokio::pin!(migration);
        tokio::select! {
            biased;
            _ = &mut migration => panic!("migration overtook a cancelled caller's active copy"),
            _ = std::future::ready(()) => {}
        }
        release.send(()).unwrap();
        let admission = migration.await;
        let operation = root.join("op");
        std::fs::create_dir_all(&operation).unwrap();
        std::fs::write(
            operation.join("journal.json"),
            br#"{"schemaVersion":1,"phase":"filesSwapping"}"#,
        )
        .unwrap();
        drop(admission);
        let error = supervisor
            .with_avatar_seeds(|_| -> Result<(), String> {
                panic!("pending recovery allowed avatar writes")
            })
            .await
            .unwrap_err();
        assert!(error.contains("migration_recovery_required"));
        let read = supervisor
            .with_avatar_data(|| -> Result<(), String> {
                panic!("read-only preview bypassed an unfinished import")
            })
            .await
            .unwrap_err();
        assert!(read.contains("migration_recovery_required"));
        let voice = supervisor
            .prepare_voice_runtime(
                None,
                "call",
                &ExpectedService {
                    service: RuntimeServiceKind::Voice,
                    generation: 0,
                    revision: 0,
                    instance_id: None,
                    host_id: String::new(),
                },
            )
            .await
            .unwrap_err();
        assert!(voice.contains("migration_recovery_required"));
        std::fs::remove_dir_all(root).unwrap();
    }

    #[test]
    fn packaged_readiness_requires_exact_service_build_profile_and_hash() {
        let context = packaged_test_context();
        let matching = serde_json::json!({
            "status": "ready",
            "service": "bridge",
            "buildId": "build-123",
            "profileId": "production",
            "buildIdentitySha256": "c".repeat(64),
        });
        validate_readiness_identity(&matching, RuntimeServiceKind::Bridge, &context).unwrap();
        let mut stale = matching;
        stale["buildId"] = serde_json::json!("old-build");
        assert!(
            validate_readiness_identity(&stale, RuntimeServiceKind::Bridge, &context)
                .expect_err("stale runtime must be rejected")
                .starts_with("runtime_identity_mismatch")
        );
    }

    #[test]
    fn readiness_deadlines_cover_bridge_cold_start_and_preserve_voice_policy() {
        let packaged = packaged_test_context();
        let source = RuntimeLaunchContext::Source(PathBuf::from("repo"));
        for context in [&source, &packaged] {
            assert_eq!(
                context.readiness_timeout(RuntimeServiceKind::Bridge),
                Duration::from_secs(60)
            );
        }
        assert_eq!(
            source.readiness_timeout(RuntimeServiceKind::Voice),
            Duration::from_secs(60)
        );
        assert_eq!(
            packaged.readiness_timeout(RuntimeServiceKind::Voice),
            Duration::from_secs(10)
        );
    }

    #[cfg(target_os = "windows")]
    #[test]
    fn dropping_packaged_job_terminates_assigned_child() {
        let mut child = Command::new("cmd.exe")
            .args(["/C", "ping -n 30 127.0.0.1 > nul"])
            .spawn()
            .unwrap();
        let job = PackagedProcessJob::new().unwrap();
        job.assign(&child).unwrap();
        drop(job);

        let deadline = std::time::Instant::now() + Duration::from_secs(5);
        while std::time::Instant::now() < deadline {
            if child.try_wait().unwrap().is_some() {
                return;
            }
            std::thread::sleep(Duration::from_millis(50));
        }
        let _ = child.kill();
        panic!("assigned child survived Job Object close");
    }
}
