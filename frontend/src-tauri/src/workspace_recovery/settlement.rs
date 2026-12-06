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
