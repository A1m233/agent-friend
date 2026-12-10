use serde::{Deserialize, Serialize};
use std::collections::HashSet;

pub(super) fn request_id(value: &str) -> bool {
    hex(value, 32)
}
pub(super) fn hex(value: &str, len: usize) -> bool {
    value.len() == len
        && value
            .bytes()
            .all(|ch| ch.is_ascii_digit() || (b'a'..=b'f').contains(&ch))
}

#[derive(Deserialize)]
pub(super) struct Ticket {
    pub schema_version: u32,
    pub request_id: String,
    pub operation_id: String,
    pub attempt: u32,
    pub expires_at_ms: u64,
    #[cfg(windows)]
    #[serde(flatten)]
    pub scope: super::consent::Scope,
}

#[derive(Clone, Debug, PartialEq, Eq, Hash, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub(super) struct Binding {
    pub volume: u64,
    pub file_id: String,
}

#[derive(Clone, Debug, PartialEq, Eq, Hash, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub(super) struct Target {
    pub relative_path: String,
    pub binding: Binding,
}

#[derive(Debug, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub(super) struct Failure {
    pub code: String,
    #[serde(skip_serializing_if = "Option::is_none")]
    relative_path: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    winerror: Option<u32>,
}

#[derive(Debug, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub(super) struct Event {
    schema_version: u32,
    pub request_id: String,
    operation_id: String,
    attempt: u32,
    pub sequence: u32,
    pub phase: String,
    pub status: String,
    changed_count: usize,
    pub first_error: Option<Failure>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub target: Option<Target>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub worker_pid: Option<u32>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub worker_creation: Option<u64>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub worker_state: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub plan_count: Option<usize>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub plan_sha256: Option<String>,
}

pub(super) fn relative(value: &str) -> bool {
    value == "."
        || (!value.is_empty()
            && value.len() <= 4096
            && value.split('/').all(|part| {
                !part.is_empty()
                    && part != "."
                    && part != ".."
                    && !part
                        .chars()
                        .any(|c| c.is_control() || matches!(c, '\\' | ':' | '|'))
            }))
}

pub(super) fn identifier(value: &str) -> bool {
    (1..=96).contains(&value.len())
        && value
            .bytes()
            .all(|ch| ch.is_ascii_alphanumeric() || matches!(ch, b'_' | b'-' | b'.'))
}

#[derive(Default)]
pub(super) struct Progress {
    pub sequence: u32,
    phase: Stage,
    planned: usize,
    pending: Option<Target>,
    changed: HashSet<Target>,
}

#[derive(Default, PartialEq)]
enum Stage {
    #[default]
    Start,
    Ready,
    Elevation,
    Planning,
    Confirmation,
    Finished,
}

impl Progress {
    #[cfg(windows)]
    pub fn collecting_plan(&self) -> bool {
        self.phase == Stage::Planning
    }
    pub fn accept(&mut self, ticket: &Ticket, e: &Event) -> Result<(), &'static str> {
        let err = "workspace_admin_invalid_event";
        if e.schema_version != 1
            || e.request_id != ticket.request_id
            || e.operation_id != ticket.operation_id
            || e.attempt != ticket.attempt
            || e.sequence != self.sequence + 1
            || e.sequence > 8210
            || (e.phase != "finished" && (e.status != "running" || e.first_error.is_some()))
            || (e.phase != "before_change" && e.phase != "changed" && e.target.is_some())
            || (!matches!(e.phase.as_str(), "planning" | "finished")
                && (e.worker_pid.is_some() || e.worker_creation.is_some()))
            || (e.phase != "finished" && e.worker_state.is_some())
            || (e.phase != "awaiting_confirmation"
                && (e.plan_count.is_some() || e.plan_sha256.is_some()))
        {
            return Err(err);
        }
        match e.phase.as_str() {
            "broker_ready" if self.phase == Stage::Start => self.phase = Stage::Ready,
            "awaiting_elevation" if self.phase == Stage::Ready => self.phase = Stage::Elevation,
            "planning"
                if self.phase == Stage::Elevation
                    && e.worker_pid.unwrap_or(0) != 0
                    && e.worker_creation.unwrap_or(0) != 0 =>
            {
                self.phase = Stage::Planning
            }
            "awaiting_confirmation" if self.phase == Stage::Planning => {
                self.planned = e.plan_count.filter(|n| *n <= 4096).ok_or(err)?;
                if !e.plan_sha256.as_deref().is_some_and(|sha| hex(sha, 64)) {
                    return Err(err);
                }
                self.phase = Stage::Confirmation;
            }
            "before_change" if self.phase == Stage::Confirmation && self.pending.is_none() => {
                let item = e.target.as_ref().ok_or(err)?;
                if !relative(&item.relative_path)
                    || !hex(&item.binding.file_id, 32)
                    || self.changed.contains(item)
                    || self.changed.len() >= self.planned
                {
                    return Err(err);
                }
                self.pending = Some(item.clone());
            }
            "changed" if self.phase == Stage::Confirmation => {
                let item = e.target.as_ref().ok_or(err)?;
                if self.pending.as_ref() != Some(item) {
                    return Err(err);
                }
                self.changed.insert(self.pending.take().ok_or(err)?);
            }
            "finished" if self.phase != Stage::Finished => {
                if !matches!(
                    e.worker_state.as_deref(),
                    Some("not_created" | "closed" | "unknown")
                ) || (e.worker_pid.is_some() != e.worker_creation.is_some())
                    || (e.worker_state.as_deref() == Some("closed") && e.worker_pid.is_none())
                    || (e.worker_state.as_deref() == Some("not_created") && e.worker_pid.is_some())
                {
                    return Err(err);
                }
                if let Some(failure) = &e.first_error {
                    if !identifier(&failure.code)
                        || failure
                            .relative_path
                            .as_deref()
                            .is_some_and(|p| !relative(p))
                    {
                        return Err(err);
                    }
                }
                match e.status.as_str() {
                    "applied"
                        if self.phase == Stage::Confirmation
                            && self.pending.is_none()
                            && self.changed.len() == self.planned
                            && e.first_error.is_none() =>
                    {
                        ()
                    }
                    "cancelled" if self.changed.is_empty() && self.pending.is_none() => (),
                    "failed"
                        if self.changed.is_empty()
                            && (self.pending.is_none()
                                || e.worker_state.as_deref() == Some("closed")
                                    && e.worker_pid.is_some()) =>
                    {
                        ()
                    }
                    "partial" | "requires_reconciliation" => (),
                    _ => return Err(err),
                }
                self.phase = Stage::Finished;
            }
            _ => return Err(err),
        }
        if e.changed_count != self.changed.len() {
            return Err(err);
        }
        self.sequence = e.sequence;
        Ok(())
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    fn ticket() -> Ticket {
        Ticket {
            schema_version: 1,
            request_id: "a".repeat(32),
            operation_id: "wrec_123".into(),
            attempt: 1,
            expires_at_ms: 2000,
            #[cfg(windows)]
            scope: super::super::consent::test_scope(),
        }
    }
    fn event(sequence: u32, phase: &str, status: &str) -> Event {
        let mut value = json!({"schema_version":1,"request_id":"a".repeat(32),"operation_id":"wrec_123",
            "attempt":1,"sequence":sequence,"phase":phase,"status":status,"changed_count":0,"first_error":null});
        if phase == "finished" {
            value["worker_state"] = json!("not_created");
        }
        serde_json::from_value(value).unwrap()
    }
    #[test]
    fn elevation_requires_ready_and_cannot_be_replayed() {
        let mut progress = Progress::default();
        assert!(progress
            .accept(&ticket(), &event(1, "awaiting_elevation", "running"))
            .is_err());
        progress
            .accept(&ticket(), &event(1, "broker_ready", "running"))
            .unwrap();
        progress
            .accept(&ticket(), &event(2, "awaiting_elevation", "running"))
            .unwrap();
        assert!(progress
            .accept(&ticket(), &event(2, "awaiting_elevation", "running"))
            .is_err());
        assert!(progress
            .accept(&ticket(), &event(3, "finished", "applied"))
            .is_err());
        let mut cancelled = event(3, "finished", "cancelled");
        cancelled.first_error = Some(Failure {
            code: "workspace_elevation_cancelled".into(),
            relative_path: None,
            winerror: Some(1223),
        });
        let mut wrong_attempt = ticket();
        wrong_attempt.attempt += 1;
        assert!(progress.accept(&wrong_attempt, &cancelled).is_err());
        cancelled.sequence += 1;
        assert!(progress.accept(&ticket(), &cancelled).is_err());
        cancelled.sequence -= 1;
        progress.accept(&ticket(), &cancelled).unwrap();
    }
    #[test]
    fn identifiers_and_relative_names_are_bounded() {
        assert!(request_id(&"a".repeat(32)));
        assert!(!request_id(&"A".repeat(32)));
        assert!(!relative("cache/../elsewhere"));
        assert!(!relative(r"c:\data"));
        assert!(relative("cache/应用.png"));
    }

    #[test]
    fn confirmed_zero_write_failure_can_close_a_write_intent() {
        let mut progress = Progress {
            phase: Stage::Confirmation,
            planned: 1,
            pending: Some(Target {
                relative_path: "entry".into(),
                binding: Binding {
                    volume: 1,
                    file_id: "a".repeat(32),
                },
            }),
            ..Default::default()
        };
        let mut result = event(1, "finished", "failed");
        result.first_error = Some(Failure {
            code: "workspace_object_changed".into(),
            relative_path: Some("entry".into()),
            winerror: None,
        });
        assert!(progress.accept(&ticket(), &result).is_err());
        result.worker_state = Some("closed".into());
        result.worker_pid = Some(10);
        result.worker_creation = Some(11);
        progress.accept(&ticket(), &result).unwrap();
    }
}
