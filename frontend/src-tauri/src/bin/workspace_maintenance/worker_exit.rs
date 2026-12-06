//! Pre-authentication failures travel only through the retained worker process
//! handle. No diagnostic frame is sent to a peer that has not been verified.

use super::{objects::Error, protocol::FirstError};

const TAG: u32 = 0x4d00_0000;

#[derive(Copy, Clone, Debug, PartialEq, Eq)]
#[repr(u8)]
pub(super) enum Stage {
    DllPolicy,
    WorkerToken,
    PipeCreate,
    PipeAccept,
    Hello,
    PipeClientId,
    PipePrimaryToken,
    PipeImpersonation,
    PipeThreadToken,
    PipeTokenEvidence,
    PipeIdentityMatch,
    Parent,
    Profile,
    HostIdentity,
    HostRegistry,
    HostImage,
    KnownFolder,
    BrokerImage,
    EmbeddedImage,
    WorkerImage,
    FinalReply,
}

// The two peers are the same qualified executable. Only names in these tables
// can enter the host's audit; exit codes of unrelated Windows failures cannot.
const NAMES: [&str; Stage::FinalReply as usize + 1] = [
    "dll_policy",
    "token",
    "pipe_create",
    "pipe_accept",
    "hello",
    "pipe_client_id",
    "pipe_primary_token",
    "pipe_impersonation",
    "pipe_thread_token",
    "pipe_token_evidence",
    "pipe_identity_match",
    "parent",
    "profile",
    "host_identity",
    "host_registry",
    "host_image",
    "known_folder",
    "broker_image",
    "embedded_image",
    "worker_image",
    "final_reply",
];
const REASONS: &[&str] = &[
    "workspace_unclassified",
    "workspace_native_io",
    "workspace_access_denied",
    "workspace_administrator_required",
    "workspace_caller_identity_unverified",
    "workspace_invalid_frame",
    "workspace_invalid_channel",
    "workspace_peer_closed",
    "workspace_channel_timeout",
    "workspace_build_unqualified",
    "workspace_profile_unverified",
    "workspace_admin_untrusted_host",
    "workspace_admin_untrusted_image",
    "workspace_admin_unsafe_path",
    "workspace_image_untrusted",
    "workspace_native_invalid_handle",
    "workspace_pipe_mode_failed",
    "workspace_host_identity_required",
    "workspace_extension_policy_unavailable",
    "workspace_extension_policy_unverified",
    "workspace_signature_policy_unavailable",
    "workspace_signature_policy_unverified",
];
const WINERRORS: &[u32] = &[
    0, 2, 3, 5, 6, 13, 32, 50, 87, 109, 122, 123, 183, 230, 231, 232, 233, 234, 267, 299, 535, 536,
    998, 1008, 1168, 1223, 1300, 1309, 1311, 1314, 1332, 1336, 1337, 1338, 1346, 1347, 1349, 1368,
];

pub(super) fn encode(stage: Stage, error: &Error) -> i32 {
    let reason = REASONS
        .iter()
        .position(|code| *code == error.code)
        .unwrap_or(0) as u32;
    let native = error
        .winerror
        .and_then(|n| WINERRORS.iter().position(|v| *v == n))
        .unwrap_or(0) as u32;
    (TAG | ((stage as u32) << 16) | (reason << 8) | native) as i32
}

pub(super) fn underlying(transport: &FirstError, exit: u32) -> Option<FirstError> {
    let lost_reply = match transport.code.as_str() {
        "workspace_native_io" => matches!(transport.winerror, Some(2 | 109 | 230 | 232 | 233)),
        "workspace_peer_closed" | "workspace_channel_timeout" => true,
        _ => false,
    };
    if !lost_reply || exit & 0xff00_0000 != TAG {
        return None;
    }
    let [native, reason, stage, _] = exit.to_le_bytes();
    let stage = NAMES.get(stage as usize)?;
    let reason = REASONS.get(reason as usize)?.strip_prefix("workspace_")?;
    let native = *WINERRORS.get(native as usize)?;
    Some(FirstError {
        code: format!("workspace_worker_{stage}_{reason}"),
        relative_path: None,
        winerror: (native != 0).then_some(native),
    })
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn only_a_matching_child_exit_can_explain_a_lost_reply() {
        let lost = FirstError {
            code: "workspace_native_io".into(),
            winerror: Some(109),
            relative_path: None,
        };
        let specific = encode(Stage::PipeThreadToken, &Error::windows(5)) as u32;
        let underlying_error = underlying(&lost, specific).unwrap();
        assert_eq!(
            underlying_error.code,
            "workspace_worker_pipe_thread_token_access_denied"
        );
        assert_eq!(underlying_error.winerror, Some(5));
        for other in [
            0,
            1,
            2,
            109,
            0xc0000005,
            TAG | 0x00ff0000,
            TAG | 0xff00,
            TAG | 0xff,
        ] {
            assert!(underlying(&lost, other).is_none());
        }
        let known = FirstError {
            code: "workspace_object_changed".into(),
            winerror: None,
            relative_path: Some("asset".into()),
        };
        assert!(underlying(&known, specific).is_none());
        let unlisted = Error {
            code: "untrusted_contents",
            winerror: Some(u32::MAX),
        };
        let masked = underlying(&lost, encode(Stage::Hello, &unlisted) as u32).unwrap();
        assert_eq!(masked.code, "workspace_worker_hello_unclassified");
        assert_eq!(masked.winerror, None);
    }
}
