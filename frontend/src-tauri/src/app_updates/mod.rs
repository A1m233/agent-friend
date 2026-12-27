//! The desktop process owns the update lifecycle. A check can discover an
//! update but cannot itself authorize a restart.
mod download;
pub(crate) mod handoff;
mod install;
mod platform;
pub(crate) mod services;
mod state;
pub(crate) mod windows;

use crate::{
    install_contract::BuildIdentity,
    runtime_services::{
        RuntimeServiceKind as Kind, RuntimeServicePhase as Phase, RuntimeServiceSupervisor,
    },
    settings,
};
use state::{public_release, AppUpdateSnapshot, Record, State, Trigger, CHECK_INTERVAL};
use std::{
    path::PathBuf,
    sync::{Arc, Mutex, MutexGuard},
    time::{Duration, Instant},
};
use tauri::{AppHandle, Emitter, Manager};
use tokio::sync::{watch, Notify};

fn state_dir() -> PathBuf {
    crate::paths::app_update_state_dir()
}
fn cache_dir() -> PathBuf {
    state_dir().join("packages")
}

#[derive(Default)]
pub(crate) struct Updates {
    state: Mutex<State>,
    wake: Notify,
    checks: watch::Sender<u64>,
    preferences: tokio::sync::Mutex<()>,
}
impl Updates {
    fn lock(&self) -> MutexGuard<'_, State> {
        self.state.lock().unwrap_or_else(|err| err.into_inner())
    }
}
fn supervisor(app: &AppHandle) -> Arc<RuntimeServiceSupervisor> {
    app.state::<Arc<RuntimeServiceSupervisor>>().inner().clone()
}
fn snapshot(app: &AppHandle) -> AppUpdateSnapshot {
    app.state::<Updates>().lock().view.clone()
}
fn publish(app: &AppHandle) {
    let snapshot = app.state::<Updates>().lock().publish();
    let _ = app.emit("app-update://changed", &snapshot);
    services::changed(app);
}

#[tauri::command]
pub(crate) fn get_app_update_status(app: AppHandle) -> AppUpdateSnapshot {
    snapshot(&app)
}

#[tauri::command]
pub(crate) async fn app_update_action(
    window: tauri::WebviewWindow,
    action: String,
    enabled: Option<bool>,
    version: Option<String>,
) -> Result<AppUpdateSnapshot, String> {
    if window.label() != "chat" {
        return Err("not_supported".into());
    }
    self::action(window.app_handle().clone(), action, enabled, version, None).await
}

async fn action(
    app: AppHandle,
    action: String,
    enabled: Option<bool>,
    version: Option<String>,
    request_id: Option<String>,
) -> Result<AppUpdateSnapshot, String> {
    let updates = app.state::<Updates>();
    if !updates.lock().view.supported {
        return Err("not_supported".into());
    }
    match (action.as_str(), enabled, version) {
        ("check", None, None) => {
            check(&app).await?;
        }
        ("install", None, Some(version)) => {
            {
                let mut s = updates.lock();
                if s.stopped || s.preparing || s.checking || s.manual.is_some() {
                    return Err("update_busy".into());
                }
                if s.target.as_ref().map(|t| &t.version) != Some(&version) {
                    return Err("invalid_candidate".into());
                }
                s.manual = Some(Trigger::Manual(request_id));
                s.retry_at = None;
                s.view.reason = None;
            }
            publish(&app);
            updates.wake.notify_one();
        }
        (operation @ ("set_auto_update" | "set_notify"), Some(value), None) => {
            let _order = updates.preferences.lock().await;
            let automatic = operation == "set_auto_update";
            // Stop a pending automatic handoff before attempting the settings
            // write. A failed write must never be reported as successful.
            if automatic && !value {
                let mut s = updates.lock();
                if s.stopped {
                    return Err("update_busy".into());
                }
                s.disabling = true;
                s.session.epoch = s.session.epoch.wrapping_add(1);
            }
            let deadline = Instant::now() + Duration::from_secs(10);
            let persisted = loop {
                let result = settings::set_update_preference(&app, automatic, value);
                if !(automatic
                    && !value
                    && updates.lock().preparing
                    && result.as_ref().err().map(String::as_str)
                        == Some("data_maintenance_in_progress")
                    && Instant::now() < deadline)
                {
                    break result.and_then(|_| settings::update_preferences(&app));
                }
                // A cancelled automatic preparation releases maintenance as
                // it unwinds. Never bypass a migration's admission guard.
                tokio::time::sleep(Duration::from_millis(50)).await;
            };
            {
                let mut s = updates.lock();
                s.disabling = false;
                updates.wake.notify_one();
                (s.view.auto_update, s.view.notify) = persisted?;
                if automatic {
                    s.suppress_download = false;
                    s.retry_at = None;
                    if !value && s.ready && !s.preparing && s.manual.is_none() {
                        s.phase("ready", None);
                    }
                }
            }
            publish(&app);
            updates.wake.notify_one();
        }
        _ => return Err("invalid_update_request".into()),
    }
    Ok(snapshot(&app))
}

pub(crate) fn observe_session(app: &AppHandle, locked: Option<bool>) {
    if let Some(updates) = app.try_state::<Updates>() {
        let mut s = updates.lock();
        let prev = s.session.epoch;
        s.session.observe(locked, Instant::now());
        if s.session.epoch != prev {
            s.retry_at = None;
            updates.wake.notify_one();
        }
    }
}
pub(crate) fn user_activation(app: &AppHandle) {
    if let Some(updates) = app.try_state::<Updates>() {
        updates.lock().activated = true;
        windows::invalidate(app);
    }
}
pub(crate) fn stop(app: &AppHandle) {
    if let Some(updates) = app.try_state::<Updates>() {
        updates.lock().stopped = true;
        updates.wake.notify_one();
    }
}

pub(crate) async fn bootstrap(app: &AppHandle, recovered: bool) -> bool {
    if !cfg!(all(windows, target_arch = "x86_64")) {
        return false;
    }
    let Ok(Some((id, history))) = supervisor(app).verified_update_identity().await else {
        return false;
    };
    if !public_release(&id) {
        return false;
    }
    let updates = app.state::<Updates>();
    let Ok((auto, notify)) = settings::update_preferences(app) else {
        return false;
    };
    let record = Record::load(&state_dir());
    {
        let mut s = updates.lock();
        s.view.current_version = Some(id.product_version.clone());
        s.view.auto_update = auto;
        s.view.notify = notify;
        s.identity = Some(id.clone());
        if !download::configured() || record.is_err() {
            s.view.reason = Some(
                if record.is_err() {
                    "update_state_error"
                } else {
                    "update_not_configured"
                }
                .into(),
            );
            drop(s);
            publish(app);
            return false;
        }
        s.record = record.expect("validated update state");
        s.phase("idle", None);
    }

    let outcome = handoff::take_result();
    let previous = history
        .get("previous")
        .and_then(|p| serde_json::from_value::<BuildIdentity>(p.clone()).ok());
    let cached = download::cached(&cache_dir(), &id.product_version);
    let new_version = previous
        .as_ref()
        .filter(|p| public_release(p) && history["status"] == "known");
    let mut recovery_failed = false;
    let mut verify_result = false;
    let mut notes = String::new();
    {
        let mut s = updates.lock();
        if let Some(ref r) = outcome {
            if !r.installed || r.version != id.product_version || r.build_id != id.build_id {
                s.record
                    .fail(&id.product_version, &r.version, "installation_failed");
                recovery_failed = true;
            }
        }
        if let Some(attempt) = s.record.attempted.clone() {
            if attempt != id.product_version {
                s.record
                    .fail(&id.product_version, &attempt, "installation_failed");
                recovery_failed = true;
            }
        }
        if let Some(old) = new_version {
            if !recovery_failed && s.record.needs_confirmation(&id.product_version) {
                verify_result = true;
                if let Ok(Some(target)) = download::cached(&cache_dir(), &old.product_version) {
                    if target.build_id == id.build_id && target.version == id.product_version {
                        notes = target.notes;
                    }
                }
            }
        }
        if verify_result {
            // Preserve an incomplete startup across crashes. The identity
            // alone must never publish a successful installation.
            s.record.attempted = Some(id.product_version.clone());
        }
        if recovery_failed || verify_result {
            if s.record.save(&state_dir()).is_err() {
                s.phase("unsupported", Some("update_state_error"));
                drop(s);
                publish(app);
                return false;
            }
        }
        if outcome.is_some() {
            handoff::acknowledge_result();
        }
        match cached {
            Ok(candidate) => s.set_target(candidate, true),
            Err(ref e) => s.phase("failed", Some(e)),
        }
        if recovery_failed {
            s.phase("failed", Some("installation_failed"));
        }
    }

    if verify_result {
        let app = app.clone();
        let old = new_version.unwrap().clone();
        let id = id.clone();
        tauri::async_runtime::spawn(async move {
            confirm_installation(app, id, old, notes).await;
        });
    }
    // Never wait for a download on the boot path. Once normal input is
    // allowed the running-session rules apply for the rest of this instance.
    if auto
        && !recovered
        && !recovery_failed
        && !verify_result
        && !handoff::is_relaunch()
        && std::env::args_os().skip(1).all(|a| a == "--autostart")
        && install::try_startup(app).await
    {
        return true;
    }
    {
        let mut s = updates.lock();
        s.view.supported = true;
    }
    publish(app);
    false
}

async fn confirm_installation(
    app: AppHandle,
    id: BuildIdentity,
    previous: BuildIdentity,
    notes: String,
) {
    let supervisor = supervisor(&app);
    let mut bridge = supervisor.subscribe(Kind::Bridge);
    let mut voice = supervisor.subscribe(Kind::Voice);
    let voice_enabled = std::env::var("AGENT_FRIEND_DEV_VOICE_MODE").as_deref() != Ok("off");
    loop {
        if app.state::<Updates>().lock().stopped {
            return;
        }
        let chat = bridge.borrow_and_update().phase;
        let audio = voice.borrow_and_update().phase;
        if chat == Phase::Ready && (!voice_enabled || audio == Phase::Ready) {
            if supervisor
                .verified_update_identity()
                .await
                .is_ok_and(|current| current.is_some_and(|(actual, _)| actual == id))
            {
                {
                    let u = app.state::<Updates>();
                    let mut s = u.lock();
                    s.record.installed(&id, &previous, &notes);
                    if s.record.save(&state_dir()).is_err() {
                        s.phase("failed", Some("update_state_error"));
                    } else if s.view.phase == "idle"
                        || s.view.reason.as_deref() == Some("update_startup_incomplete")
                    {
                        s.phase("installed", None);
                    }
                }
                publish(&app);
            }
            return;
        }
        let failed = |p| matches!(p, Phase::Failed | Phase::Unavailable | Phase::Blocked);
        if failed(chat) || (voice_enabled && failed(audio)) {
            let u = app.state::<Updates>();
            let mut s = u.lock();
            if s.view.reason.as_deref() != Some("update_startup_incomplete") {
                s.phase("failed", Some("update_startup_incomplete"));
                drop(s);
                publish(&app);
            }
        }
        tokio::select! {
            r=bridge.changed()=>if r.is_err(){return;},
            r=voice.changed()=>if r.is_err(){return;},
        }
    }
}

pub(crate) fn start(app: &AppHandle) {
    let updates = app.state::<Updates>();
    services::start(app);
    if !updates.lock().view.supported {
        return;
    }
    let checker = app.clone();
    tauri::async_runtime::spawn(async move {
        loop {
            if checker.state::<Updates>().lock().stopped {
                return;
            }
            let _ = check(&checker).await;
            tokio::time::sleep(CHECK_INTERVAL).await;
        }
    });
    tauri::async_runtime::spawn(install::run(app.clone()));
}

async fn check(app: &AppHandle) -> Result<(), String> {
    let updates = app.state::<Updates>();
    let mut done = updates.checks.subscribe();
    let version = {
        let mut s = updates.lock();
        if s.stopped || s.preparing || s.downloading || s.manual.is_some() {
            return Err("update_busy".into());
        }
        if s.checking {
            None
        } else {
            s.checking = true;
            s.phase("checking", None);
            Some(s.current().to_owned())
        }
    };
    let Some(version) = version else {
        return done
            .changed()
            .await
            .map_err(|_| "update_unavailable".into());
    };
    publish(app);
    let result = tokio::time::timeout(Duration::from_secs(12), download::check(&version))
        .await
        .unwrap_or_else(|_| Err("update_timeout".into()));
    {
        let mut s = updates.lock();
        s.checking = false;
        match result {
            Ok(candidate) => {
                if s.ready && s.target != candidate {
                    if let Err(error) = download::forget_ready(&cache_dir()) {
                        log::warn!("could not retire cached update: {error}");
                    }
                }
                s.record.last_checked_at = Some(chrono::Utc::now().to_rfc3339());
                s.set_target(candidate, false);
                if s.record.save(&state_dir()).is_err() {
                    s.phase("failed", Some("update_state_error"));
                }
            }
            Err(error) => s.phase("failed", Some(&error)),
        }
    }
    publish(app);
    updates.checks.send_modify(|i| *i = i.wrapping_add(1));
    updates.wake.notify_one();
    Ok(())
}
