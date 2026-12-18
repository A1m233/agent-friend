//! One recovery budget per owned service. A window may ask for reconciliation,
//! but neither a lost HTTP response nor an occupied port authorizes replacement.
use super::*;
use crate::runtime_services::process::TreeStatus;
use tokio::time::Instant;

const DELAYS: [Duration; 3] = [
    Duration::ZERO,
    Duration::from_secs(2),
    Duration::from_secs(8),
];
const STABLE: Duration = Duration::from_secs(60);
const CHECK_INTERVAL: Duration = Duration::from_secs(1);
const PROBE_INTERVAL: Duration = Duration::from_secs(5);

#[derive(Default)]
pub(super) struct Recovery {
    pub(super) manual_stop: bool,
    attempts: usize,
    retry_at: Option<Instant>,
    stable_since: Option<Instant>,
    probe_at: Option<Instant>,
    descendant_check: Option<Instant>,
}

impl ServiceSlot {
    pub(super) fn withdraw(&mut self) {
        self.recovery = Recovery {
            manual_stop: true,
            ..Default::default()
        };
        self.snapshot.desired = false;
        self.snapshot.recovering = false;
    }

    fn update_budget(&mut self, now: Instant) {
        if self
            .recovery
            .stable_since
            .is_some_and(|since| now.duration_since(since) >= STABLE)
        {
            self.recovery.attempts = 0;
            self.recovery.stable_since = None;
        }
    }

    fn schedule_failure(&mut self, now: Instant) {
        self.snapshot.recovering = false;
        self.recovery.retry_at = None;
        self.recovery.stable_since = None;
        if self.maintenance
            || !self.snapshot.desired
            || self.child.is_some()
            || !self.snapshot.error.as_ref().is_some_and(|error| {
                matches!(
                    error.code.as_str(),
                    "service_process_exited"
                        | "launch_failed"
                        | "process_exited_early"
                        | "readiness_timeout"
                )
            })
        {
            return;
        }
        if let Some(delay) = DELAYS.get(self.recovery.attempts) {
            self.snapshot.recovering = true;
            self.recovery.retry_at = Some(now + *delay);
        } else {
            let cause = error_message(&self.snapshot);
            self.fail(
                RuntimeServicePhase::Failed,
                "service_recovery_exhausted",
                format!("automatic recovery paused; retry manually ({cause})"),
            );
        }
    }
}

impl RuntimeServiceSupervisor {
    pub(crate) fn subscribe(
        &self,
        service: RuntimeServiceKind,
    ) -> watch::Receiver<RuntimeServiceSnapshot> {
        self.changes[&service].subscribe()
    }

    pub(super) fn publish(&self, app: Option<&AppHandle>, slot: &mut ServiceSlot) {
        let now = Instant::now();
        if slot.snapshot.phase != RuntimeServicePhase::Ready {
            slot.recovery.stable_since = None;
        }
        match slot.snapshot.phase {
            RuntimeServicePhase::Ready => {
                slot.recovery.stable_since.get_or_insert(now);
                slot.snapshot.recovering = false;
                slot.recovery.retry_at = None;
                slot.recovery.probe_at = None;
            }
            RuntimeServicePhase::Failed | RuntimeServicePhase::Unavailable => {
                slot.schedule_failure(now);
            }
            RuntimeServicePhase::Stopped => {
                slot.snapshot.instance_id = None;
                slot.snapshot.recovering = false;
                slot.recovery.probe_at = None;
                slot.recovery.retry_at = None;
                slot.recovery.descendant_check = None;
            }
            RuntimeServicePhase::Quiescing
            | RuntimeServicePhase::Stopping
            | RuntimeServicePhase::Blocked => {
                slot.snapshot.recovering = false;
                slot.recovery.retry_at = None;
                if slot.snapshot.phase != RuntimeServicePhase::Blocked {
                    slot.recovery.probe_at = None;
                }
            }
            RuntimeServicePhase::Starting => {}
        }
        slot.snapshot.revision += 1;
        self.changes[&slot.snapshot.service].send_replace(slot.snapshot.clone());
        emit(app, &slot.snapshot);
    }

    pub(crate) fn request_probe(&self) {
        self.probe.send_replace(());
    }

    pub(crate) fn finish_bootstrap(&self) {
        self.bootstrapping.send_replace(false);
    }

    /// An early WebView request must not compete with journal recovery.
    /// Surface discovery errors so a user can explicitly request a new attempt.
    pub(super) async fn await_bootstrap(
        &self,
        service: RuntimeServiceKind,
        retry_revision: Option<u64>,
    ) -> Result<(), String> {
        let mut pending = self.bootstrapping.subscribe();
        let mut shutdown = self.discovery.shutdown_signal();
        let mut state = self.subscribe(service);
        while *pending.borrow_and_update() {
            self.discovery.check_open()?;
            {
                let current = state.borrow_and_update();
                if current.phase == RuntimeServicePhase::Unavailable
                    && Some(current.revision) != retry_revision
                {
                    return Err(error_message(&current));
                }
            }
            tokio::select! {
                _ = shutdown.changed() => return Err("runtime_startup_cancelled".into()),
                _ = pending.changed() => {},
                _ = state.changed() => {},
            }
        }
        Ok(())
    }

    pub(crate) fn spawn_observer(self: &Arc<Self>, app: AppHandle) {
        self.bootstrapping.send_replace(true);
        for service in [RuntimeServiceKind::Bridge, RuntimeServiceKind::Voice] {
            let supervisor = Arc::downgrade(self);
            let app = app.clone();
            let mut shutdown = self.discovery.shutdown_signal();
            let mut probe = self.probe.subscribe();
            let mut state = self.subscribe(service);
            tauri::async_runtime::spawn(async move {
                loop {
                    let watch_tree = {
                        let current = state.borrow_and_update();
                        current.recovering
                            || matches!(
                                current.phase,
                                RuntimeServicePhase::Ready | RuntimeServicePhase::Blocked
                            )
                    };
                    let force = tokio::select! {
                        _ = shutdown.changed() => return,
                        _ = probe.changed() => true,
                        _ = state.changed() => {
                            if !state.borrow().recovering { continue; }
                            false
                        },
                        _ = tokio::time::sleep(CHECK_INTERVAL), if watch_tree => false,
                    };
                    let Some(manager) = supervisor.upgrade() else {
                        return;
                    };
                    if manager.discovery.check_open().is_err() {
                        return;
                    }
                    manager.observe(Some(&app), service, force).await;
                }
            });
        }
    }

    // Never wait behind migration or a control operation. The next observation
    // starts from fresh facts. No timer holds an admission or operation guard.
    pub(super) async fn observe(
        &self,
        app: Option<&AppHandle>,
        service: RuntimeServiceKind,
        force: bool,
    ) {
        let Ok(_admission) = self.migration.try_read() else {
            return;
        };
        if crate::maintenance::check_open().is_err() || self.discovery.check_open().is_err() {
            return;
        }
        let operation = self.operation(service);
        let Ok(_operation) = operation.try_lock() else {
            return;
        };
        self.inspect_locked(app, service, force).await;
        let should_recover = {
            let slot_ref = self.slot(service);
            let slot = slot_ref.lock().await;
            slot.snapshot.desired
                && slot.child.is_none()
                && slot
                    .recovery
                    .retry_at
                    .is_some_and(|when| when <= Instant::now())
        };
        if should_recover {
            let _ = self
                .ensure_locked(app, service, "service_recovery", false)
                .await;
        }
    }

    pub(super) async fn require_expected(
        &self,
        service: RuntimeServiceKind,
        expected: &ExpectedService,
    ) -> Result<(), String> {
        if !expected.matches(&self.snapshot(service).await) {
            return Err("stale_service_control: service state changed".into());
        }
        Ok(())
    }

    pub(in crate::runtime_services) async fn checked_snapshot(
        &self,
        app: Option<&AppHandle>,
        service: RuntimeServiceKind,
        expected: Option<&ExpectedService>,
    ) -> RuntimeServiceSnapshot {
        let operation = self.operation(service);
        if let Ok(_admission) = self.migration.try_read() {
            // An explicit loss-of-contact probe may have raced a healthy
            // client's native check. Do not lose it on a busy operation.
            if let Some(expected) = expected {
                let _operation = operation.lock().await;
                let current = expected.matches(&self.changes[&service].borrow());
                if current
                    && self.discovery.check_open().is_ok()
                    && crate::maintenance::check_open().is_ok()
                {
                    self.inspect_locked(app, service, true).await;
                }
            } else if let Ok(_operation) = operation.try_lock() {
                if self.discovery.check_open().is_ok() && crate::maintenance::check_open().is_ok() {
                    self.inspect_locked(app, service, false).await;
                }
            }
        }
        self.snapshot(service).await
    }

    /// Called with the service operation held. Observation never sends shutdown
    /// or resume and never promotes a blocked shutdown back to ready.
    pub(super) async fn inspect_locked(
        &self,
        app: Option<&AppHandle>,
        service: RuntimeServiceKind,
        force: bool,
    ) {
        let slot_ref = self.slot(service);
        let mut slot = slot_ref.lock().await;
        let now = Instant::now();
        if slot.snapshot.phase != RuntimeServicePhase::Ready && slot.recovery.probe_at.is_none() {
            return;
        }
        slot.update_budget(now);
        let status = slot.child.as_mut().map(ServiceProcess::status);
        let mut launcher_changed = false;
        match status {
            Some(Ok(TreeStatus::Exited(status))) => {
                let reaped = slot.child.take();
                slot.token = None;
                slot.bridge_boot = None;
                slot.snapshot.instance_id = None;
                slot.recovery.probe_at = None;
                slot.recovery.descendant_check = None;
                slot.fail(
                    RuntimeServicePhase::Failed,
                    "service_process_exited",
                    format!("owned service exited: {status}"),
                );
                self.publish(app, &mut slot);
                drop(slot);
                drop(reaped);
                if service == RuntimeServiceKind::Voice {
                    let _ = self.retire_tunnel(app).await;
                }
                return;
            }
            Some(Ok(TreeStatus::Running)) => {}
            Some(Ok(TreeStatus::DescendantsOnly)) => {
                if !slot.recovery.descendant_check.is_some_and(|due| due > now) {
                    launcher_changed = true;
                    slot.recovery.descendant_check = Some(now + PROBE_INTERVAL);
                }
            }
            _ => {
                let changed = slot.recovery.probe_at.is_none();
                slot.recovery.probe_at.get_or_insert(now);
                if changed {
                    slot.fail(
                        RuntimeServicePhase::Blocked,
                        "process_status_unconfirmed",
                        "cannot confirm the owned service tree".into(),
                    );
                    self.publish(app, &mut slot);
                }
                return;
            }
        }
        let probe_due = slot.recovery.probe_at.is_some_and(|due| due <= now);
        if !force && !probe_due && !launcher_changed {
            return;
        }
        let generation = slot.snapshot.generation;
        let boot = slot.snapshot.boot_generation;
        let original = slot.snapshot.instance_id.clone();
        let token = slot.token.clone();
        drop(slot);
        let check = async {
            let context = self.discovery.verified().await?;
            let token = token.as_deref().ok_or("no lifecycle token")?;
            let ready = self
                .readiness(service, token, &context, boot, false)
                .await?
                .ok_or("not accepting")?;
            if original.as_ref() != Some(&ready.instance_id) {
                return Err("service identity changed".to_owned());
            }
            context.validate_activation()
        };
        let result = tokio::time::timeout(Duration::from_secs(2), check)
            .await
            .unwrap_or_else(|_| Err("readiness probe timed out".into()));
        let mut slot = slot_ref.lock().await;
        if slot.snapshot.generation != generation
            || slot.snapshot.instance_id != original
            || self.discovery.check_open().is_err()
            || crate::maintenance::check_open().is_err()
        {
            return;
        }
        match result {
            Ok(()) if slot.recovery.probe_at.is_some() => {
                slot.snapshot.phase = RuntimeServicePhase::Ready;
                slot.snapshot.error = None;
                self.publish(app, &mut slot);
            }
            Ok(()) => {}
            Err(message) => {
                let changed = slot.recovery.probe_at.is_none();
                slot.recovery.probe_at = Some(Instant::now() + PROBE_INTERVAL);
                if changed {
                    slot.fail(
                        RuntimeServicePhase::Blocked,
                        "service_control_unconfirmed",
                        message,
                    );
                    self.publish(app, &mut slot);
                }
            }
        }
    }

    pub(super) async fn ensure_locked(
        &self,
        app: Option<&AppHandle>,
        service: RuntimeServiceKind,
        reason: &str,
        explicit: bool,
    ) -> Result<RuntimeServiceSnapshot, String> {
        self.discovery.check_open()?;
        self.inspect_locked(app, service, explicit).await;
        let slot_ref = self.slot(service);
        let mut slot = slot_ref.lock().await;
        if service == RuntimeServiceKind::Voice
            && slot
                .snapshot
                .error
                .as_ref()
                .is_some_and(|error| error.code == "voice_tunnel_unconfirmed")
        {
            if !explicit {
                return Err(error_message(&slot.snapshot));
            }
            drop(slot);
            self.retire_tunnel(app).await?;
            slot = slot_ref.lock().await;
        }
        if explicit {
            slot.recovery.attempts = 0;
            slot.recovery.retry_at = None;
            slot.recovery.manual_stop = false;
        } else if slot.recovery.manual_stop {
            return Err("service_stopped: explicitly stopped".into());
        }
        if slot.snapshot.phase == RuntimeServicePhase::Ready {
            if explicit && !slot.snapshot.desired {
                slot.snapshot.desired = true;
                self.publish(app, &mut slot);
            }
            return Ok(slot.snapshot.clone());
        }
        // Read the on-disk journal only before an actual launch. The in-memory
        // maintenance gate protects reuse of a running, supervised generation.
        drop(slot);
        let settled = crate::data_migration::journal::require_settled(&self.migration_work_dir);
        let mut slot = slot_ref.lock().await;
        self.discovery.check_open()?;
        if let Err(error) = settled {
            if slot.snapshot.recovering {
                slot.fail(
                    RuntimeServicePhase::Blocked,
                    "migration_recovery_required",
                    error.clone(),
                );
                self.publish(app, &mut slot);
            }
            return Err(error);
        }
        if slot.child.is_some() {
            return Err(
                "service_process_still_owned: original service has not been released".into(),
            );
        }
        let mut start_reason = reason;
        if let Some(retry_at) = slot.recovery.retry_at {
            if Instant::now() < retry_at {
                return Err("service_recovery_wait: automatic recovery pending".into());
            }
            slot.recovery.attempts += 1;
            slot.recovery.retry_at = None;
            start_reason = "service_recovery";
        } else if !explicit
            && slot.snapshot.desired
            && matches!(
                slot.snapshot.phase,
                RuntimeServicePhase::Failed | RuntimeServicePhase::Unavailable
            )
        {
            return Err(error_message(&slot.snapshot));
        }
        slot.snapshot.desired = true;
        drop(slot);
        self.start_locked(app, service, start_reason, false).await
    }

    pub(in crate::runtime_services) async fn retry_start(
        &self,
        app: Option<&AppHandle>,
        service: RuntimeServiceKind,
        expected: ExpectedService,
    ) -> Result<RuntimeServiceSnapshot, String> {
        if *self.bootstrapping.borrow() {
            self.require_expected(service, &expected).await?;
            self.retry_failed_verification();
            self.await_bootstrap(service, Some(expected.revision))
                .await?;
            let current = self.snapshot(service).await;
            if current.phase == RuntimeServicePhase::Ready {
                return Ok(current);
            }
        }
        let _admission = self.migration.read().await;
        let operation = self.operation(service);
        let _operation = operation.lock().await;
        self.require_expected(service, &expected).await?;
        self.retry_failed_verification();
        crate::maintenance::check_open()?;
        self.ensure_locked(app, service, "service_recovery", true)
            .await
    }

    pub(in crate::runtime_services) async fn stop_checked(
        &self,
        app: Option<&AppHandle>,
        service: RuntimeServiceKind,
        expected: ExpectedService,
    ) -> Result<RuntimeServiceSnapshot, String> {
        let _admission = self.migration.read().await;
        crate::maintenance::check_open()?;
        let operation = self.operation(service);
        let _operation = operation.lock().await;
        self.require_expected(service, &expected).await?;
        self.slot(service).lock().await.withdraw();
        let result = self.stop_locked(app, service, StopPurpose::Stop).await?;
        if service == RuntimeServiceKind::Voice {
            self.retire_tunnel(app).await?;
        }
        Ok(result)
    }
}
