//! Authoritative state for one desktop instance. No window or model owns an
//! installation request, and persisted input is never an installation grant.
use super::download::Candidate;
use super::transfer::Transfer;
use crate::install_contract::{version_history::stable_version, BuildIdentity};
use serde::{Deserialize, Serialize};
use std::{
    path::Path,
    time::{Duration, Instant},
};

pub(super) const CHECK_INTERVAL: Duration = Duration::from_secs(6 * 3600);
const LOCK_INTERVAL: Duration = Duration::from_secs(5 * 60);
pub(super) const RETRY: Duration = Duration::from_secs(60);
pub(super) const MANUAL_LIMIT: Duration = Duration::from_secs(30 * 60);
const RECORD_LIMIT: usize = 1024 * 1024;

#[derive(Clone, Debug, Serialize, Deserialize, PartialEq, Eq)]
#[serde(rename_all = "camelCase")]
pub(crate) struct Event {
    pub kind: String,
    pub version: String,
    pub from_version: Option<String>,
    pub notes: String,
    pub url: Option<String>,
    pub reason: Option<String>,
}

impl Event {
    fn for_target(kind: &str, current: &str, target: &Candidate) -> Self {
        Self {
            kind: kind.into(),
            version: target.version.clone(),
            from_version: Some(current.into()),
            notes: target.notes.clone(),
            url: Some(target.url.clone()),
            reason: None,
        }
    }
}

pub(super) fn public_release(id: &BuildIdentity) -> bool {
    id.profile_id == "production"
        && id.build_mode == "formal"
        && id.distribution == "ordinary"
        && !id.dirty
        && id.schema_version == 1
        && stable_version(&id.product_version).is_some()
}

#[derive(Default, Clone, Debug, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub(super) struct Record {
    pub result: Option<Event>,
    pub attempted: Option<String>,
    pub last_checked_at: Option<String>,
    // A signed installer summary alone does not cover intervening releases.
    // Older journals and incomplete lookups are eligible for a range lookup.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    notes_for_build: Option<String>,
    // Allows resuming bytes only. No permission to restart or use a metered link.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    requested_download: Option<DownloadId>,
}

#[derive(Deserialize)]
#[serde(rename_all = "camelCase", deny_unknown_fields)]
pub(super) struct InstalledNotes {
    from_version: String,
    version: String,
    build_id: String,
    notes: String,
    complete: bool,
}

#[derive(Clone, Debug, Serialize, Deserialize, PartialEq, Eq)]
struct DownloadId {
    version: String,
    build: String,
    sha256: String,
}

impl From<&Candidate> for DownloadId {
    fn from(t: &Candidate) -> Self {
        Self {
            version: t.version.clone(),
            build: t.build_id.clone(),
            sha256: t.sha256.clone(),
        }
    }
}

impl Record {
    pub fn request_download(&mut self, candidate: &Candidate) {
        self.requested_download = Some(candidate.into());
    }

    pub fn requested(&self, candidate: &Candidate) -> bool {
        self.requested_download.as_ref().is_some_and(|id| {
            id.version == candidate.version
                && id.build == candidate.build_id
                && id.sha256 == candidate.sha256
        })
    }

    pub fn clear_download(&mut self) -> bool {
        self.requested_download.take().is_some()
    }

    pub fn pending_download(&self) -> bool {
        self.requested_download.is_some()
    }
    pub fn load(dir: &Path) -> Result<Self, String> {
        use std::io::Read;
        match std::fs::File::open(dir.join("status.json")) {
            Ok(f) => {
                let mut data = Vec::new();
                f.take((RECORD_LIMIT + 1) as u64)
                    .read_to_end(&mut data)
                    .map_err(|_| "update_state_error")?;
                if data.len() > RECORD_LIMIT {
                    return Err("update_state_error".into());
                }
                let record: Self =
                    serde_json::from_slice(&data).map_err(|_| "update_state_error")?;
                if record
                    .attempted
                    .as_ref()
                    .is_some_and(|v| stable_version(v).is_none())
                    || record.result.as_ref().is_some_and(|r| {
                        !matches!(r.kind.as_str(), "installed" | "failed")
                            || stable_version(&r.version).is_none()
                            || r.url
                                .as_ref()
                                .is_some_and(|url| url != &release_url(&r.version))
                    })
                {
                    return Err("update_state_error".into());
                }
                Ok(record)
            }
            Err(e) if e.kind() == std::io::ErrorKind::NotFound => Ok(Self::default()),
            Err(_) => Err("update_state_error".into()),
        }
    }

    pub fn save(&self, dir: &Path) -> Result<(), String> {
        use std::io::Write;
        let data = serde_json::to_vec(self).map_err(|_| "update_state_error")?;
        if data.len() > RECORD_LIMIT {
            return Err("update_state_error".into());
        }
        let write = || -> std::io::Result<()> {
            std::fs::create_dir_all(dir)?;
            let temp = dir.join(format!(".status-{:016x}.tmp", rand::random::<u64>()));
            let mut file = std::fs::OpenOptions::new()
                .write(true)
                .create_new(true)
                .open(&temp)?;
            let result = (|| -> std::io::Result<()> {
                file.write_all(&data)?;
                file.sync_all()?;
                drop(file);
                std::fs::rename(&temp, dir.join("status.json"))
            })();
            if result.is_err() {
                let _ = std::fs::remove_file(temp);
            }
            result
        };
        write().map_err(|_| "update_state_error".to_owned())
    }

    pub fn blocks(&self, v: &str) -> bool {
        self.attempted.as_deref() == Some(v)
            || self
                .result
                .as_ref()
                .is_some_and(|e| e.kind == "failed" && e.version == v)
    }
    pub fn fail(&mut self, current: &str, target: &str, reason: &str) {
        self.attempted = None;
        self.notes_for_build = None;
        self.result = Some(Event {
            kind: "failed".into(),
            version: target.into(),
            from_version: Some(current.into()),
            notes: String::new(),
            url: Some(release_url(target)),
            reason: Some(reason.into()),
        });
    }

    /// A retry or external installation may have succeeded after a recorded
    /// failure. Preserve outcomes of later attempts made from this version.
    pub fn needs_confirmation(&self, current: &str) -> bool {
        !self.result.as_ref().is_some_and(|event| {
            event.from_version.as_deref() == Some(current)
                || (event.kind == "installed" && event.version == current)
        })
    }

    /// Called only after the active installation and expected services agree.
    /// A same-version repair can retain the previous upgrade history.
    pub fn installed(&mut self, id: &BuildIdentity, previous: &BuildIdentity, notes: &str) {
        let current = &id.product_version;
        if !public_release(previous)
            || stable_version(&previous.product_version) >= stable_version(current)
        {
            return;
        }
        if !self.needs_confirmation(current) {
            return;
        }
        self.attempted = None;
        self.notes_for_build = None;
        self.result = Some(Event {
            kind: "installed".into(),
            version: current.clone(),
            from_version: Some(previous.product_version.clone()),
            notes: notes.to_owned(),
            url: Some(release_url(current)),
            reason: None,
        });
    }
}

fn release_url(v: &str) -> String {
    format!("https://github.com/A1m233/agent-friend/releases/tag/v{v}")
}

#[derive(Clone, Debug, Default, Serialize)]
#[serde(rename_all = "camelCase")]
pub(crate) struct AppUpdateSnapshot {
    pub revision: u64,
    pub supported: bool,
    pub current_version: Option<String>,
    pub target_version: Option<String>,
    pub size: Option<u64>,
    pub downloaded: u64,
    pub notes: String,
    pub url: Option<String>,
    pub phase: String,
    pub reason: Option<String>,
    pub last_checked_at: Option<String>,
    pub auto_update: bool,
    pub notify: bool,
    pub manual_pending: bool,
    pub last_result: Option<Event>,
    pub events: Vec<Event>,
}

#[derive(Clone, Debug, PartialEq, Eq)]
pub(super) enum Trigger {
    Startup,
    Locked(u64),
    Manual(Option<String>),
}

#[derive(Default, Debug)]
pub(super) struct Session {
    locked_since: Option<Instant>,
    pub epoch: u64,
}
impl Session {
    pub fn observe(&mut self, locked: Option<bool>, now: Instant) {
        if locked == Some(true) && self.locked_since.is_some() {
            return;
        }
        self.locked_since = if locked == Some(true) {
            Some(now)
        } else {
            None
        };
        self.epoch = self.epoch.wrapping_add(1);
    }
    pub fn remaining(&self, now: Instant) -> Option<Duration> {
        self.locked_since
            .map(|since| LOCK_INTERVAL.saturating_sub(now.saturating_duration_since(since)))
    }
}

pub(super) struct State {
    pub view: AppUpdateSnapshot,
    pub record: Record,
    pub identity: Option<BuildIdentity>,
    pub target: Option<Candidate>,
    pub ready: bool,
    pub session: Session,
    pub retry_at: Option<Instant>,
    pub manual: Option<Trigger>,
    pub manual_deadline: Option<Instant>,
    pub transfer: Transfer,
    pub downloading: bool,
    pub checking: bool,
    pub preparing: bool,
    pub stopped: bool,
    pub activated: bool,
    pub suppress_download: bool,
    pub disabling: bool,
}
impl Default for State {
    fn default() -> Self {
        Self {
            view: AppUpdateSnapshot {
                phase: "unsupported".into(),
                reason: Some("not_supported".into()),
                notify: true,
                ..Default::default()
            },
            record: Record::default(),
            identity: None,
            target: None,
            ready: false,
            session: Session::default(),
            retry_at: None,
            manual: None,
            manual_deadline: None,
            transfer: Transfer::default(),
            downloading: false,
            checking: false,
            preparing: false,
            stopped: false,
            activated: false,
            suppress_download: false,
            disabling: false,
        }
    }
}

impl State {
    pub fn needs_installed_notes(&self) -> bool {
        let (Some(id), Some(event)) = (&self.identity, &self.record.result) else {
            return false;
        };
        self.view.supported
            && !self.stopped
            && !self.preparing
            && public_release(id)
            && event.kind == "installed"
            && event.version == self.current()
            && event.version == id.product_version
            && event
                .from_version
                .as_deref()
                .and_then(stable_version)
                .zip(stable_version(&event.version))
                .is_some_and(|(from, to)| from < to)
            && (event.notes.trim().is_empty()
                || self.record.notes_for_build.as_ref() != Some(&id.build_id))
    }

    /// A lookup can finish after another check, a failed upgrade, or shutdown.
    /// Amend only the matching result, never re-confirm an installation.
    pub fn apply_installed_notes(
        &mut self,
        reply: InstalledNotes,
        dir: &Path,
    ) -> Result<bool, String> {
        if !self.needs_installed_notes()
            || reply.notes.trim().is_empty()
            || reply.notes.contains('\0')
            || reply.notes.chars().count() > 2048
        {
            return Ok(false);
        }
        let mut next = self.record.clone();
        let (Some(id), Some(event)) = (&self.identity, &mut next.result) else {
            return Ok(false);
        };
        if reply.build_id != id.build_id
            || reply.version != event.version
            || event.from_version.as_ref() != Some(&reply.from_version)
            || (!reply.complete && !event.notes.trim().is_empty())
        {
            return Ok(false);
        }
        let changed = event.notes != reply.notes;
        event.notes = reply.notes;
        next.notes_for_build = reply.complete.then_some(reply.build_id);
        next.save(dir)?;
        self.record = next;
        Ok(changed)
    }

    pub fn clear_manual(&mut self) {
        self.manual = None;
        self.manual_deadline = None;
    }

    pub(super) fn source_matches(&self, handle: &str) -> bool {
        matches!(&self.manual, Some(Trigger::Manual(Some(id))) if id == handle)
    }

    pub fn confirm_source(&mut self, handle: &str, deadline: Instant) -> bool {
        if !self.source_matches(handle) || self.stopped {
            return false;
        }
        let deadline = self
            .manual_deadline
            .map_or(deadline, |prior| prior.min(deadline));
        self.manual_deadline = Some(deadline);
        deadline > Instant::now()
    }

    pub fn expire_source(&mut self, handle: &str) -> bool {
        if !self.source_matches(handle) || self.stopped {
            return false;
        }
        self.clear_manual();
        if self.ready && !self.preparing {
            self.phase("ready", Some("install_confirmation_required"));
        }
        true
    }

    pub fn expire_at(&mut self, now: Instant) -> bool {
        if self.manual_deadline.is_some_and(|deadline| now >= deadline) {
            self.clear_manual();
            if self.ready && !self.preparing {
                self.phase("ready", Some("install_confirmation_required"));
            }
            return true;
        }
        false
    }

    pub fn current(&self) -> &str {
        self.view.current_version.as_deref().unwrap_or_default()
    }
    pub fn phase(&mut self, phase: &str, reason: Option<&str>) {
        self.view.phase = phase.into();
        self.view.reason = reason.map(str::to_owned);
    }
    pub fn set_target(&mut self, new: Option<Candidate>, cached: bool) {
        if self.target != new {
            // Cancel callbacks even if a later refresh restores the original
            // package. The uninterrupted lock interval itself is still valid.
            self.session.epoch = self.session.epoch.wrapping_add(1);
            self.view.downloaded = 0;
            self.ready = false;
            self.retry_at = None;
            self.clear_manual();
            self.transfer = Transfer::default();
            self.target = new;
        }
        self.suppress_download = false;
        if cached {
            if let Some(target) = self.target.as_ref() {
                self.ready = true;
                self.view.downloaded = target.size;
            }
        }
        if let Some(target) = self.target.as_ref() {
            if self.record.blocks(&target.version) {
                self.ready = false;
                self.view.downloaded = 0;
                self.phase("failed", Some("installation_failed"));
            } else if self.ready {
                self.phase(
                    "ready",
                    (!self.view.auto_update && self.manual.is_none())
                        .then_some("install_confirmation_required"),
                );
            } else {
                self.phase("available", None);
            }
        } else {
            self.phase("idle", None);
        }
    }
    pub fn publish(&mut self) -> AppUpdateSnapshot {
        let view = &mut self.view;
        view.revision += 1;
        view.target_version = self.target.as_ref().map(|t| t.version.clone());
        view.size = self.target.as_ref().map(|t| t.size);
        view.notes = self
            .target
            .as_ref()
            .map(|t| t.notes.clone())
            .unwrap_or_default();
        view.url = self.target.as_ref().map(|t| t.url.clone());
        view.manual_pending = self.manual.is_some();
        view.last_checked_at = self.record.last_checked_at.clone();
        view.last_result = self.record.result.clone();
        view.events.clear();
        if let Some(result) = &view.last_result {
            let valid = match result.kind.as_str() {
                "installed" => view.current_version.as_ref() == Some(&result.version),
                "failed" => {
                    result.from_version == view.current_version
                        && view
                            .target_version
                            .as_ref()
                            .map_or(true, |v| v == &result.version)
                }
                _ => false,
            };
            if valid {
                view.events.push(result.clone());
            }
        }
        if let (Some(current), Some(t)) = (&view.current_version, &self.target) {
            if !self.record.blocks(&t.version) {
                view.events.push(Event::for_target("available", current, t));
            }
        }
        view.clone()
    }
    pub fn wants_download(&self) -> bool {
        !self.stopped
            && !self.ready
            && self.target.as_ref().is_some_and(|t| {
                !self.suppress_download
                    && (self.manual.is_some()
                        || self.record.requested(t)
                        || self.view.auto_update && !self.record.blocks(&t.version))
            })
    }
    pub fn wait_time(&self, now: Instant) -> Option<Duration> {
        let t = self.target.as_ref()?;
        if self.stopped
            || self.disabling
            || !self.view.auto_update
            || !self.ready
            || self.record.blocks(&t.version)
        {
            return None;
        }
        let remaining = self.session.remaining(now)?;
        Some(
            remaining.max(
                self.retry_at
                    .map(|at| at.saturating_duration_since(now))
                    .unwrap_or_default(),
            ),
        )
    }
    pub fn still_valid(&self, target: &Candidate, trigger: &Trigger) -> bool {
        self.still_valid_at(target, trigger, Instant::now())
    }
    fn still_valid_at(&self, target: &Candidate, trigger: &Trigger, now: Instant) -> bool {
        if self.stopped || self.target.as_ref() != Some(target) || !self.ready {
            return false;
        }
        match trigger {
            Trigger::Manual(_) => {
                self.manual.as_ref() == Some(trigger)
                    && self.manual_deadline.is_some_and(|deadline| now < deadline)
            }
            Trigger::Startup => {
                !self.activated && self.view.auto_update && !self.record.blocks(&target.version)
            }
            Trigger::Locked(epoch) => {
                self.manual.is_none()
                    && *epoch == self.session.epoch
                    && self.wait_time(now) == Some(Duration::ZERO)
            }
        }
    }
}

#[cfg(test)]
mod tests;
