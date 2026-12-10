//! Ticket expiry is the last instant at which a new operation can be
//! authorized. Closing a UI thread, observing a process exit and delivering
//! the report of an already authorized effect can take longer.
use std::time::{Duration, Instant};

pub(crate) const FINAL_DELIVERY: Duration = Duration::from_secs(3);
pub(crate) const WORKER_EXIT_WAIT: Duration = Duration::from_secs(3);

pub(crate) fn worker_reports_until(expires: Instant) -> Instant {
    // Include the confirmation loop's 100 ms timeout poll before final delivery.
    expires + Duration::from_secs(1) + FINAL_DELIVERY
}

pub(crate) fn broker_reports_until(expires: Instant) -> Instant {
    // The broker must observe the real worker exit before reporting closure.
    worker_reports_until(expires) + WORKER_EXIT_WAIT + FINAL_DELIVERY + Duration::from_secs(1)
}

pub(crate) fn effect_or_terminal(phase: &str) -> bool {
    matches!(phase, "changed" | "finished")
}

/// Windows returned ERROR_CANCELLED from the original runas call without a process handle.
/// This one report carries no action, worker identity, plan, target or completed change.
pub(crate) fn is_unstarted_uac_cancellation(frame: &serde_json::Value) -> bool {
    frame["phase"] == "finished"
        && frame["status"] == "cancelled"
        && frame["changed_count"].as_u64() == Some(0)
        && frame["worker_state"] == "not_created"
        && frame["worker_pid"].is_null()
        && frame["worker_creation"].is_null()
        && frame["target"].is_null()
        && frame["plan_count"].is_null()
        && frame["plan_sha256"].is_null()
        && frame["first_error"]["code"] == "workspace_elevation_cancelled"
        && frame["first_error"]["winerror"].as_u64() == Some(1223)
        && frame["first_error"]["relative_path"].is_null()
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    #[test]
    fn only_the_windows_no_worker_cancellation_can_arrive_after_settlement() {
        let observed = json!({"phase":"finished", "status":"cancelled", "changed_count":0,
            "worker_state":"not_created",
            "first_error":{"code":"workspace_elevation_cancelled","winerror":1223}});
        assert!(is_unstarted_uac_cancellation(&observed));
        for (field, value) in [
            ("phase", json!("planning")),
            ("phase", json!("before_change")),
            ("status", json!("applied")),
            ("changed_count", json!(1)),
            ("worker_state", json!("unknown")),
            ("worker_pid", json!(12)),
            ("worker_creation", json!(25)),
            ("plan_count", json!(0)),
            ("target", json!({})),
            (
                "first_error",
                json!({"code":"workspace_cancelled","winerror":1223}),
            ),
            (
                "first_error",
                json!({"code":"workspace_elevation_cancelled","winerror":5}),
            ),
        ] {
            let mut changed = observed.clone();
            changed[field] = value;
            assert!(!is_unstarted_uac_cancellation(&changed), "{field}");
        }
    }
}
