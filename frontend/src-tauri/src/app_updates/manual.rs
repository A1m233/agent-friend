//! A manual request lives for one host boot. Its result survives subsequent
//! automatic scheduling, but the permission to restart never goes to disk.
use super::state::{State, MANUAL_LIMIT};
use serde::Serialize;
use std::time::{Duration, Instant};

const REPLY_LIMIT: Duration = Duration::from_secs(60);
const RECHECK: Duration = Duration::from_secs(2);

#[derive(Clone, Copy, Debug, PartialEq, Eq, Serialize)]
#[serde(rename_all = "snake_case")]
pub(super) enum ManualState {
    AwaitingReply,
    Downloading,
    Waiting,
    Paused,
    Preparing,
    Installing,
    Cancelled,
    Expired,
    Failed,
    Superseded,
}

#[derive(Clone, Debug, Serialize)]
pub(crate) struct ManualView {
    pub(super) id: String,
    pub(super) version: String,
    pub(super) state: ManualState,
    pub(super) reason: Option<String>,
}

// The id follows the task across resumes. Only the current source may confirm
// a conversation grant. Neither the handle nor an absolute deadline is public.
#[derive(Clone, Debug, PartialEq, Eq)]
pub(super) struct ManualKey {
    pub id: String,
    pub source: Option<String>,
}

#[derive(Debug)]
enum Step {
    AwaitingReply(Instant),
    Runnable,
    Retry(Instant, String),
    Paused(String),
}

pub(super) struct Manual {
    pub key: ManualKey,
    version: String,
    deadline: Option<Instant>,
    step: Step,
}

impl Manual {
    pub fn new(version: &str, source: Option<String>, now: Instant) -> Self {
        let mut request = Self {
            key: ManualKey {
                id: format!("{:032x}", rand::random::<u128>()),
                source: None,
            },
            version: version.into(),
            deadline: None,
            step: Step::Runnable,
        };
        request.start(source, now);
        request
    }

    fn start(&mut self, source: Option<String>, now: Instant) {
        self.key.source = source;
        if self.key.source.is_some() {
            self.step = Step::AwaitingReply(now + REPLY_LIMIT);
        } else {
            self.deadline.get_or_insert(now + MANUAL_LIMIT);
            self.step = Step::Runnable;
        }
    }

    pub fn expires(&self) -> Instant {
        if let Step::AwaitingReply(timeout) = self.step {
            return self.deadline.map_or(timeout, |end| end.min(timeout));
        }
        self.deadline
            .expect("only a pending reply lacks a restart deadline")
    }

    pub fn awaiting_reply(&self) -> bool {
        matches!(self.step, Step::AwaitingReply(_))
    }

    pub fn can_prepare(&self, now: Instant) -> bool {
        now < self.expires() && self.wake_at(now) <= now
    }

    pub fn wake_at(&self, now: Instant) -> Instant {
        match self.step {
            Step::AwaitingReply(_) | Step::Paused(_) => self.expires(),
            Step::Retry(when, _) => self.expires().min(when),
            Step::Runnable => now,
        }
    }

    fn snapshot(&self, state: ManualState, reason: Option<&str>) -> ManualView {
        ManualView {
            id: self.key.id.clone(),
            version: self.version.clone(),
            state,
            reason: reason.map(str::to_owned),
        }
    }

    pub fn view(&self, host: &State) -> ManualView {
        use ManualState::*;
        let (state, reason) = match &self.step {
            Step::AwaitingReply(_) => (AwaitingReply, Some("delivery_pending")),
            Step::Paused(reason) => (Paused, Some(reason.as_str())),
            Step::Retry(_, reason) if !host.preparing => (Waiting, Some(reason.as_str())),
            _ if host.preparing => (Preparing, None),
            _ if !host.ready && host.view.phase == "waiting" => {
                (Waiting, host.view.reason.as_deref())
            }
            _ if !host.ready => (Downloading, None),
            _ => (Waiting, None),
        };
        self.snapshot(state, reason)
    }
}

impl State {
    pub fn finish_manual(&mut self, outcome: ManualState, reason: Option<&str>) {
        if let Some(request) = self.manual.take() {
            // Expiry removes the right to resume. It cannot turn a veto or
            // unresolved user input into an automatic locked-session restart.
            if outcome == ManualState::Expired
                && (matches!(request.step, Step::Paused(_) | Step::AwaitingReply(_))
                    || matches!(&request.step, Step::Retry(_, why) if why == "input_pending" || why == "delivery_pending"))
            {
                self.cancelled_versions.insert(request.version.clone());
            }
            self.view.manual_pending = false;
            self.view.manual_request = Some(request.snapshot(outcome, reason));
            if self.ready {
                self.phase("ready", None);
            }
        }
    }

    pub fn expires(&self) -> Option<Instant> {
        self.manual.as_ref().map(Manual::expires)
    }

    pub fn expire_at(&mut self, now: Instant) -> bool {
        let Some(request) = &self.manual else {
            return false;
        };
        if now < request.expires() {
            return false;
        }
        let reason = if request.deadline.is_some_and(|d| now >= d) {
            "install_expired"
        } else {
            "reply_timeout"
        };
        self.finish_manual(ManualState::Expired, Some(reason));
        true
    }

    pub fn source_matches(&self, handle: &str) -> bool {
        !self.stopped && self.manual.as_ref().and_then(|m| m.key.source.as_deref()) == Some(handle)
    }

    pub fn confirm_source(&mut self, handle: &str, deadline: Instant) -> bool {
        if !self.source_matches(handle) {
            return false;
        }
        let request = self.manual.as_mut().unwrap();
        let now = Instant::now();
        if now >= request.expires() || now >= deadline {
            return false;
        }
        request.deadline = Some(
            request
                .deadline
                .map_or(deadline, |prior| prior.min(deadline)),
        );
        if request.awaiting_reply() {
            request.step = Step::Runnable;
        }
        true
    }

    pub fn control_request(
        &mut self,
        version: &str,
        id: &str,
        resume: bool,
        source: Option<String>,
        now: Instant,
    ) -> Result<(), String> {
        if self.stopped {
            return Err("update_busy".into());
        }
        let request = self
            .manual
            .as_mut()
            .filter(|request| {
                request.key.id == id && request.version == version && now < request.expires()
            })
            .ok_or("invalid_candidate")?;
        if resume {
            if !matches!(request.step, Step::Paused(_)) {
                return Err("update_busy".into());
            }
            request.start(source, now);
        } else {
            self.cancelled_versions.insert(version.into());
            self.finish_manual(ManualState::Cancelled, Some("install_cancelled"));
        }
        Ok(())
    }

    // A failed safety probe is not a withdrawal of the user's instruction.
    // Release all reservations first. Only well-known temporary failures get
    // another automatic probe, unknown blockers require an explicit decision.
    pub fn defer_manual(&mut self, reason: &str, now: Instant) {
        use ManualState::*;
        if self.expire_at(now) {
            return;
        }
        let Some(request) = &mut self.manual else {
            return;
        };
        match reason {
            "reply_timeout" | "install_expired" => self.finish_manual(Expired, Some(reason)),
            "source_invalid" | "install_cancelled" | "invalid_candidate" => {
                self.cancelled_versions.insert(request.version.clone());
                self.finish_manual(Cancelled, Some("source_invalid"));
            }
            "bridge_unavailable"
            | "voice_unavailable"
            | "im_unavailable"
            | "window_unavailable"
            | "service_unavailable"
            | "activity_unknown"
            | "update_reservation_expired"
            | "delivery_pending"
            | "input_pending"
            | "im_busy"
            | "service_busy"
            | "schedule_busy"
            | "settings_lock_failed" => {
                request.step = Step::Retry(now + RECHECK, reason.into());
            }
            _ => request.step = Step::Paused(reason.into()),
        }
        if self.ready {
            self.phase("ready", None);
        }
    }
}
