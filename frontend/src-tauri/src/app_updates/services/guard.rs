//! Short-lived, reversible admission. Never drain or stop work to make the
//! runtime appear idle. Only the normal exit path performs the actual stop.
use super::{public_reason, supervisor, Kind, Owner, Phase, Supervisor};
use serde::Deserialize;
use serde_json::json;
use std::{sync::Arc, time::Duration};
use tauri::AppHandle;
use tokio::{sync::OwnedRwLockWriteGuard, time::Instant};

const PROBE: &str = "/internal/lifecycle/update/probe";
const PREPARE: &str = "/internal/lifecycle/update/prepare";
const RECHECK: &str = "/internal/lifecycle/update/recheck";
const RELEASE: &str = "/internal/lifecycle/update/release";
// The services release abandoned attempts after 30 s. Reserve enough time for
// the shell's 16 s bounded exit path even if rechecking takes several seconds.
const ADMISSION_WINDOW: Duration = Duration::from_secs(10);

#[derive(Deserialize)]
struct Readiness {
    ready: bool,
    reason: Option<String>,
}

struct Attempt {
    services: Arc<Supervisor>,
    id: String,
    automatic: bool,
    owners: Vec<Owner>,
}

impl Attempt {
    async fn post(&self, owner: &Owner, path: &'static str) -> Result<(), String> {
        let response: Readiness = self
            .services
            .update_post(
                owner,
                path,
                json!({
                    "attemptId": self.id, "instanceId": owner.instance_id,
                    "bootGeneration": owner.boot_generation, "automatic": self.automatic
                }),
            )
            .await?;
        if response.ready {
            Ok(())
        } else {
            Err(public_reason(
                response.reason.as_deref().unwrap_or("activity_unknown"),
            ))
        }
    }
}

pub(crate) struct Guard {
    attempt: Arc<Attempt>,
    release_count: usize,
    deadline: Instant,
    _reservation: OwnedRwLockWriteGuard<()>,
}

impl Guard {
    fn check_deadline(&self) -> Result<(), String> {
        if Instant::now() >= self.deadline {
            return Err("update_reservation_expired".into());
        }
        Ok(())
    }

    pub(crate) async fn recheck(&self) -> Result<(), String> {
        self.check_deadline()?;
        // Check Bridge last, as it also owns the durable IM inbox.
        for owner in self.attempt.owners.iter().rev() {
            self.attempt.post(owner, RECHECK).await?;
        }
        self.check_deadline()
    }

    pub(crate) fn commit(mut self) {
        self.release_count = 0;
    }
}

impl Drop for Guard {
    fn drop(&mut self) {
        let count = self.release_count;
        if count > 0 {
            let attempt = self.attempt.clone();
            // Release only the original boot and attempt. A missing service
            // also has its own finite lease; never start it in order to undo.
            tauri::async_runtime::spawn(async move {
                for owner in attempt.owners[..count].iter().rev() {
                    if attempt.post(owner, RELEASE).await.is_err() {
                        log::warn!(
                            "update preparation release unconfirmed: {:?}",
                            owner.service
                        );
                    }
                }
            });
        }
    }
}

fn voice_stopped(voice: &Owner) -> bool {
    voice.phase == Phase::Stopped
        && !voice.desired
        && !voice.recovering
        && voice.instance_id.is_none()
}

fn participants(bridge: Owner, voice: Owner) -> Result<Vec<Owner>, String> {
    if bridge.phase != Phase::Ready {
        return Err("bridge_unavailable".into());
    }
    match voice.phase {
        Phase::Ready => Ok(vec![bridge, voice]),
        _ if voice_stopped(&voice) => Ok(vec![bridge]),
        _ => Err("voice_unavailable".into()),
    }
}

async fn probe_services(services: Arc<Supervisor>, automatic: bool) -> Result<Attempt, String> {
    let targets = participants(
        services.snapshot(Kind::Bridge).await,
        services.snapshot(Kind::Voice).await,
    )?;
    let attempt = Attempt {
        services,
        id: format!("{:032x}", rand::random::<u128>()),
        automatic,
        owners: targets,
    };
    for owner in &attempt.owners {
        attempt.post(owner, PROBE).await?;
    }
    Ok(attempt)
}

pub(crate) async fn probe(app: &AppHandle, automatic: bool) -> Result<(), String> {
    probe_services(supervisor(app), automatic).await.map(|_| ())
}

pub(crate) async fn prepare(app: &AppHandle, automatic: bool) -> Result<Guard, String> {
    prepare_services(supervisor(app), automatic).await
}

pub(crate) async fn prepare_services(
    services: Arc<Supervisor>,
    automatic: bool,
) -> Result<Guard, String> {
    let attempt = probe_services(services, automatic).await?;
    let reservation = attempt.services.reserve_for_update()?;
    // A disabled Voice can have been started between the probe and admission.
    if attempt.owners.len() == 1 && !voice_stopped(&attempt.services.snapshot(Kind::Voice).await) {
        return Err("voice_unavailable".into());
    }
    let mut guard = Guard {
        attempt: Arc::new(attempt),
        release_count: 0,
        deadline: Instant::now() + ADMISSION_WINDOW,
        _reservation: reservation,
    };
    for owner in &guard.attempt.owners {
        // Record the attempt before awaiting: even a lost HTTP reply or
        // cancelled future can leave a service with an active reservation.
        guard.release_count += 1;
        guard.attempt.post(owner, PREPARE).await?;
    }
    guard.check_deadline()?;
    Ok(guard)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn voice_skip_requires_a_confirmed_stop_and_no_demand() {
        let mut bridge = Owner::stopped(Kind::Bridge);
        let mut voice = Owner::stopped(Kind::Voice);
        assert!(participants(bridge.clone(), voice.clone()).is_err());
        bridge.phase = Phase::Ready;
        assert_eq!(
            participants(bridge.clone(), voice.clone()).unwrap().len(),
            1
        );
        voice.desired = true;
        assert!(participants(bridge.clone(), voice.clone()).is_err());
        voice.phase = Phase::Failed;
        assert!(participants(bridge.clone(), voice.clone()).is_err());
        voice.phase = Phase::Ready;
        assert_eq!(participants(bridge, voice).unwrap().len(), 2);
    }
}
