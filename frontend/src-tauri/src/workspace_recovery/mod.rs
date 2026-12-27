#[cfg(windows)]
mod consent;
#[cfg(windows)]
mod consent_dialog;
#[cfg(windows)]
mod coordinator;
#[cfg(windows)]
mod coordinator_peer;
#[cfg(windows)]
pub(crate) mod image_security;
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

// Older chat windows can still invoke these commands. The only ticket the
// Bridge issued here was for accounting. Do not probe, claim or re-dispatch it.
// The Bridge reconciles previously dispatched requests from their journals.
const INVALID_INVOCATION: &str = "workspace_admin_invalid_invocation";
const UNAVAILABLE: &str = if cfg!(windows) {
    "workspace_admin_ineligible"
} else {
    "workspace_admin_platform_unavailable"
};

#[tauri::command]
pub(crate) async fn get_workspace_admin_recovery_availability(
    window: tauri::WebviewWindow,
) -> Availability {
    let code = if window.label() == "chat" {
        UNAVAILABLE
    } else {
        INVALID_INVOCATION
    };
    Availability {
        available: false,
        error_code: Some(code.into()),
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
    retired_request(window.label(), &request_id)
}

fn retired_request(label: &str, request_id: &str) -> LaunchResult {
    if label != "chat"
        || request_id.len() != 32
        || !request_id
            .bytes()
            .all(|c| c.is_ascii_digit() || (b'a'..=b'f').contains(&c))
    {
        return LaunchResult::new("", "unavailable", Some(INVALID_INVOCATION));
    }
    LaunchResult::new(request_id, "unavailable", Some(UNAVAILABLE))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn legacy_chat_request_returns_an_unavailable_receipt() {
        let id = "1".repeat(32);
        let receipt = retired_request("chat", &id);
        assert_eq!(receipt.schema_version, 1);
        assert_eq!(receipt.request_id, id);
        assert_eq!(receipt.status, "unavailable");
        assert_eq!(receipt.error_code.as_deref(), Some(UNAVAILABLE));
    }

    #[test]
    fn invalid_callers_do_not_get_an_echoed_identifier() {
        for result in [
            retired_request("pet", &"a".repeat(32)),
            retired_request("chat", "../ticket"),
            retired_request("chat", &"g".repeat(32)),
        ] {
            assert_eq!(result.error_code.as_deref(), Some(INVALID_INVOCATION));
            assert!(result.request_id.is_empty());
        }
    }
}
