//! A single worker serializes download and installation for all entry points.
//! Only a verified package on a locked desktop can arm the retry timer.
use super::{
    cache_dir,
    download::{self, Candidate},
    handoff, platform, publish, services,
    state::{Trigger, RETRY},
    state_dir, supervisor, windows, Updates,
};
use crate::{maintenance, settings};
use std::time::{Duration, Instant};
use tauri::{AppHandle, Manager};

enum Work {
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
    if s.checking {
        return Work::Wait(None);
    }
    let Some(target) = s.target.clone() else {
        return Work::Wait(None);
    };
    if s.wants_download() {
        s.downloading = true;
        s.phase("downloading", None);
        return Work::Download(target);
    }
    if !s.ready {
        return Work::Wait(None);
    }
    if let Some(trigger) = s.manual.clone() {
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
            Work::Stop => return,
            Work::Download(c) => fetch(&app, &updates, c).await,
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

async fn fetch(app: &AppHandle, u: &Updates, target: Candidate) {
    publish(app);
    let result = download::prepare(&cache_dir(), &target, |downloaded| {
        let mut s = u.lock();
        if !s.wants_download() || s.target.as_ref() != Some(&target) {
            return false;
        }
        // Do not flood the four WebViews or Bridge with individual TCP chunks.
        if downloaded.saturating_sub(s.view.downloaded) >= 2 * 1024 * 1024 {
            s.view.downloaded = downloaded;
            drop(s);
            publish(app);
        }
        true
    })
    .await;
    {
        let mut s = u.lock();
        s.downloading = false;
        if s.target.as_ref() != Some(&target) || s.stopped {
            return;
        }
        match result {
            Ok(()) => {
                s.ready = true;
                s.view.downloaded = target.size;
                s.phase("ready", None);
            }
            Err(e) => {
                s.manual = None;
                s.suppress_download = true;
                s.view.downloaded = 0;
                if e == "update_cancelled" {
                    s.phase("available", None);
                } else {
                    s.phase("failed", Some(&e));
                }
            }
        }
    }
    publish(app);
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
            let mut s = u.lock();
            s.preparing = false;
            let manual = matches!(trigger, Trigger::Manual(_));
            if manual {
                s.manual = None;
            }
            match why {
                Refusal::Failure(e) => {
                    s.ready = false;
                    s.view.downloaded = 0;
                    let current = s.current().to_owned();
                    s.record.fail(&current, &target.version, &e);
                    let _ = s.record.save(&state_dir());
                    s.phase("failed", Some(&e));
                }
                Refusal::Defer(e) => {
                    if manual || !s.view.auto_update {
                        s.phase("ready", Some(&e));
                    } else {
                        if matches!(trigger,Trigger::Locked(epoch) if epoch==s.session.epoch) {
                            s.retry_at = Some(Instant::now() + RETRY);
                        }
                        s.phase("waiting", Some(&e));
                    }
                }
            }
            drop(s);
            publish(app);
            false
        }
    }
}

async fn enter(
    app: &AppHandle,
    u: &Updates,
    target: &Candidate,
    trigger: &Trigger,
) -> Result<(), Refusal> {
    let automatic = !matches!(trigger, Trigger::Manual(_));
    let boot = trigger == &Trigger::Startup;
    valid(app, u, target, trigger)?;
    if let Trigger::Manual(Some(id)) = trigger {
        services::wait_install(app, id).await?;
    }
    if !boot {
        maintenance::check_open()?;
        services::probe(app, automatic).await?;
    }
    valid(app, u, target, trigger)?;
    u.lock().phase("preparing", None);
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
    if let Trigger::Manual(Some(id)) = trigger {
        services::recheck_install(app, id).await?;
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
        if !s.still_valid(target, trigger) {
            return Err("install_cancelled".to_owned().into());
        }
        let commit = || prepared.commit().map_err(Refusal::Failure);
        if let Some((window, _)) = &guards {
            window.with_commit(commit)??;
        } else {
            commit()?;
        }
        s.stopped = true;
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
    use super::*;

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
        let manual = Trigger::Manual(Some("source-turn".into()));
        {
            let mut s = u.lock();
            s.view.auto_update = true;
            s.record
                .fail("0.4.7", &candidate.version, "installation_failed");
            s.set_target(Some(candidate), true);
        }
        assert!(matches!(next(&u, now), Work::Wait(None)));
        u.lock().manual = Some(manual.clone());
        assert!(matches!(next(&u, now), Work::Download(_)));
        {
            let mut s = u.lock();
            s.downloading = false;
            s.ready = true;
        }
        assert!(matches!(next(&u, now), Work::Install(_, t) if t == manual));
        u.lock().stopped = true;
        assert!(matches!(next(&u, now), Work::Stop));
    }
}
