mod discovery;
pub(crate) mod endpoints;
mod model;
mod output_log;
mod process;
mod source;
mod supervisor;

pub use model::{ExpectedService, RuntimeServiceKind, RuntimeServicePhase, RuntimeServiceSnapshot};
pub(crate) use supervisor::MigrationServices;
pub use supervisor::RuntimeServiceSupervisor;

use crate::settings::Settings;
use std::sync::{Arc, Mutex as StdMutex};
use tauri::{AppHandle, State};

#[tauri::command]
pub async fn get_runtime_service_snapshot(
    app: AppHandle,
    service: RuntimeServiceKind,
    state: State<'_, Arc<RuntimeServiceSupervisor>>,
) -> Result<RuntimeServiceSnapshot, String> {
    Ok(state.checked_snapshot(Some(&app), service, None).await)
}

#[tauri::command]
pub async fn probe_runtime_service(
    app: AppHandle,
    service: RuntimeServiceKind,
    expected: ExpectedService,
    state: State<'_, Arc<RuntimeServiceSupervisor>>,
) -> Result<RuntimeServiceSnapshot, String> {
    Ok(state
        .checked_snapshot(Some(&app), service, Some(&expected))
        .await)
}

#[tauri::command]
pub async fn start_runtime_service(
    app: AppHandle,
    service: RuntimeServiceKind,
    retry: Option<bool>,
    expected: Option<ExpectedService>,
    state: State<'_, Arc<RuntimeServiceSupervisor>>,
) -> Result<RuntimeServiceSnapshot, String> {
    if retry == Some(true) {
        let expected = expected.ok_or("stale_service_control: missing original target")?;
        return state.retry_start(Some(&app), service, expected).await;
    }
    state.start(Some(&app), service).await
}

#[tauri::command]
pub async fn stop_runtime_service(
    app: AppHandle,
    service: RuntimeServiceKind,
    expected: ExpectedService,
    state: State<'_, Arc<RuntimeServiceSupervisor>>,
) -> Result<RuntimeServiceSnapshot, String> {
    state.stop_checked(Some(&app), service, expected).await
}

#[tauri::command]
pub async fn restart_runtime_service(
    app: AppHandle,
    service: RuntimeServiceKind,
    reason: Option<String>,
    expected: ExpectedService,
    state: State<'_, Arc<RuntimeServiceSupervisor>>,
) -> Result<RuntimeServiceSnapshot, String> {
    state
        .restart_checked(
            Some(&app),
            service,
            reason.as_deref().unwrap_or("controlled_restart"),
            Some(expected),
        )
        .await
}

#[tauri::command]
pub async fn prepare_voice_runtime(
    app: AppHandle,
    request_id: String,
    expected: ExpectedService,
    settings: State<'_, Arc<StdMutex<Settings>>>,
    state: State<'_, Arc<RuntimeServiceSupervisor>>,
) -> Result<RuntimeServiceSnapshot, String> {
    let consent_accepted = settings
        .lock()
        .map_err(|_| "settings lock poisoned".to_string())?
        .voice_tunnel_consent_accepted;
    if !consent_accepted {
        return Err("voice_tunnel_consent_required".to_string());
    }
    state
        .prepare_voice_runtime(Some(&app), &request_id, &expected)
        .await
}

#[tauri::command]
pub async fn stop_voice_tunnel(
    app: AppHandle,
    request_id: String,
    state: State<'_, Arc<RuntimeServiceSupervisor>>,
) -> Result<RuntimeServiceSnapshot, String> {
    state.stop_voice_tunnel(Some(&app), &request_id).await
}
