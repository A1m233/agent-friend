//! One writer for one authenticated candidate. Connectivity can wake a
//! download, but neither connectivity nor saved bytes can authorize a restart.
use super::{
    cache_dir,
    connectivity::{self, Status},
    download::{self, Candidate},
    publish,
    state::State,
    state_dir, Updates,
};
use std::time::{Duration, Instant};
use tauri::AppHandle;
use tokio::sync::watch;

const CANCELLED: &str = "update_cancelled";
const RESAMPLE: Duration = Duration::from_secs(60);
const ACTIVE_SAMPLE: Duration = Duration::from_secs(15);

fn retry_delay(failures: &mut usize) -> Duration {
    let seconds = [60, 300, 900, 3600][(*failures).min(3)];
    *failures = (*failures + 1).min(3);
    Duration::from_secs(seconds)
}

fn retry_reason(reason: &str) -> Option<&'static str> {
    match reason {
        "update_unavailable" => Some("download_retry"),
        "update_timeout" => Some("download_stalled"),
        "update_proxy_unavailable" => Some("update_proxy_unavailable"),
        "update_proxy_auth" => Some("update_proxy_auth"),
        _ => None,
    }
}

// Launching offline with interrupted work must not strand the partial file
// until the next six-hour check. Always reauthenticate before opening it.
pub(super) async fn recover_manifest(app: &AppHandle, u: &Updates) {
    let mut failures = 0;
    let mut network = connectivity::subscribe();
    loop {
        let mut checked = u.checks.subscribe();
        {
            let s = u.lock();
            if !s.needs_manifest(|| download::has_partial(&cache_dir())) {
                return;
            }
        }
        let offline = connectivity::current().await == Status::Offline;
        tokio::select! {
            result = checked.changed() => {
                if result.is_err() { return; }
                continue;
            }
            _ = network.changed() => {
                if connectivity::current().await == Status::Offline { continue; }
            }
            _ = tokio::time::sleep(if offline { RESAMPLE } else { retry_delay(&mut failures) }) => {
                if offline && connectivity::current().await == Status::Offline { continue; }
            }
        }
        {
            let s = u.lock();
            if !s.needs_manifest(|| download::has_partial(&cache_dir())) {
                return;
            }
        }
        let _ = super::check(app).await;
    }
}

#[derive(Default)]
pub(super) struct Transfer {
    // Applies only to an explicit action on this network in this process.
    permit: Option<(u64, Status)>,
    retry: Option<(Instant, &'static str)>,
    failures: usize,
    sample: Option<(Instant, u64)>,
    rate: Option<u64>,
}

impl Transfer {
    pub fn resume(&mut self, generation: u64, cost: Option<Status>) {
        self.permit = cost
            .filter(|s| matches!(s, Status::Metered | Status::Unknown))
            .map(|s| (generation, s));
        self.reconnect();
    }

    fn reconnect(&mut self) {
        self.retry = None;
        self.failures = 0;
    }

    fn network_block(&mut self, generation: u64, cost: Status) -> Option<&'static str> {
        if self.permit != Some((generation, cost)) {
            self.permit = None;
        }
        match cost {
            Status::Offline => Some("download_offline"),
            Status::Unrestricted => None,
            _ if self.permit.is_some() => None,
            Status::Metered => Some("download_metered"),
            Status::Unknown => Some("download_network_unknown"),
        }
    }

    fn failed(&mut self, reason: &str, now: Instant) -> bool {
        let Some(public) = retry_reason(reason) else {
            return false;
        };
        self.retry = Some((now + retry_delay(&mut self.failures), public));
        true
    }

    fn wait(
        &mut self,
        generation: u64,
        cost: Status,
        now: Instant,
    ) -> Option<(&'static str, Duration)> {
        if let Some(reason) = self.network_block(generation, cost) {
            self.reconnect();
            return Some((reason, RESAMPLE));
        }
        let (deadline, reason) = self.retry?;
        if deadline <= now {
            self.retry = None;
            return None;
        }
        Some((reason, RESAMPLE.min(deadline - now)))
    }

    pub fn speed(&self) -> Option<u64> {
        self.rate
    }

    fn reset_rate(&mut self) {
        self.sample = None;
        self.rate = None;
    }

    // An initial offset or a server restarting a range at zero is a new
    // baseline. Otherwise publish at most one progress sample per second.
    fn progress(&mut self, bytes: u64, now: Instant) -> bool {
        if let Some((then, before)) = self.sample {
            if bytes >= before {
                let ms = now.saturating_duration_since(then).as_millis() as u64;
                if ms < 1000 || bytes == before {
                    return false;
                }
                let instant = ((bytes - before) * 1000 / ms).max(1);
                self.rate = Some(self.rate.map_or(instant, |old| (3 * old + instant) / 4));
            } else {
                self.rate = None;
            }
        }
        self.sample = Some((now, bytes));
        true
    }
}

impl State {
    fn needs_manifest(&self, partial: impl FnOnce() -> bool) -> bool {
        !self.stopped
            && self.target.is_none()
            && self.view.phase == "failed"
            && self.view.reason.as_deref().and_then(retry_reason).is_some()
            && (self.record.pending_download() || (self.view.auto_update && partial()))
    }

    pub fn can_retry_download(&self) -> bool {
        !self.ready
            && self.wants_download()
            && self.view.phase == "waiting"
            && matches!(
                self.view.reason.as_deref(),
                Some(
                    "download_metered"
                        | "download_offline"
                        | "download_network_unknown"
                        | "download_retry"
                        | "download_stalled"
                        | "update_proxy_unavailable"
                        | "update_proxy_auth"
                )
            )
    }

    fn transferring(&self, target: &Candidate) -> bool {
        self.target.as_ref() == Some(target) && self.wants_download()
    }

    fn wake_in(&self, max: Duration) -> Duration {
        self.expires().map_or(max, |d| {
            max.min(d.saturating_duration_since(Instant::now()))
        })
    }
}

fn expire(app: &AppHandle, u: &Updates) {
    if u.lock().expire_at(Instant::now()) {
        publish(app);
    }
}

// Drop the in-flight HTTP future (including its file handle) before
// resampling on route changes. Only the worker below can start a new one.
async fn attempt(
    app: &AppHandle,
    u: &Updates,
    target: &Candidate,
    network: &mut watch::Receiver<u64>,
    generation: u64,
) -> Option<Result<(), String>> {
    let dir = cache_dir();
    let receive = download::prepare(&dir, target, |bytes| {
        let mut s = u.lock();
        if !s.transferring(target) || *network.borrow() != generation {
            return false;
        }
        if s.transfer.progress(bytes, Instant::now())
            && (s.view.downloaded != bytes || s.view.phase != "downloading")
        {
            s.view.downloaded = bytes;
            drop(s);
            publish(app);
        }
        true
    });
    tokio::pin!(receive);
    let mut changes = network.clone();
    loop {
        expire(app, u);
        let delay = {
            let s = u.lock();
            if !s.transferring(target) {
                return Some(Err(CANCELLED.into()));
            }
            s.wake_in(ACTIVE_SAMPLE)
        };
        tokio::select! {
            biased;
            _ = changes.changed() => return None,
            result = &mut receive => return Some(result),
            _ = u.wake.notified() => {},
            _ = tokio::time::sleep(delay) => {
                expire(app, u);
                let cost = connectivity::current().await;
                if u.lock().transfer.network_block(generation, cost).is_some() {
                    return None;
                }
            }
        }
    }
}

async fn drive(app: &AppHandle, u: &Updates, target: &Candidate) -> Result<(), String> {
    let mut network = connectivity::subscribe();
    loop {
        expire(app, u);
        let generation = *network.borrow_and_update();
        let cost = connectivity::current().await;
        if *network.borrow() != generation {
            continue;
        }
        let (wait, changed) = {
            let mut s = u.lock();
            if !s.transferring(target) {
                return Err(CANCELLED.into());
            }
            let wait = s.transfer.wait(generation, cost, Instant::now());
            let (phase, reason) = match wait {
                Some((reason, _)) => ("waiting", Some(reason)),
                None => ("downloading", None),
            };
            let changed = s.view.phase != phase || s.view.reason.as_deref() != reason;
            s.phase(phase, reason);
            (wait.map(|(_, duration)| s.wake_in(duration)), changed)
        };
        if changed {
            publish(app);
        }
        if let Some(duration) = wait {
            tokio::select! {
                _ = network.changed() => u.lock().transfer.reconnect(),
                _ = u.wake.notified() => {},
                _ = tokio::time::sleep(duration) => {},
            }
            continue;
        }
        let result = attempt(app, u, target, &mut network, generation).await;
        let size = download::partial_size(&cache_dir(), target).unwrap_or(0);
        let mut s = u.lock();
        if !s.transferring(target) {
            return Err(CANCELLED.into());
        }
        s.transfer.reset_rate();
        if let Some(Ok(())) = result {
            return Ok(());
        }
        s.view.downloaded = size;
        if *network.borrow() != generation {
            s.transfer.reconnect();
        } else if let Some(Err(error)) = result {
            if !s.transfer.failed(&error, Instant::now()) {
                return Err(error);
            }
        }
    }
}

pub(super) async fn fetch(app: &AppHandle, u: &Updates, target: Candidate) {
    let result = drive(app, u, &target).await;
    {
        let mut s = u.lock();
        s.downloading = false;
        if s.target.as_ref() != Some(&target) {
            // No other writer is admitted until this worker returns.
            let _ = download::forget_partial(&cache_dir());
            let _ = download::forget_ready(&cache_dir());
            return;
        }
        if s.stopped {
            return;
        }
        s.expire_at(Instant::now());
        s.transfer = Transfer::default();
        if s.record.clear_download() && s.record.save(&state_dir()).is_err() {
            log::warn!("could not clear update download intent");
        }
        match result {
            Ok(()) => {
                s.ready = true;
                s.view.downloaded = target.size;
                let confirm =
                    s.manual.is_none() && !s.view.auto_update && s.view.manual_request.is_none();
                s.phase("ready", confirm.then_some("install_confirmation_required"));
            }
            Err(error) if error == CANCELLED => {
                s.view.downloaded = download::partial_size(&cache_dir(), &target).unwrap_or(0);
                s.phase("available", None);
            }
            Err(error) => {
                s.finish_manual(super::manual::ManualState::Failed, Some(&error));
                s.suppress_download = true;
                s.phase("failed", Some(&error));
            }
        }
    }
    publish(app);
}

#[cfg(test)]
mod tests;
