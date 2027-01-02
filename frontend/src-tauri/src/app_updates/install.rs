//! A single worker serializes download and installation for all entry points.
//! Download retries never authorize installation or poll the install guards.
use super::{
    download::Candidate,
    handoff,
    manual::ManualState,
    platform, publish, services,
    state::{Trigger, RETRY},
    state_dir, supervisor, transfer, windows, Updates,
};
use crate::{maintenance, settings};
use std::time::{Duration, Instant};
use tauri::{AppHandle, Manager};

enum Work {
    Expired,
    Download(Candidate),
    Install(Candidate, Trigger),
    Wait(Option<Duration>),
    Stop,
}

fn next(updates: &Updates, now: Instant) -> Work {
    let mut s = updates.lock();
    if s.stopped {
        return Work::Stop;
    }
    if s.expire_at(now) {
        return Work::Expired;
    }
    if s.checking {
        return Work::Wait(s.expires().map(|end| end.saturating_duration_since(now)));
    }
    let Some(target) = s.target.clone() else {
        return Work::Wait(None);
    };
    if s.wants_download() {
        s.downloading = true;
        return Work::Download(target);
    }
    if !s.ready {
        return Work::Wait(None);
    }
    if let Some(request) = &s.manual {
        let wake = request.wake_at(now);
        if wake > now {
            return Work::Wait(Some(wake - now));
        }
        let trigger = Trigger::Manual(request.key.clone());
        s.preparing = true;
        s.phase("preparing", None);
        return Work::Install(target, trigger);
    }
    let delay = s.wait_time(now);
    if delay == Some(Duration::ZERO) {
        s.preparing = true;
        return Work::Install(target, Trigger::Locked(s.session.epoch));
    }
    Work::Wait(delay)
}

pub(super) async fn run(app: AppHandle) {
    let updates = app.state::<Updates>();
    loop {
        match next(&updates, Instant::now()) {
            Work::Expired => publish(&app),
            Work::Stop => return,
            Work::Download(c) => transfer::fetch(&app, &updates, c).await,
            Work::Install(c, t) => {
                if attempt(&app, &updates, &c, t).await {
                    return;
                }
            }
            Work::Wait(delay) => {
                let change = {
                    let mut s = updates.lock();
                    let why = if delay.is_none() {
                        "waiting_lock"
                    } else {
                        "waiting_idle"
                    };
                    if s.ready
                        && s.view.auto_update
                        && s.manual.is_none()
                        && !s
                            .target
                            .as_ref()
                            .is_some_and(|t| s.cancelled_versions.contains(&t.version))
                        && matches!(s.view.phase.as_str(), "ready" | "waiting")
                        && (s.view.phase == "ready"
                            || (s.retry_at.is_none() && s.view.reason.as_deref() != Some(why)))
                    {
                        s.phase("waiting", Some(why));
                        true
                    } else {
                        false
                    }
                };
                if change {
                    publish(&app);
                }
                if let Some(interval) = delay {
                    let _ = tokio::time::timeout(interval, updates.wake.notified()).await;
                } else {
                    updates.wake.notified().await;
                }
            }
        }
    }
}

pub(super) async fn try_startup(app: &AppHandle) -> bool {
    let u = app.state::<Updates>();
    let Some(target) = u.lock().target.clone() else {
        return false;
    };
    if !u.lock().still_valid(&target, &Trigger::Startup) {
        return false;
    }
    attempt(app, &u, &target, Trigger::Startup).await
}

fn valid(
    app: &AppHandle,
    u: &Updates,
    target: &Candidate,
    trigger: &Trigger,
) -> Result<(), String> {
    if !u.lock().still_valid(target, trigger) || crate::exit_windows::closing() {
        return Err("install_cancelled".into());
    }
    if !matches!(trigger, Trigger::Manual(_)) {
        if !settings::update_preferences(app)?.0 {
            return Err("install_cancelled".into());
        }
        platform::eligible()?;
        if matches!(trigger, Trigger::Locked(_)) && !platform::locked()? {
            return Err("not_locked".into());
        }
    }
    Ok(())
}

enum Refusal {
    Defer(String),
    Failure(String),
}
impl From<String> for Refusal {
    fn from(value: String) -> Self {
        Self::Defer(value)
    }
}

async fn attempt(app: &AppHandle, u: &Updates, target: &Candidate, trigger: Trigger) -> bool {
    match enter(app, u, target, &trigger).await {
        Ok(()) => {
            app.exit(0);
            true
        }
        Err(why) => {
            refused(&mut u.lock(), target, &trigger, why, Instant::now());
            publish(app);
            false
        }
    }
}

fn refused(
    s: &mut super::State,
    target: &Candidate,
    trigger: &Trigger,
    why: Refusal,
    now: Instant,
) {
    s.preparing = false;
    // A cancel can win while preparing the installer, reserving a window or
    // rechecking the original reply. Its result must survive the late return.
    if let Trigger::Manual(key) = trigger {
        if !s.manual.as_ref().is_some_and(|request| request.key == *key) || s.expire_at(now) {
            return;
        }
    }
    match why {
        Refusal::Failure(e) => {
            s.finish_manual(ManualState::Failed, Some(&e));
            s.ready = false;
            s.view.downloaded = 0;
            let current = s.current().to_owned();
            s.record.fail(&current, &target.version, &e);
            let _ = s.record.save(&state_dir());
            s.phase("failed", Some(&e));
        }
        Refusal::Defer(e) if matches!(trigger, Trigger::Manual(_)) => s.defer_manual(&e, now),
        Refusal::Defer(e) if !s.view.auto_update => s.phase("ready", Some(&e)),
        Refusal::Defer(e) => {
            if matches!(trigger, Trigger::Locked(epoch) if *epoch == s.session.epoch) {
                s.retry_at = Some(now + RETRY);
            }
            s.phase("waiting", Some(&e));
        }
    }
}

fn begin_preparation(
    state: &mut super::State,
    target: &Candidate,
    trigger: &Trigger,
) -> Result<(), Refusal> {
    // A cancellation can win between the asynchronous probe and publication.
    // Check and set the phase in one critical section, like the final commit.
    if !state.still_valid(target, trigger) {
        return Err(Refusal::Defer("install_cancelled".into()));
    }
    state.phase("preparing", None);
    Ok(())
}

async fn enter(
    app: &AppHandle,
    u: &Updates,
    target: &Candidate,
    trigger: &Trigger,
) -> Result<(), Refusal> {
    let automatic = !matches!(trigger, Trigger::Manual(_));
    let boot = trigger == &Trigger::Startup;
    if let Trigger::Manual(key) = trigger {
        if let Some(id) = key.source.as_deref() {
            services::recheck_install(app, id).await?;
        }
    }
    valid(app, u, target, trigger)?;
    if !boot {
        maintenance::check_open()?;
        services::probe(app, automatic).await?;
    }
    valid(app, u, target, trigger)?;
    begin_preparation(&mut u.lock(), target, trigger)?;
    publish(app);
    let host = app.clone();
    let package = target.clone();
    let mut prepared = tauri::async_runtime::spawn_blocking(move || {
        let prepare = if boot {
            handoff::prepare_startup
        } else {
            handoff::prepare
        };
        prepare(&host, &package.version, &package.build_id, &package.sha256)
    })
    .await
    .map_err(|_| Refusal::Failure("installation_failed".into()))?
    .map_err(Refusal::Failure)?;
    valid(app, u, target, trigger)?;
    let _maintenance = if boot {
        None
    } else {
        Some(maintenance::begin()?)
    };
    let guards = if boot {
        None
    } else {
        let window = windows::prepare(app, automatic).await?;
        let service = services::prepare(app, automatic).await?;
        Some((window, service))
    };
    let running = supervisor(app)
        .verified_update_identity()
        .await?
        .ok_or_else(|| "invalid_candidate".to_owned())?;
    if u.lock().identity.as_ref() != Some(&running.0) {
        return Err("invalid_candidate".to_owned().into());
    }
    // Write the recovery record first. It is never an installation grant.
    // Dropping the uncommitted handoff removes it, including on a late veto.
    prepared.stage().map_err(Refusal::Failure)?;
    if let Trigger::Manual(key) = trigger {
        if let Some(id) = key.source.as_deref() {
            services::recheck_install(app, id).await?;
        }
    }
    if let Some((window, service)) = &guards {
        window.recheck().await?;
        service.recheck().await?;
        window.validate()?;
    }
    valid(app, u, target, trigger)?;
    // Serialize the final check with preference, activation and lock events.
    // Only a one-byte pipe write remains. No disk or window queries here.
    {
        let mut s = u.lock();
        let commit = || {
            // The window fence itself may have waited across the deadline.
            if !s.still_valid(target, trigger) {
                return Err(Refusal::Defer("install_cancelled".into()));
            }
            prepared.commit().map_err(Refusal::Failure)
        };
        if let Some((window, _)) = &guards {
            window.with_commit(commit)??;
        } else {
            commit()?;
        }
        s.stopped = true;
        s.finish_manual(ManualState::Installing, None);
        s.phase("installing", None);
    }
    if let Some((window, service)) = guards {
        window.commit();
        service.commit();
    }
    // Keep application writes closed during normal exit.
    maintenance::block();
    publish(app);
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::super::{download, manual::Manual, state::MANUAL_LIMIT};
    use super::*;

    #[test]
    fn transient_probe_retries_but_real_work_requires_resume_with_the_same_deadline() {
        let u = Updates::default();
        let now = Instant::now();
        let target = download::fixture();
        let task = Manual::new(&target.version, None, now);
        let id = task.key.id.clone();
        {
            let mut s = u.lock();
            s.set_target(Some(target.clone()), true);
            s.manual = Some(task);
            s.view.auto_update = true;
            s.session.observe(Some(true), now);
        }
        let fail = |now, reason: &str| {
            let Work::Install(_, trigger @ Trigger::Manual(_)) = next(&u, now) else {
                panic!("expected a manual attempt");
            };
            refused(
                &mut u.lock(),
                &target,
                &trigger,
                Refusal::Defer(reason.into()),
                now,
            );
        };
        fail(now, "bridge_unavailable");
        assert!(matches!(next(&u, now), Work::Wait(Some(d)) if d > Duration::ZERO));
        assert_eq!(
            u.lock().publish().manual_request.unwrap().state,
            ManualState::Waiting
        );
        let busy = now + Duration::from_secs(3);
        fail(busy, "window_busy");
        let request = u.lock().publish().manual_request.unwrap();
        assert_eq!(request.state, ManualState::Paused);
        assert_eq!(request.reason.as_deref(), Some("window_busy"));
        let later = now + Duration::from_secs(400);
        assert!(
            matches!(next(&u, later), Work::Wait(Some(d)) if d == MANUAL_LIMIT - Duration::from_secs(400))
        );
        {
            let mut s = u.lock();
            assert!(s.wait_time(later).is_none());
            s.control_request(&target.version, &id, true, Some("qq-turn".into()), later)
                .unwrap();
            assert!(s.confirm_source("qq-turn", later + MANUAL_LIMIT));
            assert_eq!(s.expires(), Some(now + MANUAL_LIMIT));
        }
        fail(later, "voice_activity_blocked");
        assert!(u
            .lock()
            .control_request(&target.version, &id, true, None, now + MANUAL_LIMIT)
            .is_err());
        assert!(matches!(next(&u, now + MANUAL_LIMIT), Work::Expired));
        assert_eq!(
            u.lock().publish().manual_request.unwrap().state,
            ManualState::Expired
        );
        assert!(matches!(next(&u, now + MANUAL_LIMIT), Work::Wait(None)));
    }

    #[test]
    fn cancelling_preparation_defeats_late_callbacks_and_same_version_restarts() {
        let u = Updates::default();
        let now = Instant::now();
        let target = download::fixture();
        let task = Manual::new(&target.version, None, now);
        let id = task.key.id.clone();
        {
            let mut s = u.lock();
            s.set_target(Some(target.clone()), true);
            s.manual = Some(task);
            s.view.auto_update = true;
            s.session.observe(Some(true), now);
        }
        let Work::Install(_, trigger) = next(&u, now) else {
            panic!()
        };
        {
            let mut s = u.lock();
            assert_eq!(
                s.publish().manual_request.unwrap().state,
                ManualState::Preparing
            );
            s.control_request(&target.version, &id, false, None, now)
                .unwrap();
            assert!(!s.still_valid(&target, &trigger));
            assert!(begin_preparation(&mut s, &target, &trigger).is_err());
            assert_eq!(s.view.phase, "ready");
            refused(
                &mut s,
                &target,
                &trigger,
                Refusal::Failure("late".into()),
                now,
            );
            assert!(s.record.result.is_none());
            s.set_target(None, false);
            s.set_target(Some(target.clone()), true);
            assert_eq!(
                s.publish().manual_request.unwrap().state,
                ManualState::Cancelled
            );
        }
        let later = now + Duration::from_secs(400);
        assert!(matches!(next(&u, later), Work::Wait(None)));
        u.lock().manual = Some(Manual::new(&target.version, None, now));
        assert!(!u.lock().still_valid(&target, &trigger));
        assert!(matches!(
            next(&u, later),
            Work::Install(_, Trigger::Manual(_))
        ));
    }

    #[test]
    fn duplicate_request_cannot_replace_a_pending_reply_or_renew_its_budget() {
        use super::super::UpdateRequest;
        let u = Updates::default();
        let target = download::fixture();
        let now = Instant::now();
        let mut s = u.lock();
        s.set_target(Some(target.clone()), true);
        s.manual = Some(Manual::new(&target.version, Some("original".into()), now));
        let end = s.expires().unwrap();
        let id = s.publish().manual_request.unwrap().id;
        for request in [
            UpdateRequest::Settings(end),
            UpdateRequest::Conversation("another".into()),
        ] {
            s.accept_request(&target, request, 0, None, std::path::Path::new("."))
                .unwrap();
            assert_eq!(s.expires(), Some(end));
            assert_eq!(s.publish().manual_request.unwrap().id, id);
        }
        assert!(!s.confirm_source("another", now + MANUAL_LIMIT));
        assert!(s.expire_at(end));
        assert!(!s.confirm_source("original", now + MANUAL_LIMIT));
        assert_eq!(
            s.publish().manual_request.unwrap().reason.as_deref(),
            Some("reply_timeout")
        );
        s.view.auto_update = true;
        s.session.observe(Some(true), now);
        assert_eq!(s.wait_time(now + MANUAL_LIMIT), None);
    }

    #[test]
    fn worker_arms_no_timer_before_verified_download_and_continuous_lock() {
        let u = Updates::default();
        let now = Instant::now();
        let candidate = download::fixture();
        u.lock().set_target(Some(candidate.clone()), false);
        assert!(matches!(next(&u, now), Work::Wait(None)));
        u.lock().view.auto_update = true;
        assert!(matches!(next(&u, now), Work::Download(_)));
        {
            let mut s = u.lock();
            s.downloading = false;
            s.set_target(Some(candidate), true);
        }
        assert!(matches!(next(&u, now), Work::Wait(None)));
        u.lock().session.observe(Some(true), now);
        let deadline = now + Duration::from_secs(300);
        assert!(matches!(next(&u, now), Work::Wait(Some(d)) if d == Duration::from_secs(300)));
        u.lock().disabling = true;
        assert!(matches!(next(&u, deadline), Work::Wait(None)));
        u.lock().disabling = false;
        assert!(matches!(
            next(&u, deadline),
            Work::Install(_, Trigger::Locked(_))
        ));
        {
            let mut s = u.lock();
            s.preparing = false;
            s.retry_at = Some(deadline + RETRY);
        }
        assert!(matches!(next(&u, deadline), Work::Wait(Some(RETRY))));
        u.lock().session.observe(None, deadline);
        assert!(matches!(next(&u, deadline + RETRY), Work::Wait(None)));
    }

    #[test]
    fn cached_failure_requires_reverification_and_explicit_retry() {
        let u = Updates::default();
        let now = Instant::now();
        let candidate = download::fixture();
        let request = Manual::new(&candidate.version, Some("source-turn".into()), now);
        let manual = Trigger::Manual(request.key.clone());
        {
            let mut s = u.lock();
            s.view.auto_update = true;
            s.record
                .fail("0.4.7", &candidate.version, "installation_failed");
            s.set_target(Some(candidate), true);
        }
        assert!(matches!(next(&u, now), Work::Wait(None)));
        u.lock().manual = Some(request);
        assert!(matches!(next(&u, now), Work::Download(_)));
        {
            let mut s = u.lock();
            s.downloading = false;
            s.ready = true;
        }
        assert!(matches!(next(&u, now), Work::Wait(Some(_))));
        assert!(u.lock().confirm_source("source-turn", now + MANUAL_LIMIT));
        assert!(matches!(next(&u, now), Work::Install(_, t) if t == manual));
        u.lock().stopped = true;
        assert!(matches!(next(&u, now), Work::Stop));
    }
}
