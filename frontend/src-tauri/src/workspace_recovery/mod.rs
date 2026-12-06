#[cfg(windows)]
mod consent;
#[cfg(windows)]
mod consent_dialog;
#[cfg(windows)]
mod coordinator;
#[cfg(windows)]
mod coordinator_peer;
#[cfg(windows)]
mod image_security;
#[cfg(windows)]
mod native_loader;
#[cfg(windows)]
mod pipe;
#[cfg(windows)]
mod presentation;
#[cfg(any(windows, test))]
mod protocol;
#[cfg(windows)]
mod settlement;
#[cfg(windows)]
mod windows_host;

use serde::Serialize;

#[derive(Serialize, serde::Deserialize)]
#[serde(deny_unknown_fields)]
pub(crate) struct LaunchResult {
    schema_version: u32,
    request_id: String,
    status: String,
    error_code: Option<String>,
}

#[derive(Serialize)]
pub(crate) struct Availability {
    available: bool,
    error_code: Option<String>,
}

#[tauri::command]
pub(crate) async fn get_workspace_admin_recovery_availability(
    window: tauri::WebviewWindow,
) -> Availability {
    if window.label() != "chat" {
        return Availability {
            available: false,
            error_code: Some("workspace_admin_invalid_invocation".into()),
        };
    }
    #[cfg(windows)]
    let result = tauri::async_runtime::spawn_blocking(coordinator::probe)
        .await
        .unwrap_or_else(|_| Err("workspace_admin_host_unqualified".into()));
    #[cfg(not(windows))]
    let result = Err::<(), String>("workspace_admin_platform_unavailable".into());
    Availability {
        available: result.is_ok(),
        error_code: result.err(),
    }
}

pub fn run_native_cli() -> Option<i32> {
    let mut args = std::env::args_os().skip(1);
    let mode = args.next()?;
    #[cfg(windows)]
    if mode == coordinator::MODE {
        let Some(id) = args.next().and_then(|s| s.into_string().ok()) else {
            return Some(2);
        };
        return Some(
            if args.next().is_none() && coordinator::serve(&id).is_ok() {
                0
            } else {
                2
            },
        );
    }
    if mode != "--qualify-workspace-recovery" {
        return None;
    }
    #[cfg(windows)]
    {
        let Some(id) = args.next().and_then(|s| s.into_string().ok()) else {
            return Some(2);
        };
        if args.next().is_some()
            || !protocol::request_id(&id)
            || !crate::install_contract::embedded_profile()
                .is_ok_and(|p| p.profile_id == "installer-smoke")
        {
            return Some(2);
        }
        let result = coordinator::start(&id, None);
        println!("{}", serde_json::to_string(&result).ok()?);
        Some(if result.status == "applied" { 0 } else { 1 })
    }
    #[cfg(not(windows))]
    Some(2)
}

impl LaunchResult {
    fn new(request: &str, status: &str, code: Option<&str>) -> Self {
        Self {
            schema_version: 1,
            request_id: request.into(),
            status: status.into(),
            error_code: code.map(str::to_owned),
        }
    }
}

#[tauri::command]
pub(crate) async fn start_workspace_admin_recovery(
    window: tauri::WebviewWindow,
    request_id: String,
) -> LaunchResult {
    if window.label() != "chat"
        || request_id.len() != 32
        || !request_id
            .bytes()
            .all(|c| c.is_ascii_digit() || (b'a'..=b'f').contains(&c))
    {
        return LaunchResult::new(
            "",
            "unavailable",
            Some("workspace_admin_invalid_invocation"),
        );
    }
    #[cfg(windows)]
    {
        let key = request_id.clone();
        let Ok(hwnd) = window.hwnd() else {
            return LaunchResult::new(
                &key,
                "unavailable",
                Some("workspace_admin_requester_closed"),
            );
        };
        let owner = hwnd.0 as usize as u64;
        tauri::async_runtime::spawn_blocking(move || coordinator::start(&key, Some(owner)))
            .await
            .unwrap_or_else(|_| {
                LaunchResult::new(
                    &request_id,
                    "requires_reconciliation",
                    Some("workspace_admin_host_interrupted"),
                )
            })
    }
    #[cfg(not(windows))]
    {
        LaunchResult::new(
            &request_id,
            "unavailable",
            Some("workspace_admin_platform_unavailable"),
        )
    }
}
