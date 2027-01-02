use super::pet_display_topology::DisplayTopologySnapshot;
use serde::{Deserialize, Serialize};
use serde_json::json;
use std::{fs, path::Path, time::Duration};
use tauri::{Emitter, Manager};

pub const RECOVERY_POLL_INTERVAL_MS: u64 = 250;
const DISPLAY_REFRESH_HIDDEN_MS: u64 = 250;
pub const RECOVERY_MIN_HIDDEN_MS: u64 = 6_500;
pub const RECOVERY_STABLE_MS: u64 = 1_500;
pub const RECOVERY_TIMEOUT_MS: u64 = 12_000;
pub const RECOVERY_PRESENTED_PROBE_MAX_ATTEMPTS: u32 = 3;
pub const RECOVERY_PRESENTED_PROBE_RETRY_DELAY_MS: u64 = 500;
pub const RECOVERY_SAFETY_GATE_ENV: &str = "AGENT_FRIEND_DISPLAY_RECOVERY_SAFETY_GATE";
pub const GPU_RECOVERY_MIN_HIDDEN_MS: u64 = 1_500;
pub const GPU_RECOVERY_STABLE_MS: u64 = 500;
pub const GPU_RECOVERY_TIMEOUT_MS: u64 = 7_000;
const GPU_RECOVERY_EVIDENCE_TIMEOUT_MS: u64 = 2_500;
pub const GPU_RECOVERY_RESTART_ENV: &str = "AGENT_FRIEND_WEBVIEW2_GPU_RESTART";
pub const GPU_RECOVERY_RESTART_COOLDOWN_MS: u64 = 5 * 60 * 1_000;
const GPU_RECOVERY_RESTART_GUARD_FILE: &str = "webview2-gpu-recovery-restart.json";
const GPU_RECOVERY_RESTART_GUARD_SCHEMA_VERSION: u32 = 1;

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
enum RecoveryCause {
    DisplayResume,
    WebView2GpuProcessExit,
}

impl RecoveryCause {
    fn label(self) -> &'static str {
        match self {
            Self::DisplayResume => "display-resume",
            Self::WebView2GpuProcessExit => "webview2-gpu-process-exit",
        }
    }

    fn render_trigger(self) -> crate::webview_diagnostics::RenderRecoveryTrigger {
        match self {
            Self::DisplayResume => crate::webview_diagnostics::RenderRecoveryTrigger::DisplayResume,
            Self::WebView2GpuProcessExit => {
                crate::webview_diagnostics::RenderRecoveryTrigger::WebView2GpuProcessExit
            }
        }
    }

    fn min_hidden_ms(self) -> u64 {
        match self {
            Self::DisplayResume => RECOVERY_MIN_HIDDEN_MS,
            Self::WebView2GpuProcessExit => GPU_RECOVERY_MIN_HIDDEN_MS,
        }
    }

    fn stable_ms(self) -> u64 {
        match self {
            Self::DisplayResume => RECOVERY_STABLE_MS,
            Self::WebView2GpuProcessExit => GPU_RECOVERY_STABLE_MS,
        }
    }

    fn timeout_ms(self) -> u64 {
        match self {
            Self::DisplayResume => RECOVERY_TIMEOUT_MS,
            Self::WebView2GpuProcessExit => GPU_RECOVERY_TIMEOUT_MS,
        }
    }

    fn probe_reason(self) -> &'static str {
        match self {
            Self::DisplayResume => "display-resume-probe",
            Self::WebView2GpuProcessExit => "webview2-gpu-recovery-probe",
        }
    }

    fn complete_reason(self) -> &'static str {
        match self {
            Self::DisplayResume => "display-resume-complete",
            Self::WebView2GpuProcessExit => "webview2-gpu-recovery-complete",
        }
    }
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
struct ActiveRecovery {
    generation: u64,
    cause: RecoveryCause,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum SessionDisplayState {
    Off,
    On,
    Dimmed,
    Unknown(u32),
}

impl SessionDisplayState {
    pub fn from_raw(raw: u32) -> Self {
        match raw {
            0 => Self::Off,
            1 => Self::On,
            2 => Self::Dimmed,
            value => Self::Unknown(value),
        }
    }

    pub fn label(self) -> &'static str {
        match self {
            Self::Off => "off",
            Self::On => "on",
            Self::Dimmed => "dimmed",
            Self::Unknown(_) => "unknown",
        }
    }

    fn is_not_rendering(self) -> bool {
        matches!(self, Self::Off | Self::Dimmed)
    }
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum DisplayObservation {
    None,
    WaitForUnlock,
    BeginRecovery { generation: u64 },
    BeginRefresh { generation: u64 },
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum VisibilityCommand {
    Show,
    Hide,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
enum PresentedProbeAction {
    Complete,
    Cancel,
    Retry,
    SuppressUnsafe,
    SuppressError,
    RestoreWithoutGate,
}

fn is_retryable_presented_probe_error(error: &str) -> bool {
    error.starts_with("presented desktop recovery probe timed out after ")
}

fn decide_presented_probe_action(
    result: &Result<bool, String>,
    current: bool,
    gate_enabled: bool,
    attempt: u32,
) -> PresentedProbeAction {
    if !current {
        return PresentedProbeAction::Cancel;
    }
    match result {
        Ok(true) => PresentedProbeAction::Complete,
        Ok(false) if gate_enabled => PresentedProbeAction::SuppressUnsafe,
        Ok(false) => PresentedProbeAction::RestoreWithoutGate,
        Err(error)
            if gate_enabled
                && is_retryable_presented_probe_error(error)
                && attempt < RECOVERY_PRESENTED_PROBE_MAX_ATTEMPTS =>
        {
            PresentedProbeAction::Retry
        }
        Err(_) if gate_enabled => PresentedProbeAction::SuppressError,
        Err(_) => PresentedProbeAction::RestoreWithoutGate,
    }
}

#[derive(Clone, Copy, Debug, Default, PartialEq, Eq, Serialize)]
pub(crate) struct PetRenderState {
    pub(crate) revision: u64,
    pub(crate) drawable: bool,
}

#[derive(Debug)]
pub struct PetDisplayRecoveryState {
    last_display_state: Option<SessionDisplayState>,
    session_locked: bool,
    // macOS lock hints only pause the NSPanel. They must not queue HWND
    // restoration (or consume a user show request while the screen sleeps).
    panel_paused: bool,
    pending_display_resume: bool,
    protection_enabled: bool,
    desired_visible: bool,
    next_generation: u64,
    active_recovery: Option<ActiveRecovery>,
    safety_suppressed: Option<RecoveryCause>,
    shown_generation: Option<u64>,
    render: PetRenderState,
    // Acknowledgement is observational. A page can never grant itself permission.
    render_ack: Option<(f64, u64)>,
}

impl Default for PetDisplayRecoveryState {
    fn default() -> Self {
        Self {
            last_display_state: None,
            session_locked: false,
            panel_paused: false,
            pending_display_resume: false,
            protection_enabled: true,
            desired_visible: true,
            next_generation: 0,
            active_recovery: None,
            safety_suppressed: None,
            shown_generation: None,
            render: PetRenderState::default(),
            render_ack: None,
        }
    }
}

impl PetDisplayRecoveryState {
    pub(crate) fn render_state(&self) -> PetRenderState {
        self.render
    }

    // Revision zero is private to setup. Even an initially hidden window gets
    // an explicit decision once the initial visibility and lock checks finish.
    fn published_render_state(&self) -> Option<PetRenderState> {
        (self.render.revision != 0).then_some(self.render)
    }

    fn acknowledge_render(&mut self, page: f64, applied: Option<u64>) -> bool {
        if !page.is_finite() || page <= 0.0 || self.render.revision == 0 {
            return false;
        }
        let (last_page, last_revision) = self.render_ack.unwrap_or_default();
        if page < last_page {
            return false;
        }
        if page > last_page {
            self.render_ack = Some((page, 0));
        }
        if applied != Some(self.render.revision)
            || (page == last_page && last_revision == self.render.revision)
        {
            return false;
        }
        self.render_ack = Some((page, self.render.revision));
        true
    }

    // A powered-off session may leave the HWND visible. Conversely, a user
    // can want a visible pet while recovery deliberately keeps it hidden.
    // Only an acknowledged show in this generation may drive the probe.
    fn refresh_render_state(&mut self, visible: Option<bool>) -> Option<PetRenderState> {
        if let Some(visible) = visible {
            self.shown_generation = visible.then_some(self.next_generation);
        }
        self.published_render_state()?;
        self.commit_render_state()
    }

    fn commit_render_state(&mut self) -> Option<PetRenderState> {
        let drawable = self.shown_generation == Some(self.next_generation)
            && self.desired_visible
            && !self.session_locked
            && !self.panel_paused
            && self.last_display_state != Some(SessionDisplayState::Off)
            && self.safety_suppressed.is_none()
            && !self
                .active_recovery
                .is_some_and(|active| active.cause == RecoveryCause::WebView2GpuProcessExit);
        if self.render.revision != 0 && self.render.drawable == drawable {
            return None;
        }
        self.render.drawable = drawable;
        self.render.revision = self.render.revision.saturating_add(1);
        Some(self.render)
    }

    pub fn observe_display_state(&mut self, state: SessionDisplayState) -> DisplayObservation {
        let previous = self.last_display_state.replace(state);

        if state.is_not_rendering() {
            if self
                .active_recovery
                .is_some_and(|active| active.cause == RecoveryCause::DisplayResume)
            {
                self.active_recovery = None;
            }
            return DisplayObservation::None;
        }

        if state == SessionDisplayState::On
            && previous.is_some_and(SessionDisplayState::is_not_rendering)
        {
            self.pending_display_resume = self.desired_visible;
        }
        self.begin_pending_display_resume()
    }

    pub fn observe_session_locked(&mut self, locked: bool) -> DisplayObservation {
        if self.session_locked == locked {
            return DisplayObservation::None;
        }
        self.session_locked = locked;
        if locked {
            // Locking also cancels a probe already in flight. No recovery clock
            // runs while locked; unlock starts a new generation and full delay.
            if self
                .active_recovery
                .is_some_and(|active| active.cause == RecoveryCause::DisplayResume)
            {
                self.active_recovery = None;
            }
            self.pending_display_resume = self.desired_visible;
            return if self.desired_visible {
                DisplayObservation::WaitForUnlock
            } else {
                DisplayObservation::None
            };
        }
        self.begin_pending_display_resume()
    }

    fn begin_pending_display_resume(&mut self) -> DisplayObservation {
        if !self.pending_display_resume
            || !self.desired_visible
            || self
                .active_recovery
                .is_some_and(|active| active.cause == RecoveryCause::WebView2GpuProcessExit)
            || self.safety_suppressed == Some(RecoveryCause::WebView2GpuProcessExit)
        {
            return DisplayObservation::None;
        }
        if self.session_locked {
            return DisplayObservation::WaitForUnlock;
        }
        if self
            .last_display_state
            .is_some_and(|state| state != SessionDisplayState::On)
        {
            return DisplayObservation::None;
        }

        self.pending_display_resume = false;
        self.next_generation = self.next_generation.saturating_add(1);
        self.active_recovery = Some(ActiveRecovery {
            generation: self.next_generation,
            cause: RecoveryCause::DisplayResume,
        });
        self.safety_suppressed = None;
        if self.protection_enabled {
            DisplayObservation::BeginRecovery {
                generation: self.next_generation,
            }
        } else {
            DisplayObservation::BeginRefresh {
                generation: self.next_generation,
            }
        }
    }

    pub fn set_desired_visible(&mut self, visible: bool) -> VisibilityCommand {
        self.desired_visible = visible;
        self.active_recovery = None;
        self.safety_suppressed = None;
        self.pending_display_resume = visible && self.session_locked;
        if visible && !self.session_locked {
            VisibilityCommand::Show
        } else {
            VisibilityCommand::Hide
        }
    }

    pub fn toggle_requested(&mut self, physically_visible: bool) -> VisibilityCommand {
        if !physically_visible
            && !self.session_locked
            && self.desired_visible
            && (self.active_recovery.is_some() || self.safety_suppressed.is_some())
        {
            self.active_recovery = None;
            self.safety_suppressed = None;
            return VisibilityCommand::Show;
        }
        self.set_desired_visible(!self.desired_visible)
    }

    pub fn is_current(&self, generation: u64) -> bool {
        self.active_recovery
            .is_some_and(|active| active.generation == generation)
    }

    fn should_present(&self, generation: u64) -> bool {
        self.is_current(generation) && self.desired_visible
    }

    pub fn complete(&mut self, generation: u64) -> Option<VisibilityCommand> {
        if !self.is_current(generation) {
            return None;
        }
        // A healthy CPU/GDI capture does not establish that the failed GPU's
        // host surface is safe to present. Only a fresh process may restore it.
        if self
            .active_recovery
            .is_some_and(|active| active.cause == RecoveryCause::WebView2GpuProcessExit)
        {
            return None;
        }
        self.active_recovery = None;
        Some(if self.desired_visible {
            VisibilityCommand::Show
        } else {
            VisibilityCommand::Hide
        })
    }

    pub fn timeout(&mut self, generation: u64) -> bool {
        if !self.is_current(generation) {
            return false;
        }
        let cause = self.active_recovery.take().map(|active| active.cause);
        self.safety_suppressed = cause.filter(|cause| {
            self.desired_visible || *cause == RecoveryCause::WebView2GpuProcessExit
        });
        true
    }

    fn begin_gpu_process_recovery(&mut self) -> Option<u64> {
        if self
            .active_recovery
            .is_some_and(|active| active.cause == RecoveryCause::WebView2GpuProcessExit)
            || self.safety_suppressed == Some(RecoveryCause::WebView2GpuProcessExit)
        {
            return None;
        }
        self.next_generation = self.next_generation.saturating_add(1);
        self.active_recovery = Some(ActiveRecovery {
            generation: self.next_generation,
            cause: RecoveryCause::WebView2GpuProcessExit,
        });
        self.safety_suppressed = None;
        Some(self.next_generation)
    }

    pub fn disable_protection(&mut self) -> Option<VisibilityCommand> {
        self.protection_enabled = false;
        let interrupted_active = self
            .active_recovery
            .is_some_and(|active| active.cause == RecoveryCause::DisplayResume);
        if interrupted_active {
            self.active_recovery = None;
        }
        let interrupted_suppressed = self.safety_suppressed == Some(RecoveryCause::DisplayResume);
        if interrupted_suppressed {
            self.safety_suppressed = None;
        }
        let interrupted = interrupted_active || interrupted_suppressed;
        interrupted.then_some(if self.desired_visible && !self.session_locked {
            VisibilityCommand::Show
        } else {
            VisibilityCommand::Hide
        })
    }
}

#[derive(Default)]
pub struct TopologyStabilityTracker {
    last_snapshot: Option<DisplayTopologySnapshot>,
    unchanged_since_ms: u64,
}

impl TopologyStabilityTracker {
    pub fn observe(
        &mut self,
        snapshot: DisplayTopologySnapshot,
        elapsed_ms: u64,
        min_hidden_ms: u64,
        stable_ms: u64,
    ) -> bool {
        if self.last_snapshot.as_ref() != Some(&snapshot) {
            self.last_snapshot = Some(snapshot);
            self.unchanged_since_ms = elapsed_ms;
        }
        elapsed_ms >= min_hidden_ms
            && elapsed_ms.saturating_sub(self.unchanged_since_ms) >= stable_ms
    }
}

fn is_current(app: &tauri::AppHandle, generation: u64) -> bool {
    app.try_state::<crate::PetOverlayState>()
        .and_then(|state| {
            state
                .inner
                .lock()
                .ok()
                .map(|guard| guard.display_recovery.is_current(generation))
        })
        .unwrap_or(false)
}

fn should_present(app: &tauri::AppHandle, generation: u64) -> bool {
    app.try_state::<crate::PetOverlayState>()
        .and_then(|state| {
            state
                .inner
                .lock()
                .ok()
                .map(|guard| guard.display_recovery.should_present(generation))
        })
        .unwrap_or(false)
}

#[tauri::command]
pub(crate) async fn get_pet_render_state(
    app: tauri::AppHandle,
) -> Result<Option<PetRenderState>, String> {
    // Queue behind setup and the WebView listener installation. Never wait on
    // the window thread itself, or hold the overlay lock across the dispatch.
    let handle = app.clone();
    let (sender, receiver) = tokio::sync::oneshot::channel();
    app.run_on_main_thread(move || {
        let state = handle
            .state::<crate::PetOverlayState>()
            .inner
            .lock()
            .map(|inner| inner.display_recovery.published_render_state())
            .map_err(|error| error.to_string());
        let _ = sender.send(state);
    })
    .map_err(|error| error.to_string())?;
    receiver.await.map_err(|error| error.to_string())?
}

pub(crate) fn sync_render_state(
    app: &tauri::AppHandle,
    page: f64,
    applied: Option<u64>,
) -> Option<PetRenderState> {
    let overlay = app.try_state::<crate::PetOverlayState>()?;
    let (snapshot, acknowledged) = {
        let mut inner = overlay.inner.lock().ok()?;
        let state = &mut inner.display_recovery;
        let snapshot = state.published_render_state()?;
        (snapshot, state.acknowledge_render(page, applied))
    };
    if acknowledged {
        log::info!(
            "pet render state acknowledged: revision={}",
            snapshot.revision
        );
    }
    Some(snapshot)
}

pub(crate) fn finish_render_startup(app: &tauri::AppHandle) {
    publish_render_change(app, PetDisplayRecoveryState::commit_render_state);
}

pub(crate) fn refresh_render_state(app: &tauri::AppHandle, visible: Option<bool>) {
    publish_render_change(app, |state| state.refresh_render_state(visible));
}

fn publish_render_change(
    app: &tauri::AppHandle,
    update: impl FnOnce(&mut PetDisplayRecoveryState) -> Option<PetRenderState>,
) {
    let Some(overlay) = app.try_state::<crate::PetOverlayState>() else {
        return;
    };
    let changed = overlay
        .inner
        .lock()
        .ok()
        .and_then(|mut inner| update(&mut inner.display_recovery));
    if let Some(snapshot) = changed {
        log::info!(
            "pet render state published: revision={} drawable={}",
            snapshot.revision,
            snapshot.drawable
        );
        if snapshot.drawable {
            overlay.cursor_wake.notify_one();
        }
        if let Err(error) = app.emit_to("pet", "pet://render-state", snapshot) {
            log::warn!("could not publish pet render state: {error}");
        }
    }
}

fn apply_visibility_command(
    app: &tauri::AppHandle,
    command: VisibilityCommand,
    reason: &'static str,
) -> Result<(), String> {
    let Some(pet) = app.get_webview_window("pet") else {
        return Ok(());
    };
    let before = crate::pet_render_evidence::window_state(&pet);
    let result = match command {
        VisibilityCommand::Show if crate::exit_windows::closing() => return Ok(()),
        VisibilityCommand::Show => {
            crate::reconcile_pet_overlay(app, reason, true);
            pet.show().map_err(|error| error.to_string())
        }
        VisibilityCommand::Hide => pet.hide().map_err(|error| error.to_string()),
    };
    let visible = if result.is_ok() {
        Some(command == VisibilityCommand::Show)
    } else {
        pet.is_visible().ok()
    };
    refresh_render_state(app, visible);
    crate::pet_render_evidence::operation(&pet, "visibility", reason, before, result.is_ok());
    result
}

fn suppress_recovery(
    app: &tauri::AppHandle,
    generation: u64,
    cause: RecoveryCause,
    stage: &'static str,
    detail: &str,
) -> bool {
    let suppressed = app
        .try_state::<crate::PetOverlayState>()
        .and_then(|state| {
            state
                .inner
                .lock()
                .ok()
                .map(|mut guard| guard.display_recovery.timeout(generation))
        })
        .unwrap_or(false);
    // Stale evidence/timeout callbacks must not hide a newer recovery or a
    // window explicitly restored by the user.
    if !suppressed {
        return false;
    }
    if app.get_webview_window("pet").is_some() {
        if let Err(error) =
            apply_visibility_command(app, VisibilityCommand::Hide, "recovery-suppressed")
        {
            log::error!(
                "pet display recovery: safety hide failed generation={} stage={} error={}",
                generation,
                stage,
                error
            );
        }
    }
    if suppressed {
        log::error!(
            "pet display recovery suppressed: generation={} stage={} detail={}; pet remains safely hidden",
            generation,
            stage,
            detail
        );
    }
    record_recovery_event(
        app,
        cause,
        "suppressed",
        generation,
        json!({"stage": stage, "detail": detail, "current": suppressed}),
    );
    suppressed
}

fn safety_gate_enabled_from_value(value: Option<&str>) -> bool {
    !value.is_some_and(|value| {
        matches!(
            value.trim().to_ascii_lowercase().as_str(),
            "0" | "false" | "off" | "disabled"
        )
    })
}

fn safety_gate_enabled() -> bool {
    safety_gate_enabled_from_value(std::env::var(RECOVERY_SAFETY_GATE_ENV).ok().as_deref())
}

fn gpu_restart_enabled_from_value(value: Option<&str>) -> bool {
    !value.is_some_and(|value| {
        matches!(
            value.trim().to_ascii_lowercase().as_str(),
            "0" | "false" | "off" | "disabled"
        )
    })
}

fn gpu_restart_enabled() -> bool {
    gpu_restart_enabled_from_value(std::env::var(GPU_RECOVERY_RESTART_ENV).ok().as_deref())
}

#[derive(Debug, Deserialize, Serialize)]
#[serde(rename_all = "camelCase")]
struct GpuRestartGuard {
    schema_version: u32,
    requested_at_unix_ms: u64,
    process_id: u32,
}

fn unix_time_ms() -> u64 {
    std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)
        .map(|duration| duration.as_millis().min(u128::from(u64::MAX)) as u64)
        .unwrap_or_default()
}

fn claim_gpu_restart_at(path: &Path, now_unix_ms: u64) -> Result<bool, String> {
    match fs::symlink_metadata(path) {
        Ok(metadata) => {
            if !metadata.file_type().is_file() || metadata.file_type().is_symlink() {
                return Err("GPU recovery restart guard is not a regular file".into());
            }
            if metadata.len() > 4 * 1024 {
                return Err("GPU recovery restart guard exceeds 4 KiB".into());
            }
            let bytes = fs::read(path)
                .map_err(|error| format!("read GPU recovery restart guard failed: {error}"))?;
            let guard: GpuRestartGuard = serde_json::from_slice(&bytes)
                .map_err(|error| format!("parse GPU recovery restart guard failed: {error}"))?;
            if guard.schema_version != GPU_RECOVERY_RESTART_GUARD_SCHEMA_VERSION {
                return Err(format!(
                    "unsupported GPU recovery restart guard schema version {}",
                    guard.schema_version
                ));
            }
            if now_unix_ms.saturating_sub(guard.requested_at_unix_ms)
                < GPU_RECOVERY_RESTART_COOLDOWN_MS
            {
                return Ok(false);
            }
        }
        Err(error) if error.kind() == std::io::ErrorKind::NotFound => {}
        Err(error) => {
            return Err(format!(
                "inspect GPU recovery restart guard failed: {error}"
            ))
        }
    }

    let parent = path
        .parent()
        .ok_or_else(|| "GPU recovery restart guard path has no parent".to_string())?;
    fs::create_dir_all(parent)
        .map_err(|error| format!("create GPU recovery restart guard directory failed: {error}"))?;
    let guard = GpuRestartGuard {
        schema_version: GPU_RECOVERY_RESTART_GUARD_SCHEMA_VERSION,
        requested_at_unix_ms: now_unix_ms,
        process_id: std::process::id(),
    };
    let bytes = serde_json::to_vec_pretty(&guard)
        .map_err(|error| format!("serialize GPU recovery restart guard failed: {error}"))?;
    fs::write(path, bytes)
        .map_err(|error| format!("write GPU recovery restart guard failed: {error}"))?;
    Ok(true)
}

fn record_recovery_event(
    app: &tauri::AppHandle,
    cause: RecoveryCause,
    event: &str,
    generation: u64,
    details: serde_json::Value,
) {
    if let Some(manager) =
        app.try_state::<std::sync::Arc<crate::webview_diagnostics::WebViewDiagnosticsManager>>()
    {
        manager.record_recovery_event(cause.render_trigger(), event, generation, details);
    }
}

fn request_guarded_gpu_restart(
    app: &tauri::AppHandle,
    generation: u64,
    stage: &'static str,
    detail: &str,
) {
    if !gpu_restart_enabled() {
        log::error!(
            "webview2 GPU recovery restart is disabled by {}; pet remains safely hidden",
            GPU_RECOVERY_RESTART_ENV
        );
        record_recovery_event(
            app,
            RecoveryCause::WebView2GpuProcessExit,
            "restart-disabled",
            generation,
            json!({"stage": stage, "detail": detail}),
        );
        return;
    }

    let guard_path = crate::paths::log_dir().join(GPU_RECOVERY_RESTART_GUARD_FILE);
    match claim_gpu_restart_at(&guard_path, unix_time_ms()) {
        Ok(true) => {
            log::error!(
                "webview2 GPU recovery remained unhealthy: generation={} stage={} detail={}; requesting one guarded application restart",
                generation,
                stage,
                detail
            );
            record_recovery_event(
                app,
                RecoveryCause::WebView2GpuProcessExit,
                "restart-requested",
                generation,
                json!({
                    "stage": stage,
                    "detail": detail,
                    "cooldownMs": GPU_RECOVERY_RESTART_COOLDOWN_MS,
                }),
            );
            app.restart();
        }
        Ok(false) => {
            log::error!(
                "webview2 GPU recovery restart blocked by cooldown: generation={} cooldown_ms={}; pet remains safely hidden",
                generation,
                GPU_RECOVERY_RESTART_COOLDOWN_MS
            );
            record_recovery_event(
                app,
                RecoveryCause::WebView2GpuProcessExit,
                "restart-blocked",
                generation,
                json!({"reason": "cooldown", "cooldownMs": GPU_RECOVERY_RESTART_COOLDOWN_MS}),
            );
        }
        Err(error) => {
            log::error!(
                "webview2 GPU recovery restart guard failed: generation={} error={}; pet remains safely hidden",
                generation,
                error
            );
            record_recovery_event(
                app,
                RecoveryCause::WebView2GpuProcessExit,
                "restart-blocked",
                generation,
                json!({"reason": "guard-error", "message": error}),
            );
        }
    }
}

fn fail_recovery(
    app: &tauri::AppHandle,
    generation: u64,
    cause: RecoveryCause,
    stage: &'static str,
    detail: &str,
) {
    if suppress_recovery(app, generation, cause, stage, detail)
        && cause == RecoveryCause::WebView2GpuProcessExit
    {
        request_guarded_gpu_restart(app, generation, stage, detail);
    }
}

fn complete_and_restore(
    app: &tauri::AppHandle,
    generation: u64,
    reason: &'static str,
) -> Result<bool, String> {
    let command = app.try_state::<crate::PetOverlayState>().and_then(|state| {
        state
            .inner
            .lock()
            .ok()
            .and_then(|mut guard| guard.display_recovery.complete(generation))
    });
    let Some(command) = command else {
        return Ok(false);
    };
    apply_visibility_command(app, command, reason)?;
    Ok(true)
}

#[derive(Clone, Copy)]
enum RecoveryVisibility {
    Probe(VisibilityCommand),
    Complete,
}

/// Check the generation and mutate HWND visibility in the same UI dispatch as
/// session notifications. A probe finishing after lock must not show stale UI.
async fn apply_current_recovery_visibility(
    app: &tauri::AppHandle,
    generation: u64,
    action: RecoveryVisibility,
    reason: &'static str,
) -> Result<bool, String> {
    let handle = app.clone();
    let (sender, receiver) = tokio::sync::oneshot::channel();
    app.run_on_main_thread(move || {
        let result = if !is_current(&handle, generation) {
            Ok(false)
        } else {
            match action {
                RecoveryVisibility::Complete => complete_and_restore(&handle, generation, reason),
                RecoveryVisibility::Probe(command) => {
                    apply_visibility_command(&handle, command, reason).map(|()| true)
                }
            }
        };
        let _ = sender.send(result);
    })
    .map_err(|error| error.to_string())?;
    receiver.await.map_err(|error| error.to_string())?
}

// The physical window is hidden during lock/display recovery even when the user
// wants the pet visible. Preserve the user's setting across an update restart.
#[cfg(windows)]
pub(crate) fn desired_visibility(app: &tauri::AppHandle) -> Option<bool> {
    app.try_state::<crate::PetOverlayState>().and_then(|state| {
        state
            .inner
            .lock()
            .ok()
            .map(|guard| guard.display_recovery.desired_visible)
    })
}

pub(crate) fn set_desired_visibility(
    app: &tauri::AppHandle,
    visible: bool,
    reason: &'static str,
) -> Result<(), String> {
    let command = app
        .try_state::<crate::PetOverlayState>()
        .and_then(|state| {
            state
                .inner
                .lock()
                .ok()
                .map(|mut guard| guard.display_recovery.set_desired_visible(visible))
        })
        .unwrap_or(if visible {
            VisibilityCommand::Show
        } else {
            VisibilityCommand::Hide
        });
    apply_visibility_command(app, command, reason)
}

pub(crate) fn toggle_visibility(app: &tauri::AppHandle) -> Result<(), String> {
    let physically_visible = app
        .get_webview_window("pet")
        .and_then(|window| window.is_visible().ok())
        .unwrap_or(false);
    let command = app
        .try_state::<crate::PetOverlayState>()
        .and_then(|state| {
            state
                .inner
                .lock()
                .ok()
                .map(|mut guard| guard.display_recovery.toggle_requested(physically_visible))
        })
        .unwrap_or(if physically_visible {
            VisibilityCommand::Hide
        } else {
            VisibilityCommand::Show
        });
    apply_visibility_command(app, command, "tray-toggle")
}

pub(crate) fn disable_protection(app: &tauri::AppHandle) -> Result<(), String> {
    let command = app.try_state::<crate::PetOverlayState>().and_then(|state| {
        state
            .inner
            .lock()
            .ok()
            .and_then(|mut guard| guard.display_recovery.disable_protection())
    });
    let Some(command) = command else {
        return Ok(());
    };
    apply_visibility_command(app, command, "display-recovery-protection-disabled")
}

/// Recreate a visibility transition without opting into render-safety probes.
/// A plain show on an already-visible HWND need not refresh its presentation.
/// Both operations are dispatched to the UI thread and recheck the generation,
/// so a user hide, another display-off, or GPU containment cancels stale work.
fn schedule_refresh(app: &tauri::AppHandle, generation: u64) {
    let handle = app.clone();
    if let Err(error) = app.run_on_main_thread(move || {
        if !is_current(&handle, generation) {
            return;
        }
        if let Err(error) =
            apply_visibility_command(&handle, VisibilityCommand::Hide, "display-resume")
        {
            log::warn!("pet display refresh hide failed: generation={generation} error={error}");
            // Still attempt to restore: the native call can have partially applied.
        }
        log::info!("pet display refresh started: generation={generation}");
        tauri::async_runtime::spawn(async move {
            tokio::time::sleep(Duration::from_millis(DISPLAY_REFRESH_HIDDEN_MS)).await;
            let restored = handle.clone();
            if let Err(error) = handle.run_on_main_thread(move || {
                match complete_and_restore(&restored, generation, "display-resume-complete") {
                    Ok(true) => log::info!("pet display refresh completed: generation={generation}"),
                    Ok(false) => log::info!("pet display refresh cancelled: generation={generation}"),
                    Err(error) => log::warn!(
                        "pet display refresh restore failed: generation={generation} error={error}"
                    ),
                }
            }) {
                log::warn!(
                    "pet display refresh restore dispatch failed: generation={generation} error={error}"
                );
            }
        });
    }) {
        log::warn!("pet display refresh dispatch failed: generation={generation} error={error}");
    }
}

fn schedule(app: &tauri::AppHandle, generation: u64, cause: RecoveryCause) {
    if app.get_webview_window("pet").is_none() {
        return;
    }
    if let Err(error) = apply_visibility_command(app, VisibilityCommand::Hide, cause.label()) {
        log::warn!(
            "pet render recovery: temporary hide failed cause={} generation={} error={}",
            cause.label(),
            generation,
            error
        );
        fail_recovery(app, generation, cause, "initial-hide", &error.to_string());
        return;
    }

    log::info!(
        "pet render recovery started: cause={} generation={} min_hidden_ms={} stable_ms={} timeout_ms={} safety_gate_enabled={}",
        cause.label(),
        generation,
        cause.min_hidden_ms(),
        cause.stable_ms(),
        cause.timeout_ms(),
        cause == RecoveryCause::WebView2GpuProcessExit || safety_gate_enabled()
    );
    record_recovery_event(
        app,
        cause,
        "started",
        generation,
        json!({
            "minHiddenMs": cause.min_hidden_ms(),
            "stableMs": cause.stable_ms(),
            "timeoutMs": cause.timeout_ms(),
        }),
    );
    let handle = app.clone();
    tauri::async_runtime::spawn(async move {
        let started = std::time::Instant::now();
        if cause == RecoveryCause::WebView2GpuProcessExit {
            // Keep the failed host hidden. Capture only bounded forensic
            // evidence; neither successful pixels nor capture failure can
            // release a surface whose actual presentation is unknown.
            tokio::time::sleep(Duration::from_millis(GPU_RECOVERY_MIN_HIDDEN_MS)).await;
            if !is_current(&handle, generation) {
                return;
            }
            if let Some(manager) = handle
                .try_state::<std::sync::Arc<crate::webview_diagnostics::WebViewDiagnosticsManager>>(
                )
                .map(|state| state.inner().clone())
            {
                let capture = tokio::time::timeout(
                    Duration::from_millis(GPU_RECOVERY_EVIDENCE_TIMEOUT_MS),
                    manager.capture_recovery_baseline(
                        &handle,
                        generation,
                        GPU_RECOVERY_MIN_HIDDEN_MS,
                        cause.render_trigger(),
                    ),
                )
                .await;
                if capture.is_err() {
                    manager.cancel_recovery_capture();
                    record_recovery_event(
                        &handle,
                        cause,
                        "evidence-timeout",
                        generation,
                        json!({"timeoutMs": GPU_RECOVERY_EVIDENCE_TIMEOUT_MS}),
                    );
                }
            }
            fail_recovery(
                &handle,
                generation,
                cause,
                "gpu-context-invalidated",
                "GPU process exited; screenshots cannot establish host presentation health",
            );
            return;
        }
        let mut stability = TopologyStabilityTracker::default();
        loop {
            tokio::time::sleep(Duration::from_millis(RECOVERY_POLL_INTERVAL_MS)).await;
            if !is_current(&handle, generation) {
                log::info!(
                    "pet render recovery cancelled: cause={} generation={}",
                    cause.label(),
                    generation
                );
                return;
            }

            let elapsed_ms = started.elapsed().as_millis().min(u128::from(u64::MAX)) as u64;
            let stable = handle
                .get_webview_window("pet")
                .and_then(|window| crate::read_pet_display_topology(&window))
                .is_some_and(|snapshot| {
                    stability.observe(
                        snapshot,
                        elapsed_ms,
                        cause.min_hidden_ms(),
                        cause.stable_ms(),
                    )
                });
            if stable {
                let gate_enabled =
                    cause == RecoveryCause::WebView2GpuProcessExit || safety_gate_enabled();
                let Some(manager) = handle
                    .try_state::<std::sync::Arc<crate::webview_diagnostics::WebViewDiagnosticsManager>>()
                    .map(|state| state.inner().clone())
                else {
                    if gate_enabled {
                        fail_recovery(
                            &handle,
                            generation,
                            cause,
                            "diagnostics-unavailable",
                            "WebView diagnostics manager is unavailable",
                        );
                    } else if let Err(error) = apply_current_recovery_visibility(
                        &handle,
                        generation,
                        RecoveryVisibility::Complete,
                        "display-resume-gate-disabled",
                    ).await {
                        log::warn!("pet display recovery legacy restore failed: {error}");
                    }
                    return;
                };
                let baseline = match manager
                    .capture_recovery_baseline(
                        &handle,
                        generation,
                        elapsed_ms,
                        cause.render_trigger(),
                    )
                    .await
                {
                    Ok(record) => record,
                    Err(error) => {
                        if gate_enabled {
                            fail_recovery(&handle, generation, cause, "baseline-capture", &error);
                        } else if let Err(restore_error) = apply_current_recovery_visibility(
                            &handle,
                            generation,
                            RecoveryVisibility::Complete,
                            "display-resume-gate-disabled",
                        )
                        .await
                        {
                            log::warn!(
                                "pet display recovery legacy restore failed after baseline error: {restore_error}"
                            );
                        }
                        return;
                    }
                };
                if !is_current(&handle, generation) {
                    log::info!(
                        "pet render recovery cancelled after baseline: cause={} generation={}",
                        cause.label(),
                        generation
                    );
                    return;
                }
                if let Err(reasons) = manager.validate_recovery_baseline(&baseline) {
                    if gate_enabled {
                        fail_recovery(
                            &handle,
                            generation,
                            cause,
                            "baseline-validation",
                            &reasons.join("; "),
                        );
                        return;
                    }
                    log::warn!(
                        "pet display recovery ignored unsafe baseline because safety gate is disabled: generation={} reasons={}",
                        generation,
                        reasons.join("; ")
                    );
                }
                if !should_present(&handle, generation) {
                    if apply_current_recovery_visibility(
                        &handle,
                        generation,
                        RecoveryVisibility::Complete,
                        cause.complete_reason(),
                    )
                    .await
                    .unwrap_or(false)
                    {
                        log::info!(
                            "pet render recovery completed from a healthy hidden baseline without presenting a user-hidden pet: cause={} generation={} elapsed_ms={}",
                            cause.label(),
                            generation,
                            elapsed_ms
                        );
                        record_recovery_event(
                            &handle,
                            cause,
                            "completed-hidden",
                            generation,
                            json!({"elapsedMs": elapsed_ms}),
                        );
                    }
                    return;
                }
                let mut attempt = 1;
                loop {
                    match apply_current_recovery_visibility(
                        &handle,
                        generation,
                        RecoveryVisibility::Probe(VisibilityCommand::Show),
                        cause.probe_reason(),
                    )
                    .await
                    {
                        Ok(true) => {}
                        Ok(false) => return,
                        Err(error) => {
                            fail_recovery(&handle, generation, cause, "probe-show", &error);
                            return;
                        }
                    }
                    let probe_elapsed_ms =
                        started.elapsed().as_millis().min(u128::from(u64::MAX)) as u64;
                    let presented_safe = manager
                        .capture_recovery_presented(
                            &handle,
                            &baseline,
                            generation,
                            probe_elapsed_ms,
                            cause.render_trigger(),
                        )
                        .await;
                    match decide_presented_probe_action(
                        &presented_safe,
                        is_current(&handle, generation),
                        gate_enabled,
                        attempt,
                    ) {
                        PresentedProbeAction::Complete => {
                            if apply_current_recovery_visibility(
                                &handle,
                                generation,
                                RecoveryVisibility::Complete,
                                cause.complete_reason(),
                            )
                            .await
                            .unwrap_or(false)
                            {
                                log::info!(
                                    "pet render recovery completed with render evidence: cause={} generation={} elapsed_ms={} attempts={}",
                                    cause.label(),
                                    generation,
                                    probe_elapsed_ms,
                                    attempt
                                );
                            }
                        }
                        PresentedProbeAction::Cancel => {
                            log::info!(
                                "pet render recovery cancelled after presented probe: cause={} generation={}",
                                cause.label(),
                                generation
                            );
                        }
                        PresentedProbeAction::Retry => {
                            let error = presented_safe
                                .as_ref()
                                .expect_err("retry is only selected for probe errors");
                            match apply_current_recovery_visibility(
                                &handle,
                                generation,
                                RecoveryVisibility::Probe(VisibilityCommand::Hide),
                                cause.probe_reason(),
                            )
                            .await
                            {
                                Ok(true) => {}
                                Ok(false) => return,
                                Err(hide_error) => {
                                    fail_recovery(
                                        &handle,
                                        generation,
                                        cause,
                                        "probe-retry-hide",
                                        &format!(
                                            "probe error: {error}; retry hide failed: {hide_error}"
                                        ),
                                    );
                                    return;
                                }
                            }
                            log::warn!(
                                "pet display recovery presented probe failed; retrying safely hidden: generation={} attempt={} max_attempts={} retry_delay_ms={} error={}",
                                generation,
                                attempt,
                                RECOVERY_PRESENTED_PROBE_MAX_ATTEMPTS,
                                RECOVERY_PRESENTED_PROBE_RETRY_DELAY_MS,
                                error
                            );
                            tokio::time::sleep(Duration::from_millis(
                                RECOVERY_PRESENTED_PROBE_RETRY_DELAY_MS,
                            ))
                            .await;
                            if !is_current(&handle, generation) {
                                log::info!(
                                    "pet render recovery cancelled during presented probe retry delay: cause={} generation={}",
                                    cause.label(),
                                    generation
                                );
                                return;
                            }
                            attempt += 1;
                            continue;
                        }
                        PresentedProbeAction::SuppressUnsafe => fail_recovery(
                            &handle,
                            generation,
                            cause,
                            "presented-validation",
                            "presented desktop gained a near-black or near-white full-screen layer",
                        ),
                        PresentedProbeAction::SuppressError => {
                            let error = presented_safe
                                .as_ref()
                                .expect_err("suppression is only selected for probe errors");
                            fail_recovery(&handle, generation, cause, "presented-capture", error);
                        }
                        PresentedProbeAction::RestoreWithoutGate => {
                            match &presented_safe {
                                Ok(false) => log::warn!(
                                    "pet display recovery ignored unsafe presented probe because safety gate is disabled: generation={}",
                                    generation
                                ),
                                Err(error) => log::warn!(
                                    "pet display recovery ignored presented probe error because safety gate is disabled: generation={} error={}",
                                    generation,
                                    error
                                ),
                                Ok(true) => {}
                            }
                            let _ = complete_and_restore(
                                &handle,
                                generation,
                                "display-resume-gate-disabled",
                            );
                        }
                    }
                    break;
                }
                return;
            }

            if elapsed_ms >= cause.timeout_ms() {
                fail_recovery(
                    &handle,
                    generation,
                    cause,
                    "timeout",
                    &format!("recovery timed out after {elapsed_ms} ms"),
                );
                return;
            }
        }
    });
}

pub(crate) fn handle_gpu_process_failure(
    app: &tauri::AppHandle,
    reason: Option<&str>,
    exit_code: Option<i32>,
) {
    let generation = app
        .try_state::<crate::PetOverlayState>()
        .and_then(|overlay_state| {
            overlay_state
                .inner
                .lock()
                .ok()
                .map(|mut guard| guard.display_recovery.begin_gpu_process_recovery())
        });
    let Some(generation) = generation else {
        if app.get_webview_window("pet").is_some() {
            if let Err(error) = apply_visibility_command(
                app,
                VisibilityCommand::Hide,
                "gpu-recovery-state-unavailable",
            ) {
                log::error!(
                    "webview2 GPU process failure fallback hide failed before recovery state was available: {error}"
                );
            }
        }
        log::error!(
            "webview2 GPU process failure could not initialize recovery state; pet was hidden fail-closed"
        );
        return;
    };
    let Some(generation) = generation else {
        return; // Already containing this GPU failure, including delayed fan-out.
    };
    record_recovery_event(
        app,
        RecoveryCause::WebView2GpuProcessExit,
        "triggered",
        generation,
        json!({"reason": reason, "exitCode": exit_code}),
    );
    schedule(app, generation, RecoveryCause::WebView2GpuProcessExit);
}

fn display_protection_enabled(app: &tauri::AppHandle) -> bool {
    app.try_state::<std::sync::Arc<std::sync::Mutex<crate::settings::Settings>>>()
        .and_then(|settings| {
            settings
                .lock()
                .ok()
                .map(|settings| settings.display_recovery_protection_enabled)
        })
        .unwrap_or(false)
}

pub(crate) fn handle_session_locked(app: &tauri::AppHandle, locked: bool, source: &str) {
    let protection_enabled = display_protection_enabled(app);
    log::info!(
        "session lock state observed: locked={} source={} protection_enabled={}",
        locked,
        source,
        protection_enabled
    );
    let observation = app
        .try_state::<crate::PetOverlayState>()
        .and_then(|state| {
            state.inner.lock().ok().map(|mut guard| {
                if cfg!(target_os = "macos") {
                    guard.display_recovery.panel_paused = locked;
                    return DisplayObservation::None;
                }
                guard.display_recovery.protection_enabled = protection_enabled;
                guard.display_recovery.observe_session_locked(locked)
            })
        })
        .unwrap_or(DisplayObservation::None);
    apply_display_observation(app, observation);
}

pub(crate) fn handle_session_display_state(app: &tauri::AppHandle, raw_state: u32) {
    let state = SessionDisplayState::from_raw(raw_state);
    crate::pet_render_evidence::record(app, json!({"kind":"display-state","state":state.label()}));
    let protection_enabled = display_protection_enabled(app);
    log::info!(
        "session display state observed: state={} raw={} protection_enabled={}",
        state.label(),
        raw_state,
        protection_enabled
    );
    let observation = app
        .try_state::<crate::PetOverlayState>()
        .and_then(|overlay_state| {
            overlay_state.inner.lock().ok().map(|mut guard| {
                if cfg!(target_os = "macos") {
                    guard.display_recovery.last_display_state = Some(state);
                    return DisplayObservation::None;
                }
                guard.display_recovery.protection_enabled = protection_enabled;
                guard.display_recovery.observe_display_state(state)
            })
        })
        .unwrap_or(DisplayObservation::None);
    apply_display_observation(app, observation);
}

fn apply_display_observation(app: &tauri::AppHandle, observation: DisplayObservation) {
    refresh_render_state(app, None);
    match observation {
        DisplayObservation::WaitForUnlock => {
            if let Err(error) =
                apply_visibility_command(app, VisibilityCommand::Hide, "session-locked")
            {
                log::warn!("pet display recovery waiting for unlock: hide failed: {error}");
            }
        }
        DisplayObservation::BeginRecovery { generation } => {
            schedule(app, generation, RecoveryCause::DisplayResume);
        }
        DisplayObservation::BeginRefresh { generation } => schedule_refresh(app, generation),
        DisplayObservation::None => {}
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::pet_display_topology::{DisplayTopologySnapshot, MonitorSnapshot, OverlayBounds};

    fn topology(scale_milli: i32) -> DisplayTopologySnapshot {
        DisplayTopologySnapshot {
            monitors: vec![MonitorSnapshot {
                x: 0,
                y: 0,
                width: 1920,
                height: 1080,
                scale_milli,
                work_area: OverlayBounds {
                    x: 0,
                    y: 0,
                    width: 1920,
                    height: 1080,
                },
            }],
            bounds: OverlayBounds {
                x: 0,
                y: 0,
                width: 1920,
                height: 1080,
            },
        }
    }

    #[test]
    fn render_state_starts_hidden_and_only_publishes_transitions() {
        let mut state = PetDisplayRecoveryState::default();
        assert_eq!(state.refresh_render_state(None), None);
        assert_eq!(state.refresh_render_state(Some(false)), None);
        assert_eq!(state.refresh_render_state(Some(true)), None);
        assert_eq!(state.published_render_state(), None);
        let visible = state.commit_render_state().unwrap();
        assert_eq!(state.published_render_state(), Some(visible));
        assert_eq!(
            serde_json::to_value(visible).unwrap(),
            json!({"revision":1, "drawable":true})
        );
        assert_eq!(state.refresh_render_state(Some(true)), None);
        state.observe_display_state(SessionDisplayState::Dimmed);
        assert_eq!(state.refresh_render_state(None), None);
        state.observe_display_state(SessionDisplayState::Off);
        let paused = state.refresh_render_state(None).unwrap();
        assert!(!paused.drawable);
        assert_eq!(paused.revision, visible.revision + 1);
        assert_eq!(state.refresh_render_state(Some(true)), None);
        state.observe_display_state(SessionDisplayState::Unknown(123));
        assert!(state.refresh_render_state(None).unwrap().drawable);
    }

    #[test]
    fn setup_waits_for_lock_display_and_update_intent_even_after_window_show() {
        for paused_by in ["lock", "display", "hidden", "show-failed", "macos", "gpu"] {
            let mut state = PetDisplayRecoveryState::default();
            state.refresh_render_state(Some(paused_by != "show-failed"));
            match paused_by {
                "lock" => {
                    state.observe_session_locked(true);
                }
                "display" => {
                    state.observe_display_state(SessionDisplayState::Off);
                }
                "hidden" => {
                    state.set_desired_visible(false);
                }
                "macos" => state.panel_paused = true,
                "gpu" => {
                    state.begin_gpu_process_recovery();
                }
                _ => {}
            }
            assert_eq!(state.refresh_render_state(None), None);
            assert_eq!(state.published_render_state(), None);
            assert!(!state.render_state().drawable);
            let first = state.commit_render_state().unwrap();
            assert_eq!(first.revision, 1);
            assert!(!first.drawable, "{paused_by}");
            assert_eq!(state.commit_render_state(), None);
            assert_eq!(state.published_render_state(), Some(first));
        }
    }

    #[test]
    fn only_current_page_can_confirm_current_revision_without_changing_permission() {
        let mut state = PetDisplayRecoveryState::default();
        assert!(!state.acknowledge_render(1.0, Some(0)));
        state.refresh_render_state(Some(true));
        let first = state.commit_render_state().unwrap();
        assert!(!state.acknowledge_render(1.0, None));
        assert!(!state.acknowledge_render(f64::NAN, Some(first.revision)));
        assert!(state.acknowledge_render(1.0, Some(first.revision)));
        for _ in 0..10_000 {
            assert!(!state.acknowledge_render(1.0, Some(first.revision)));
            assert_eq!(state.published_render_state(), Some(first));
        }
        state.set_desired_visible(false);
        let hidden = state.refresh_render_state(Some(false)).unwrap();
        assert!(!state.acknowledge_render(1.0, Some(first.revision)));
        assert!(!state.acknowledge_render(2.0, None));
        assert!(!state.acknowledge_render(1.0, Some(hidden.revision)));
        assert!(!state.acknowledge_render(2.0, Some(hidden.revision + 1)));
        assert!(state.acknowledge_render(2.0, Some(hidden.revision)));
        assert_eq!(state.published_render_state(), Some(hidden));
        assert!(!state.render_state().drawable);
    }

    #[test]
    fn repeated_lock_power_sequences_require_fresh_show_and_preserve_hidden_intent() {
        for protection in [true, false] {
            let mut state = PetDisplayRecoveryState::default();
            if !protection {
                state.disable_protection();
            }
            state.refresh_render_state(Some(true));
            state.commit_render_state();
            for i in 0..100 {
                state.observe_session_locked(true);
                let paused = state.refresh_render_state(Some(false)).unwrap();
                assert!(!paused.drawable);
                state.observe_display_state(SessionDisplayState::Off);
                let resume = if i % 2 == 0 {
                    state.observe_session_locked(false);
                    state.observe_display_state(SessionDisplayState::On)
                } else {
                    state.observe_display_state(SessionDisplayState::On);
                    state.observe_session_locked(false)
                };
                let generation = match resume {
                    DisplayObservation::BeginRecovery { generation } if protection => generation,
                    DisplayObservation::BeginRefresh { generation } if !protection => generation,
                    _ => panic!("unexpected recovery {resume:?}"),
                };
                assert_eq!(state.refresh_render_state(None), None);
                if i % 3 == 0 {
                    state.set_desired_visible(false);
                    assert_eq!(state.complete(generation), None);
                    assert_eq!(state.refresh_render_state(Some(true)), None);
                    state.set_desired_visible(true);
                } else {
                    assert_eq!(state.complete(generation), Some(VisibilityCommand::Show));
                }
                let visible = state.refresh_render_state(Some(true)).unwrap();
                assert_eq!(visible.revision, paused.revision + 1);
                assert!(visible.drawable);
            }
        }
    }

    #[test]
    fn panel_lock_hint_only_pauses_drawing_and_respects_hidden_intent() {
        let mut state = PetDisplayRecoveryState::default();
        state.panel_paused = true;
        assert_eq!(state.set_desired_visible(true), VisibilityCommand::Show);
        assert_eq!(state.refresh_render_state(Some(true)), None);
        assert!(!state.commit_render_state().unwrap().drawable);
        assert!(!state.pending_display_resume);
        state.last_display_state = Some(SessionDisplayState::Off);
        state.panel_paused = false;
        assert_eq!(state.refresh_render_state(None), None);
        state.last_display_state = Some(SessionDisplayState::On);
        assert!(state.refresh_render_state(None).unwrap().drawable);
        state.panel_paused = true;
        assert!(!state.refresh_render_state(None).unwrap().drawable);
        state.set_desired_visible(false);
        state.panel_paused = false;
        assert_eq!(state.refresh_render_state(None), None);
        assert!(!state.render_state().drawable);
    }

    #[test]
    fn resume_waits_for_probe_show_and_does_not_wake_after_user_hide() {
        let mut state = PetDisplayRecoveryState::default();
        state.refresh_render_state(Some(true));
        state.commit_render_state();
        state.observe_display_state(SessionDisplayState::Off);
        assert!(!state.refresh_render_state(None).unwrap().drawable);
        let DisplayObservation::BeginRecovery { generation } =
            state.observe_display_state(SessionDisplayState::On)
        else {
            panic!("expected protected recovery");
        };
        // A still-visible HWND from the previous session cannot count as a probe.
        assert_eq!(state.refresh_render_state(None), None);
        assert_eq!(state.refresh_render_state(Some(false)), None);
        assert!(state.refresh_render_state(Some(true)).unwrap().drawable);
        assert!(!state.refresh_render_state(Some(false)).unwrap().drawable);
        assert!(state.refresh_render_state(Some(true)).unwrap().drawable);
        state.set_desired_visible(false);
        assert!(!state.refresh_render_state(Some(false)).unwrap().drawable);
        assert_eq!(state.complete(generation), None);
        state.observe_session_locked(true);
        state.observe_session_locked(false);
        assert_eq!(state.refresh_render_state(Some(true)), None);
        assert!(!state.render_state().drawable);
    }

    #[test]
    fn lock_pause_and_failed_probe_cannot_be_overridden_by_a_late_show() {
        let mut state = PetDisplayRecoveryState::default();
        state.refresh_render_state(Some(true));
        state.commit_render_state();
        state.observe_session_locked(true);
        assert!(!state.refresh_render_state(Some(true)).unwrap().drawable);
        state.observe_display_state(SessionDisplayState::Off);
        state.observe_session_locked(false);
        assert_eq!(state.refresh_render_state(None), None);
        state.observe_display_state(SessionDisplayState::On);
        assert!(state.refresh_render_state(Some(true)).unwrap().drawable);
        assert!(state.timeout(1));
        assert!(!state.refresh_render_state(Some(true)).unwrap().drawable);
        assert_eq!(state.toggle_requested(false), VisibilityCommand::Show);
        assert!(state.refresh_render_state(Some(true)).unwrap().drawable);
        let gpu = state.begin_gpu_process_recovery().unwrap();
        assert!(!state.refresh_render_state(Some(true)).unwrap().drawable);
        assert!(state.timeout(gpu));
        state.disable_protection();
        assert_eq!(state.refresh_render_state(Some(true)), None);
        assert!(!state.render_state().drawable);
    }

    #[test]
    fn cursor_uses_current_render_revision_and_can_stop_while_hidden() {
        let overlay = crate::PetOverlayState::default();
        overlay
            .inner
            .lock()
            .unwrap()
            .display_recovery
            .commit_render_state();
        let set_visible = |visible| {
            let mut state = overlay.inner.lock().unwrap();
            state.display_recovery.refresh_render_state(Some(visible));
            overlay.cursor_wake.notify_one();
        };
        assert!(!overlay.cursor_current(0));
        set_visible(true);
        let sampled = overlay.wait_for_cursor().unwrap();
        assert!(overlay.cursor_current(sampled));
        set_visible(false);
        assert!(!overlay.cursor_current(sampled));
        set_visible(true);
        assert!(!overlay.cursor_current(sampled));
        assert!(overlay.cursor_current(overlay.wait_for_cursor().unwrap()));
        set_visible(false);
        std::thread::scope(|threads| {
            let worker = threads.spawn(|| overlay.wait_for_cursor());
            overlay.stop_cursor();
            assert_eq!(worker.join().unwrap(), None);
        });
    }

    #[test]
    fn initial_and_duplicate_on_notifications_do_not_start_recovery() {
        let mut state = PetDisplayRecoveryState::default();
        assert_eq!(
            state.observe_display_state(SessionDisplayState::On),
            DisplayObservation::None
        );
        assert_eq!(
            state.observe_display_state(SessionDisplayState::On),
            DisplayObservation::None
        );
    }

    #[test]
    fn locked_wake_starts_no_recovery_clock_until_unlock() {
        let mut state = PetDisplayRecoveryState::default();
        state.observe_display_state(SessionDisplayState::On);
        assert_eq!(
            state.observe_session_locked(true),
            DisplayObservation::WaitForUnlock
        );
        state.observe_display_state(SessionDisplayState::Off);
        assert_eq!(
            state.observe_display_state(SessionDisplayState::On),
            DisplayObservation::WaitForUnlock
        );
        assert!(state.active_recovery.is_none());
        assert!(!state.timeout(1));
        assert_eq!(state.complete(1), None);
        assert_eq!(
            state.observe_session_locked(false),
            DisplayObservation::BeginRecovery { generation: 1 }
        );
        assert_eq!(
            state.observe_session_locked(false),
            DisplayObservation::None
        );
        assert_eq!(
            state.observe_display_state(SessionDisplayState::On),
            DisplayObservation::None
        );
        assert_eq!(state.complete(1), Some(VisibilityCommand::Show));
    }

    #[test]
    fn unlock_before_display_on_waits_for_both_conditions() {
        let mut state = PetDisplayRecoveryState::default();
        state.observe_session_locked(true);
        state.observe_display_state(SessionDisplayState::Off);
        assert_eq!(
            state.observe_session_locked(false),
            DisplayObservation::None
        );
        assert!(state.active_recovery.is_none());
        assert_eq!(
            state.observe_display_state(SessionDisplayState::On),
            DisplayObservation::BeginRecovery { generation: 1 }
        );
    }

    #[test]
    fn lock_without_sleep_also_recovers_after_unlock() {
        let mut state = PetDisplayRecoveryState::default();
        state.observe_display_state(SessionDisplayState::On);
        state.observe_session_locked(true);
        assert_eq!(
            state.observe_session_locked(false),
            DisplayObservation::BeginRecovery { generation: 1 }
        );
    }

    #[test]
    fn relocking_invalidates_old_probes_and_unlock_starts_a_fresh_generation() {
        let mut state = PetDisplayRecoveryState::default();
        state.observe_display_state(SessionDisplayState::Off);
        state.observe_display_state(SessionDisplayState::On);
        assert!(state.should_present(1));
        assert_eq!(
            state.observe_session_locked(true),
            DisplayObservation::WaitForUnlock
        );
        assert!(!state.should_present(1));
        assert_eq!(state.complete(1), None);
        assert!(!state.timeout(1));
        assert_eq!(
            state.observe_session_locked(false),
            DisplayObservation::BeginRecovery { generation: 2 }
        );
        assert_eq!(state.complete(1), None);
        assert!(state.should_present(2));
    }

    #[test]
    fn user_hide_while_locked_cancels_the_pending_restore() {
        let mut state = PetDisplayRecoveryState::default();
        state.observe_session_locked(true);
        state.observe_display_state(SessionDisplayState::Off);
        state.observe_display_state(SessionDisplayState::On);
        assert_eq!(state.set_desired_visible(false), VisibilityCommand::Hide);
        assert_eq!(
            state.observe_session_locked(false),
            DisplayObservation::None
        );
        assert!(state.active_recovery.is_none());
    }

    #[test]
    fn explicit_show_and_disabling_protection_do_not_bypass_lock() {
        let mut state = PetDisplayRecoveryState::default();
        state.observe_session_locked(true);
        assert_eq!(state.set_desired_visible(true), VisibilityCommand::Hide);
        assert_eq!(state.disable_protection(), None);
        assert_eq!(
            state.observe_session_locked(false),
            DisplayObservation::BeginRefresh { generation: 1 }
        );
        assert_eq!(state.complete(1), Some(VisibilityCommand::Show));
    }

    #[test]
    fn tray_toggle_while_waiting_for_unlock_can_hide_the_pet() {
        let mut state = PetDisplayRecoveryState::default();
        state.observe_session_locked(true);
        assert_eq!(state.toggle_requested(false), VisibilityCommand::Hide);
        assert_eq!(
            state.observe_session_locked(false),
            DisplayObservation::None
        );
        assert!(!state.desired_visible);
    }

    #[test]
    fn unlock_cannot_override_gpu_containment() {
        let mut state = PetDisplayRecoveryState::default();
        let generation = state.begin_gpu_process_recovery().unwrap();
        state.observe_session_locked(true);
        assert!(state.is_current(generation));
        assert_eq!(
            state.observe_session_locked(false),
            DisplayObservation::None
        );
        assert!(state.timeout(generation));
        state.observe_session_locked(true);
        assert_eq!(
            state.observe_session_locked(false),
            DisplayObservation::None
        );
        assert_eq!(state.complete(generation), None);
    }

    #[test]
    fn real_off_to_on_transition_starts_one_recovery() {
        let mut state = PetDisplayRecoveryState::default();
        assert_eq!(
            state.observe_display_state(SessionDisplayState::Off),
            DisplayObservation::None
        );
        assert_eq!(
            state.observe_display_state(SessionDisplayState::On),
            DisplayObservation::BeginRecovery { generation: 1 }
        );
        assert_eq!(
            state.observe_display_state(SessionDisplayState::On),
            DisplayObservation::None
        );
        assert_eq!(state.complete(1), Some(VisibilityCommand::Show));
    }

    #[test]
    fn user_hidden_pet_is_not_reshown_after_resume() {
        let mut state = PetDisplayRecoveryState::default();
        assert_eq!(state.set_desired_visible(false), VisibilityCommand::Hide);
        state.observe_display_state(SessionDisplayState::Off);
        assert_eq!(
            state.observe_display_state(SessionDisplayState::On),
            DisplayObservation::None
        );
    }

    #[test]
    fn later_off_transition_cancels_stale_recovery() {
        let mut state = PetDisplayRecoveryState::default();
        state.observe_display_state(SessionDisplayState::Off);
        assert_eq!(
            state.observe_display_state(SessionDisplayState::On),
            DisplayObservation::BeginRecovery { generation: 1 }
        );
        state.observe_display_state(SessionDisplayState::Dimmed);
        assert_eq!(state.complete(1), None);
    }

    #[test]
    fn user_hide_during_recovery_cancels_the_pending_restore() {
        let mut state = PetDisplayRecoveryState::default();
        state.observe_display_state(SessionDisplayState::Off);
        state.observe_display_state(SessionDisplayState::On);

        assert_eq!(state.set_desired_visible(false), VisibilityCommand::Hide);
        assert_eq!(state.complete(1), None);
    }

    #[test]
    fn explicit_tray_toggle_can_reveal_a_safety_hidden_pet() {
        let mut state = PetDisplayRecoveryState::default();
        state.observe_display_state(SessionDisplayState::Off);
        state.observe_display_state(SessionDisplayState::On);
        assert!(state.timeout(1));
        assert_eq!(state.toggle_requested(false), VisibilityCommand::Show);
    }

    #[test]
    fn disabled_protection_refreshes_once_without_starting_protected_recovery() {
        let mut state = PetDisplayRecoveryState::default();
        state.disable_protection();

        assert_eq!(
            state.observe_display_state(SessionDisplayState::On),
            DisplayObservation::None
        );
        assert_eq!(
            state.observe_display_state(SessionDisplayState::Off),
            DisplayObservation::None
        );
        assert_eq!(
            state.observe_display_state(SessionDisplayState::On),
            DisplayObservation::BeginRefresh { generation: 1 }
        );
        assert_eq!(
            state.observe_display_state(SessionDisplayState::On),
            DisplayObservation::None
        );
        assert_eq!(state.complete(1), Some(VisibilityCommand::Show));
        assert!(state.active_recovery.is_none());
    }

    #[test]
    fn refresh_respects_user_hidden_state_and_user_hide_while_pending() {
        let mut state = PetDisplayRecoveryState::default();
        state.disable_protection();
        state.set_desired_visible(false);
        state.observe_display_state(SessionDisplayState::Off);
        assert_eq!(
            state.observe_display_state(SessionDisplayState::On),
            DisplayObservation::None
        );

        state.set_desired_visible(true);
        state.observe_display_state(SessionDisplayState::Off);
        assert_eq!(
            state.observe_display_state(SessionDisplayState::On),
            DisplayObservation::BeginRefresh { generation: 1 }
        );
        state.set_desired_visible(false);
        assert_eq!(state.complete(1), None);
    }

    #[test]
    fn a_second_display_cycle_cancels_the_old_refresh() {
        let mut state = PetDisplayRecoveryState::default();
        state.disable_protection();
        state.observe_display_state(SessionDisplayState::Off);
        state.observe_display_state(SessionDisplayState::On);
        state.observe_display_state(SessionDisplayState::Off);
        assert_eq!(state.complete(1), None);
        assert_eq!(
            state.observe_display_state(SessionDisplayState::On),
            DisplayObservation::BeginRefresh { generation: 2 }
        );
        assert_eq!(state.complete(1), None);
        assert_eq!(state.complete(2), Some(VisibilityCommand::Show));
    }

    #[test]
    fn refresh_cannot_override_active_or_suppressed_gpu_recovery() {
        let mut state = PetDisplayRecoveryState::default();
        state.disable_protection();
        state.observe_display_state(SessionDisplayState::Off);
        state.observe_display_state(SessionDisplayState::On);
        let gpu_generation = state.begin_gpu_process_recovery().unwrap();
        assert_eq!(state.complete(1), None);
        state.observe_display_state(SessionDisplayState::Off);
        assert_eq!(
            state.observe_display_state(SessionDisplayState::On),
            DisplayObservation::None
        );
        assert!(state.is_current(gpu_generation));
        assert!(state.timeout(gpu_generation));
        state.observe_display_state(SessionDisplayState::Off);
        assert_eq!(
            state.observe_display_state(SessionDisplayState::On),
            DisplayObservation::None
        );
        assert_eq!(state.complete(gpu_generation), None);
    }

    #[test]
    fn disabling_protection_restores_an_interrupted_visible_pet() {
        let mut state = PetDisplayRecoveryState::default();
        state.observe_display_state(SessionDisplayState::Off);
        state.observe_display_state(SessionDisplayState::On);

        assert_eq!(state.disable_protection(), Some(VisibilityCommand::Show));
        assert!(state.active_recovery.is_none());
        assert!(state.safety_suppressed.is_none());
    }

    #[test]
    fn gpu_recovery_is_not_cancelled_by_the_display_protection_setting() {
        let mut state = PetDisplayRecoveryState::default();
        let generation = state.begin_gpu_process_recovery().unwrap();

        assert_eq!(state.disable_protection(), None);
        assert!(state.is_current(generation));
        assert_eq!(state.complete(generation), None);
        assert!(state.is_current(generation));
    }

    #[test]
    fn gpu_recovery_does_not_present_a_user_hidden_pet() {
        let mut state = PetDisplayRecoveryState::default();
        state.set_desired_visible(false);
        let generation = state.begin_gpu_process_recovery().unwrap();

        assert!(!state.should_present(generation));
        assert_eq!(state.complete(generation), None);
        assert!(state.timeout(generation));
        assert!(!state.desired_visible);
    }

    #[test]
    fn gpu_recovery_supersedes_an_active_display_resume_recovery() {
        let mut state = PetDisplayRecoveryState::default();
        state.observe_display_state(SessionDisplayState::Off);
        assert_eq!(
            state.observe_display_state(SessionDisplayState::On),
            DisplayObservation::BeginRecovery { generation: 1 }
        );

        let gpu_generation = state.begin_gpu_process_recovery().unwrap();

        assert_eq!(gpu_generation, 2);
        assert!(!state.is_current(1));
        assert!(state.is_current(2));
    }

    #[test]
    fn delayed_gpu_fanout_cannot_replace_the_inflight_recovery() {
        let mut state = PetDisplayRecoveryState::default();
        let first = state.begin_gpu_process_recovery().unwrap();
        // Independent of the diagnostics manager's one-second debounce window.
        assert_eq!(state.begin_gpu_process_recovery(), None);
        assert!(state.is_current(first));
        assert!(state.timeout(first));
        assert_eq!(state.begin_gpu_process_recovery(), None);
    }

    #[test]
    fn stale_failure_cannot_suppress_the_new_gpu_generation() {
        let mut state = PetDisplayRecoveryState::default();
        state.observe_display_state(SessionDisplayState::Off);
        state.observe_display_state(SessionDisplayState::On);
        let current = state.begin_gpu_process_recovery().unwrap();
        assert!(!state.timeout(1));
        assert!(state.is_current(current));
        assert!(state.safety_suppressed.is_none());
    }

    #[test]
    fn user_hide_cancels_gpu_restart_and_stale_completion() {
        let mut state = PetDisplayRecoveryState::default();
        let generation = state.begin_gpu_process_recovery().unwrap();
        assert_eq!(state.set_desired_visible(false), VisibilityCommand::Hide);
        assert!(!state.timeout(generation));
        assert_eq!(state.complete(generation), None);
    }

    #[test]
    fn display_resume_cannot_release_a_gpu_surface_when_restart_is_blocked() {
        let mut state = PetDisplayRecoveryState::default();
        let generation = state.begin_gpu_process_recovery().unwrap();
        assert!(state.timeout(generation));
        state.observe_display_state(SessionDisplayState::Off);
        assert_eq!(
            state.observe_display_state(SessionDisplayState::On),
            DisplayObservation::None
        );
        assert_eq!(state.disable_protection(), None);
        assert_eq!(state.begin_gpu_process_recovery(), None);
        assert_eq!(state.toggle_requested(false), VisibilityCommand::Show);
    }

    #[test]
    fn unchanged_topology_is_ready_at_the_minimum_hidden_interval() {
        let mut tracker = TopologyStabilityTracker::default();
        assert!(!tracker.observe(
            topology(1000),
            0,
            RECOVERY_MIN_HIDDEN_MS,
            RECOVERY_STABLE_MS
        ));
        assert!(tracker.observe(
            topology(1000),
            RECOVERY_MIN_HIDDEN_MS,
            RECOVERY_MIN_HIDDEN_MS,
            RECOVERY_STABLE_MS
        ));
    }

    #[test]
    fn late_dpi_change_restarts_the_stability_window() {
        let mut tracker = TopologyStabilityTracker::default();
        assert!(!tracker.observe(
            topology(1000),
            0,
            RECOVERY_MIN_HIDDEN_MS,
            RECOVERY_STABLE_MS
        ));
        assert!(!tracker.observe(
            topology(1250),
            RECOVERY_MIN_HIDDEN_MS,
            RECOVERY_MIN_HIDDEN_MS,
            RECOVERY_STABLE_MS
        ));
        assert!(!tracker.observe(
            topology(1250),
            RECOVERY_MIN_HIDDEN_MS + RECOVERY_STABLE_MS - 1,
            RECOVERY_MIN_HIDDEN_MS,
            RECOVERY_STABLE_MS
        ));
        assert!(tracker.observe(
            topology(1250),
            RECOVERY_MIN_HIDDEN_MS + RECOVERY_STABLE_MS,
            RECOVERY_MIN_HIDDEN_MS,
            RECOVERY_STABLE_MS
        ));
    }

    #[test]
    fn safety_gate_defaults_on_and_has_an_explicit_emergency_rollback_value() {
        assert!(safety_gate_enabled_from_value(None));
        assert!(safety_gate_enabled_from_value(Some("true")));
        assert!(!safety_gate_enabled_from_value(Some("0")));
        assert!(!safety_gate_enabled_from_value(Some("off")));
    }

    #[test]
    fn gpu_restart_defaults_on_and_has_an_independent_emergency_rollback_value() {
        assert!(gpu_restart_enabled_from_value(None));
        assert!(gpu_restart_enabled_from_value(Some("true")));
        assert!(!gpu_restart_enabled_from_value(Some("0")));
        assert!(!gpu_restart_enabled_from_value(Some("disabled")));
    }

    #[test]
    fn gpu_restart_guard_allows_one_restart_per_cooldown() {
        let root = std::env::temp_dir().join(format!(
            "agent-friend-gpu-restart-guard-{}-{}",
            std::process::id(),
            unix_time_ms()
        ));
        let path = root.join(GPU_RECOVERY_RESTART_GUARD_FILE);

        assert!(claim_gpu_restart_at(&path, 10_000).unwrap());
        assert!(!claim_gpu_restart_at(&path, 10_001).unwrap());
        assert!(claim_gpu_restart_at(&path, 10_000 + GPU_RECOVERY_RESTART_COOLDOWN_MS).unwrap());

        fs::remove_dir_all(root).unwrap();
    }

    #[test]
    fn malformed_gpu_restart_guard_fails_closed() {
        let root = std::env::temp_dir().join(format!(
            "agent-friend-gpu-restart-guard-malformed-{}-{}",
            std::process::id(),
            unix_time_ms()
        ));
        fs::create_dir_all(&root).unwrap();
        let path = root.join(GPU_RECOVERY_RESTART_GUARD_FILE);
        fs::write(&path, b"not-json").unwrap();

        assert!(claim_gpu_restart_at(&path, 10_000).is_err());

        fs::remove_dir_all(root).unwrap();
    }

    #[test]
    fn transient_presented_probe_errors_retry_before_suppression() {
        let error = Err("presented desktop recovery probe timed out after 750 ms".to_owned());
        assert_eq!(
            decide_presented_probe_action(&error, true, true, 1),
            PresentedProbeAction::Retry
        );
        assert_eq!(
            decide_presented_probe_action(
                &error,
                true,
                true,
                RECOVERY_PRESENTED_PROBE_MAX_ATTEMPTS - 1,
            ),
            PresentedProbeAction::Retry
        );
        assert_eq!(
            decide_presented_probe_action(
                &error,
                true,
                true,
                RECOVERY_PRESENTED_PROBE_MAX_ATTEMPTS,
            ),
            PresentedProbeAction::SuppressError
        );
        assert_eq!(
            decide_presented_probe_action(
                &Err("hidden WebView2 baseline changed before presented capture".to_owned()),
                true,
                true,
                1,
            ),
            PresentedProbeAction::SuppressError
        );
    }

    #[test]
    fn unsafe_or_cancelled_presented_probe_is_never_retried() {
        assert_eq!(
            decide_presented_probe_action(&Ok(false), true, true, 1),
            PresentedProbeAction::SuppressUnsafe
        );
        assert_eq!(
            decide_presented_probe_action(
                &Err("presented desktop recovery probe timed out after 750 ms".to_owned()),
                false,
                true,
                1,
            ),
            PresentedProbeAction::Cancel
        );
    }
}
