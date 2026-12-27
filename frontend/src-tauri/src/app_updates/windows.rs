//! Short-lived agreement with the actual input-owning WebViews, including hidden ones.
//! Startup installs before the desktop opens do not use this protocol.
use std::{
    collections::HashSet,
    sync::{Arc, Mutex},
    time::{Duration, Instant},
};

use serde::{Deserialize, Serialize};
use tauri::{AppHandle, Emitter, Manager, State, WebviewWindow};
use tokio::sync::oneshot;

const EVENT: &str = "app-update://window";
const PARTICIPANTS: [&str; 4] = ["chat", "pet", "bubble", "voice-call"];
const RESPONSE_TIMEOUT: Duration = Duration::from_secs(4);
const RESERVATION: Duration = Duration::from_secs(25);
const BUSY: &str = "window_busy";
const UNAVAILABLE: &str = "window_unavailable";
const RECENT: &str = "recent_interaction";

type Outcome = Result<(), String>;

#[derive(Clone, Copy, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "lowercase")]
pub(crate) enum Phase {
    Prepare,
    Verify,
    Release,
}

#[derive(Clone, Serialize)]
#[serde(rename_all = "camelCase")]
struct Probe<'a> {
    nonce: &'a str,
    phase: Phase,
    automatic: bool,
    ttl_ms: u64,
}

struct Attempt {
    nonce: String,
    automatic: bool,
    deadline: Instant,
    phase: Phase,
    awaiting: HashSet<&'static str>,
    callback: Option<oneshot::Sender<Outcome>>,
    veto: Option<&'static str>,
}

impl Attempt {
    fn new(nonce: String, automatic: bool) -> Self {
        Self {
            nonce,
            automatic,
            deadline: Instant::now() + RESERVATION,
            phase: Phase::Prepare,
            awaiting: HashSet::new(),
            callback: None,
            veto: None,
        }
    }

    fn check(&self, nonce: &str) -> Outcome {
        if self.nonce != nonce || Instant::now() >= self.deadline {
            return Err(UNAVAILABLE.into());
        }
        if let Some(reason) = self.veto {
            return Err(reason.into());
        }
        Ok(())
    }

    fn confirmed(&self, nonce: &str, phase: Phase) -> Outcome {
        self.check(nonce)?;
        if self.phase != phase || !self.awaiting.is_empty() {
            return Err(UNAVAILABLE.into());
        }
        Ok(())
    }

    fn begin(&mut self, phase: Phase) -> oneshot::Receiver<Outcome> {
        let (tx, rx) = oneshot::channel();
        self.phase = phase;
        self.awaiting = PARTICIPANTS.into_iter().collect();
        self.callback = Some(tx);
        rx
    }

    fn reject(&mut self, reason: &'static str) {
        self.veto = Some(reason);
        if let Some(tx) = self.callback.take() {
            let _ = tx.send(Err(reason.into()));
        }
    }

    fn reply(&mut self, label: &str, nonce: &str, phase: Phase, busy: bool, recent: bool) {
        if nonce != self.nonce || !PARTICIPANTS.contains(&label) {
            return;
        }
        // A change invalidates both rounds, including after the window already answered.
        if busy {
            self.reject(BUSY);
        } else if recent && self.automatic {
            self.reject(RECENT);
        } else if self.phase == phase && self.awaiting.remove(label) && self.awaiting.is_empty() {
            if let Some(tx) = self.callback.take() {
                let _ = tx.send(Ok(()));
            }
        }
    }
}

#[derive(Clone, Default)]
pub(crate) struct WindowFence(Arc<Mutex<Option<Attempt>>>);

impl WindowFence {
    fn with_confirmation<T>(
        &self,
        nonce: &str,
        phase: Phase,
        action: impl FnOnce() -> T,
    ) -> Result<T, String> {
        let slot = self.0.lock().map_err(|_| UNAVAILABLE)?;
        slot.as_ref().ok_or(UNAVAILABLE)?.confirmed(nonce, phase)?;
        Ok(action())
    }
}

#[tauri::command]
pub(crate) fn app_update_window_reply(
    window: WebviewWindow,
    state: State<'_, WindowFence>,
    nonce: String,
    phase: Phase,
    busy: bool,
    recent: bool,
) {
    if let Ok(mut slot) = state.0.lock() {
        if let Some(attempt) = slot.as_mut() {
            attempt.reply(window.label(), &nonce, phase, busy, recent);
        }
    }
}

pub(crate) fn invalidate(app: &AppHandle) {
    if let Some(state) = app.try_state::<WindowFence>() {
        if let Ok(mut slot) = state.0.lock() {
            if let Some(attempt) = slot.as_mut() {
                attempt.reject(BUSY);
            }
        }
    }
}

fn inspect_windows(app: &AppHandle) -> Outcome {
    let windows = app.webview_windows();
    if PARTICIPANTS
        .iter()
        .any(|label| !windows.contains_key(*label))
    {
        return Err(UNAVAILABLE.into());
    }
    // An extra window (notably the onboarding editor) cannot attest to its draft state.
    if windows.len() != PARTICIPANTS.len()
        || app
            .state::<crate::VoiceLaunchState>()
            .pending_start
            .lock()
            .map_err(|_| UNAVAILABLE)?
            .is_some()
    {
        return Err(BUSY.into());
    }
    Ok(())
}

pub(crate) struct WindowLease {
    app: AppHandle,
    fence: WindowFence,
    nonce: String,
    automatic: bool,
    committed: bool,
}

pub(crate) async fn prepare(app: &AppHandle, automatic: bool) -> Result<WindowLease, String> {
    inspect_windows(app)?;
    let nonce = format!("{:032x}", rand::random::<u128>());
    let fence = app.state::<WindowFence>().inner().clone();
    {
        let mut slot = fence.0.lock().map_err(|_| UNAVAILABLE)?;
        if slot.as_ref().is_some_and(|a| Instant::now() < a.deadline) {
            return Err(BUSY.into());
        }
        *slot = Some(Attempt::new(nonce.clone(), automatic));
    }
    let lease = WindowLease {
        app: app.clone(),
        fence,
        nonce,
        automatic,
        committed: false,
    };
    lease.ask(Phase::Prepare).await?;
    Ok(lease)
}

impl WindowLease {
    fn send(&self, phase: Phase) -> Outcome {
        for label in PARTICIPANTS {
            let sent = self.app.emit_to(
                label,
                EVENT,
                Probe {
                    nonce: &self.nonce,
                    phase,
                    automatic: self.automatic,
                    ttl_ms: RESERVATION.as_millis() as u64,
                },
            );
            if sent.is_err() && phase != Phase::Release {
                return Err(UNAVAILABLE.into());
            }
        }
        Ok(())
    }

    async fn ask(&self, phase: Phase) -> Outcome {
        let rx = {
            let mut slot = self.fence.0.lock().map_err(|_| UNAVAILABLE)?;
            let attempt = slot.as_mut().ok_or(UNAVAILABLE)?;
            attempt.check(&self.nonce)?;
            attempt.begin(phase)
        };
        self.send(phase)?;
        tokio::time::timeout(RESPONSE_TIMEOUT, rx)
            .await
            .map_err(|_| UNAVAILABLE)?
            .map_err(|_| UNAVAILABLE)??;
        self.ensure_phase(phase)
    }

    pub(crate) async fn recheck(&self) -> Outcome {
        self.ask(Phase::Verify).await
    }

    pub(crate) fn validate(&self) -> Outcome {
        self.ensure_phase(Phase::Verify)
    }

    /// Serialize the final grant with late input vetoes. The caller has already
    /// completed all window, service, platform and disk checks.
    pub(crate) fn with_commit<T>(&self, commit: impl FnOnce() -> T) -> Result<T, String> {
        self.fence
            .with_confirmation(&self.nonce, Phase::Verify, commit)
    }

    fn ensure_phase(&self, phase: Phase) -> Outcome {
        inspect_windows(&self.app)?;
        self.fence.with_confirmation(&self.nonce, phase, || ())
    }

    pub(crate) fn commit(mut self) {
        self.committed = true;
    }
}

impl Drop for WindowLease {
    fn drop(&mut self) {
        if self.committed {
            return;
        }
        if let Ok(mut slot) = self.fence.0.lock() {
            if slot.as_ref().is_some_and(|a| a.nonce == self.nonce) {
                *slot = None;
            }
        }
        let _ = self.send(Phase::Release);
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn requires_every_window_on_both_rounds_and_accepts_late_veto() {
        let mut attempt = Attempt::new("a".into(), false);
        let mut first = attempt.begin(Phase::Prepare);
        for label in PARTICIPANTS {
            attempt.reply(label, "a", Phase::Prepare, false, true);
        }
        assert_eq!(first.try_recv(), Ok(Ok(())));
        assert_eq!(
            attempt.confirmed("a", Phase::Verify),
            Err(UNAVAILABLE.into())
        );

        let mut last = attempt.begin(Phase::Verify);
        for label in PARTICIPANTS {
            attempt.reply(label, "b", Phase::Verify, true, false);
            attempt.reply(label, "a", Phase::Prepare, false, false);
            attempt.reply("chat", "a", Phase::Verify, false, false);
        }
        assert!(last.try_recv().is_err());
        assert_eq!(
            attempt.confirmed("a", Phase::Verify),
            Err(UNAVAILABLE.into())
        );
        for label in PARTICIPANTS {
            attempt.reply(label, "a", Phase::Verify, false, false);
        }
        assert_eq!(last.try_recv(), Ok(Ok(())));
        assert!(attempt.confirmed("a", Phase::Verify).is_ok());
        attempt.reply("chat", "a", Phase::Prepare, true, false);
        assert_eq!(attempt.confirmed("a", Phase::Verify), Err(BUSY.into()));
    }

    #[test]
    fn commit_and_late_veto_share_the_same_fence() {
        let fence = WindowFence::default();
        let other = fence.clone();
        let mut attempt = Attempt::new("a".into(), false);
        let mut done = attempt.begin(Phase::Verify);
        for label in PARTICIPANTS {
            attempt.reply(label, "a", Phase::Verify, false, false);
        }
        assert_eq!(done.try_recv(), Ok(Ok(())));
        *fence.0.lock().unwrap() = Some(attempt);
        let granted = fence.with_confirmation("a", Phase::Verify, || other.0.try_lock().is_err());
        assert_eq!(granted, Ok(true));
        other.0.lock().unwrap().as_mut().unwrap().reject(BUSY);
        let denied: Outcome =
            fence.with_confirmation("a", Phase::Verify, || panic!("granted after veto"));
        assert_eq!(denied, Err(BUSY.into()));
    }

    #[test]
    fn automatic_install_protects_recent_input_and_expired_attempts() {
        let mut attempt = Attempt::new("a".into(), true);
        let mut first = attempt.begin(Phase::Prepare);
        attempt.reply("pet", "a", Phase::Prepare, false, true);
        assert_eq!(first.try_recv(), Ok(Err(RECENT.into())));
        assert_eq!(attempt.check("b"), Err(UNAVAILABLE.into()));
        attempt.deadline = Instant::now();
        assert_eq!(attempt.check("a"), Err(UNAVAILABLE.into()));
    }
}
