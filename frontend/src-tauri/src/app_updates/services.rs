//! The native host owns update state. A push is only a wakeup to claim work
//! from the currently supervised Bridge, never an instruction to execute.
use super::{
    state::{InstalledNotes, MANUAL_LIMIT},
    supervisor, Updates,
};
use crate::runtime_services::{
    RuntimeServiceKind as Kind, RuntimeServicePhase as Phase, RuntimeServiceSnapshot as Owner,
    RuntimeServiceSupervisor as Supervisor,
};
use serde::Deserialize;
use serde_json::{json, Value};
use std::{
    sync::Arc,
    time::{Duration, Instant},
};
use tauri::{AppHandle, Manager};
use tokio::sync::Notify;

mod guard;
#[cfg(test)]
pub(crate) use guard::prepare_services;
pub(super) use guard::{prepare, probe};

#[derive(Default)]
struct Relay {
    snapshot: Notify,
    installed_notes: Notify,
    claim: Notify,
    source_changed: Notify,
    // A download can complete while its source round is being checked.
    // Serialize individual status reads, never the entire wait or a download.
    install_status: tokio::sync::Mutex<()>,
}

pub(super) fn start(app: &AppHandle) {
    let relay = Arc::new(Relay::default());
    if app.manage(relay.clone()) {
        tauri::async_runtime::spawn(refresh_installed_notes(app.clone(), relay.clone()));
        tauri::async_runtime::spawn(run(app.clone(), supervisor(app), relay));
    }
}

pub(super) fn changed(app: &AppHandle) {
    if let Some(relay) = app.try_state::<Arc<Relay>>() {
        relay.snapshot.notify_one();
        relay.source_changed.notify_waiters();
    }
}

pub(crate) fn requested(app: &AppHandle) {
    if let Some(relay) = app.try_state::<Arc<Relay>>() {
        relay.claim.notify_one();
    }
}

async fn run(app: AppHandle, services: Arc<Supervisor>, relay: Arc<Relay>) {
    let mut updates = services.subscribe(Kind::Bridge);
    let mut claim = true;
    let mut retry = Duration::ZERO;
    let mut synced_boot = None;
    loop {
        let owner = updates.borrow_and_update().clone();
        claim |= synced_boot != Some(owner.boot_generation);
        if owner.phase != Phase::Ready {
            synced_boot = None;
            retry = Duration::ZERO;
        } else if synchronize(&app, &services, &owner, claim).await.is_err() {
            // Only failed synchronization needs a timer. A transient failure
            // can otherwise strand a healthy SSE connection with no snapshot.
            retry = (retry * 2).clamp(Duration::from_millis(400), Duration::from_secs(30));
        } else {
            synced_boot = Some(owner.boot_generation);
            retry = Duration::ZERO;
            relay.installed_notes.notify_one();
        }
        claim = tokio::select! {
            _ = relay.claim.notified() => true,
            _ = relay.snapshot.notified(), if retry.is_zero() => false,
            _ = tokio::time::sleep(retry), if !retry.is_zero() => true,
            result = updates.changed() => {
                if result.is_err() { return; }
                true
            }
        };
    }
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct NotesReply {
    result: Option<InstalledNotes>,
}

// A catalog read can take longer than a control request. Keep it out of the
// startup, command and snapshot paths, even when the release service is down.
async fn refresh_installed_notes(app: AppHandle, relay: Arc<Relay>) {
    let services = supervisor(&app);
    let updates = app.state::<Updates>();
    let mut checks = updates.checks.subscribe();
    let mut last_attempt = None;
    loop {
        tokio::select! {
            _ = relay.installed_notes.notified() => {}
            result = checks.changed() => if result.is_err() { return; },
        }
        if !updates.lock().needs_installed_notes() {
            continue;
        }
        let owner = services.snapshot(Kind::Bridge).await;
        // Retry missing or incomplete notes on a new check or Bridge boot,
        // never once per progress update or in response to our own publish.
        let attempt = (owner.boot_generation, *checks.borrow_and_update());
        if owner.phase != Phase::Ready || last_attempt == Some(attempt) {
            continue;
        }
        last_attempt = Some(attempt);
        let response = services
            .update_post_with_timeout::<NotesReply>(
                &owner,
                "/internal/app-updates/installed-notes",
                json!({"instanceId": owner.instance_id}),
                Duration::from_secs(12),
            )
            .await;
        let Ok(NotesReply {
            result: Some(notes),
        }) = response
        else {
            continue;
        };
        let saved = updates
            .lock()
            .apply_installed_notes(notes, &super::state_dir());
        match saved {
            Ok(true) => super::publish(&app),
            Ok(false) => {}
            Err(_) => log::warn!("could not save installed update notes"),
        }
    }
}

#[derive(Deserialize)]
struct Ack {
    ok: bool,
}

async fn acknowledge(
    services: &Supervisor,
    owner: &Owner,
    path: &'static str,
    payload: Value,
) -> Result<(), String> {
    let ack: Ack = services.update_post(owner, path, payload).await?;
    if ack.ok {
        Ok(())
    } else {
        Err("bridge_unavailable".into())
    }
}

#[derive(Deserialize)]
struct Claim {
    request: Option<Command>,
}

#[derive(Deserialize)]
#[serde(rename_all = "camelCase", deny_unknown_fields)]
struct Command {
    id: String,
    action: String,
    enabled: Option<bool>,
    target_version: Option<String>,
}

fn valid_id(id: &str) -> bool {
    id.len() == 32
        && id
            .bytes()
            .all(|c| c.is_ascii_digit() || (b'a'..=b'f').contains(&c))
}

impl Command {
    fn valid(&self) -> bool {
        valid_id(&self.id)
            && match (
                self.action.as_str(),
                self.enabled,
                self.target_version.as_deref(),
            ) {
                ("status" | "check", None, None) => true,
                ("set_auto_update" | "set_notify", Some(_), None) => true,
                ("install", None, Some(target)) => {
                    crate::install_contract::version_history::stable_version(target).is_some()
                }
                _ => false,
            }
    }
}

// Keep the original instance and its boot generation bound to the install
// through download and final admission. The handle is never sent to the model.
fn install_handle(owner: &Owner, id: &str) -> String {
    format!(
        "{}:{}:{}",
        owner.boot_generation,
        owner.instance_id.as_deref().unwrap_or(""),
        id
    )
}

async fn synchronize(
    app: &AppHandle,
    services: &Supervisor,
    owner: &Owner,
    drain: bool,
) -> Result<(), String> {
    let snapshot = json!({"instanceId": owner.instance_id, "snapshot": super::snapshot(app)});
    acknowledge(services, owner, "/internal/app-updates/snapshot", snapshot).await?;
    if !drain {
        return Ok(());
    }
    loop {
        let claim: Claim = services
            .update_post(
                owner,
                "/internal/app-updates/claim",
                json!({"instanceId": owner.instance_id}),
            )
            .await?;
        let Some(command) = claim.request else {
            return Ok(());
        };
        let install = (command.action == "install").then(|| install_handle(owner, &command.id));
        let result = if !command.valid() {
            Err("invalid_update_request".to_string())
        } else if command.action == "status" {
            Ok(super::snapshot(app))
        } else {
            super::action(
                app.clone(),
                command.action,
                command.enabled,
                command.target_version,
                install.clone(),
            )
            .await
        };
        let (snapshot, error) = match result {
            Ok(snapshot) => (snapshot, None),
            Err(error) => (super::snapshot(app), Some(public_reason(&error))),
        };
        let receipt = json!({
            "instanceId": owner.instance_id,
            "id": command.id,
            "snapshot": snapshot,
            "error": error,
        });
        const COMPLETE: &str = "/internal/app-updates/complete";
        // A lost receipt can be replayed. The action cannot.
        if acknowledge(services, owner, COMPLETE, receipt.clone())
            .await
            .is_err()
        {
            if let Err(e) = acknowledge(services, owner, COMPLETE, receipt).await {
                if let Some(handle) = install.as_deref() {
                    expire_source(app, handle);
                }
                return Err(e);
            }
        }
        if let Some(handle) = install.filter(|_| error.is_none()) {
            // Observe completion of the requesting turn within its short
            // deadline, even if downloading the package takes much longer.
            // This read cannot trigger installation or bypass the final check.
            if !app.state::<super::Updates>().lock().ready {
                let app = app.clone();
                tauri::async_runtime::spawn(watch_source(app, handle));
            }
        }
    }
}

fn public_reason(error: &str) -> String {
    let code = error.split(':').next().unwrap_or_default();
    if !code.is_empty()
        && code.len() <= 64
        && code.bytes().all(|c| c.is_ascii_lowercase() || c == b'_')
    {
        code.to_owned()
    } else {
        "service_unavailable".into()
    }
}

#[derive(Deserialize)]
#[serde(rename_all = "camelCase", deny_unknown_fields)]
struct InstallStatus {
    status: String,
    remaining_ms: Option<u64>,
}

impl InstallStatus {
    fn deadline(self, sent: Instant, now: Instant) -> Result<Option<Instant>, String> {
        // A duration avoids trusting a wall clock or sharing monotonic epochs.
        // Charge the full round trip against it, never add it to the window.
        match (self.status.as_str(), self.remaining_ms) {
            ("waiting", None) => Ok(None),
            ("ready", Some(ms)) if Duration::from_millis(ms) <= MANUAL_LIMIT => {
                let end = sent + Duration::from_millis(ms);
                if now >= end {
                    return Err("install_cancelled".into());
                }
                Ok(Some(end))
            }
            _ => Err("install_cancelled".into()),
        }
    }
}

async fn install_ready(app: &AppHandle, handle: &str) -> Result<Option<Instant>, String> {
    let relay = app.state::<Arc<Relay>>();
    let _read = relay.install_status.lock().await;
    let deadline = source_ready(&supervisor(app), handle).await?;
    if let Some(end) = deadline {
        let updates = app.state::<super::Updates>();
        if !updates.lock().confirm_source(handle, end) {
            return Err("install_cancelled".into());
        }
        updates.wake.notify_one();
    }
    Ok(deadline)
}

fn request_id<'a>(owner: &Owner, handle: &'a str) -> Option<&'a str> {
    let id = handle.rsplit(':').next().unwrap_or_default();
    (owner.phase == Phase::Ready && valid_id(id) && handle == install_handle(owner, id))
        .then_some(id)
}

pub(crate) async fn source_ready(
    services: &Supervisor,
    handle: &str,
) -> Result<Option<Instant>, String> {
    let owner = services.snapshot(Kind::Bridge).await;
    let id = request_id(&owner, handle).ok_or("install_cancelled")?;
    let sent = Instant::now();
    let response: InstallStatus = services
        .update_post(
            &owner,
            "/internal/app-updates/install-status",
            json!({"instanceId": owner.instance_id, "id": id}),
        )
        .await?;
    response.deadline(sent, Instant::now())
}

fn downloading_for(app: &AppHandle, handle: &str) -> bool {
    let updates = app.state::<super::Updates>();
    let state = updates.lock();
    !state.stopped && !state.ready && state.source_matches(handle)
}

fn expire_source(app: &AppHandle, handle: &str) {
    let updates = app.state::<super::Updates>();
    if updates.lock().expire_source(handle) {
        super::publish(app);
        updates.wake.notify_one();
    }
}

async fn watch_source(app: AppHandle, handle: String) {
    // The worker takes over as soon as the package is ready. While offline or
    // resuming, do not poll the Bridge throughout the 30-minute window.
    if let Ok(end) = wait_for_source(&app, &handle, true).await {
        let relay = app.state::<Arc<Relay>>();
        let mut bridge = supervisor(&app).subscribe(Kind::Bridge);
        loop {
            let changed = relay.source_changed.notified();
            if !downloading_for(&app, &handle) {
                return;
            }
            if request_id(&bridge.borrow_and_update(), &handle).is_none() || Instant::now() >= end {
                break;
            }
            tokio::select! {
                _ = changed => {}
                result = bridge.changed() => if result.is_err() { break; },
                _ = tokio::time::sleep_until(end.into()) => break,
            }
        }
    }
    if downloading_for(&app, &handle) {
        expire_source(&app, &handle);
    }
}

async fn wait_for_source(
    app: &AppHandle,
    handle: &str,
    downloading: bool,
) -> Result<Instant, String> {
    let deadline = Instant::now() + Duration::from_secs(60);
    loop {
        if downloading && !downloading_for(app, handle) {
            return Err("install_cancelled".into());
        }
        if let Some(end) = install_ready(app, handle).await? {
            return Ok(end);
        }
        if Instant::now() >= deadline {
            return Err("install_cancelled".into());
        }
        tokio::time::sleep(Duration::from_millis(350)).await;
    }
}

pub(super) async fn wait_install(app: &AppHandle, handle: &str) -> Result<(), String> {
    wait_for_source(app, handle, false).await.map(|_| ())
}

pub(super) async fn recheck_install(app: &AppHandle, handle: &str) -> Result<(), String> {
    if install_ready(app, handle).await?.is_some() {
        Ok(())
    } else {
        Err("install_cancelled".into())
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn commands_are_narrow_and_install_requires_a_specific_target() {
        let mut command = json!({"id":"0123456789abcdef0123456789abcdef","action":"install"});
        let valid = |value: &Value| {
            serde_json::from_value::<Command>(value.clone()).is_ok_and(|command| command.valid())
        };
        assert!(!valid(&command));
        command["targetVersion"] = json!("0.4.8");
        assert!(valid(&command));
        command["url"] = json!("file:///untrusted");
        assert!(!valid(&command));
        command.as_object_mut().unwrap().remove("url");
        command["action"] = json!("set_notify");
        assert!(!valid(&command));
        command.as_object_mut().unwrap().remove("targetVersion");
        assert!(!valid(&command));
        command["enabled"] = json!(false);
        assert!(valid(&command));
        command["id"] = json!("invalid");
        assert!(!valid(&command));
    }

    #[test]
    fn install_authority_is_bound_to_the_original_bridge_boot() {
        let mut owner = Owner::stopped(Kind::Bridge);
        owner.instance_id = Some("first".into());
        owner.boot_generation = 1;
        let handle = install_handle(&owner, "request");
        owner.boot_generation += 1;
        assert_ne!(handle, install_handle(&owner, "request"));
        owner.boot_generation -= 1;
        owner.instance_id = Some("second".into());
        assert_ne!(handle, install_handle(&owner, "request"));
        assert_eq!(
            public_reason("upload_pending: C:\\secret"),
            "upload_pending"
        );
        assert_eq!(public_reason("unexpected file"), "service_unavailable");
    }

    #[test]
    fn confirmation_budget_includes_the_status_round_trip() {
        let sent = Instant::now();
        let read = |value: Value, elapsed| {
            serde_json::from_value::<InstallStatus>(value)
                .unwrap()
                .deadline(sent, sent + Duration::from_millis(elapsed))
        };
        let ready = json!({"status":"ready","remainingMs":500});
        assert_eq!(
            read(ready.clone(), 400),
            Ok(Some(sent + Duration::from_millis(500)))
        );
        assert!(read(ready, 500).is_err());
        assert_eq!(read(json!({"status":"waiting"}), 0), Ok(None));
        for invalid in [
            json!({"status":"waiting","remainingMs":500}),
            json!({"status":"cancelled"}),
            json!({"status":"ready"}),
            json!({"status":"ready","remainingMs":0}),
            json!({"status":"ready","remainingMs":1_800_001}),
        ] {
            assert!(read(invalid, 0).is_err());
        }
    }
}
