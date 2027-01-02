use super::super::download::fixture;
use super::super::{connectivity::Status, UpdateRequest};
use super::*;
use std::{fs, path::PathBuf};

struct Journal(PathBuf);

impl Journal {
    fn new() -> Self {
        let dir =
            std::env::temp_dir().join(format!("af-update-record-{:032x}", rand::random::<u128>()));
        fs::create_dir(&dir).unwrap();
        Self(dir)
    }
}

impl Drop for Journal {
    fn drop(&mut self) {
        let _ = fs::remove_file(self.0.join("status.json"));
        let _ = fs::remove_dir(&self.0);
    }
}

fn identity(version: &str) -> BuildIdentity {
    BuildIdentity {
        schema_version: 1,
        product_version: version.into(),
        build_id: format!("release-{version}"),
        source_commit: "a".repeat(40),
        source_tree_sha256: "b".repeat(64),
        dirty: false,
        build_mode: "formal".into(),
        distribution: "ordinary".into(),
        profile_id: "production".into(),
    }
}

fn desktop() -> State {
    let mut state = State::default();
    state.view.supported = true;
    state.view.current_version = Some("0.4.7".into());
    state.phase("idle", None);
    state
}

fn seconds(n: u64) -> Duration {
    Duration::from_secs(n)
}

#[test]
fn conversation_restart_deadline_can_only_shrink_and_does_not_limit_automatic_install() {
    let target = fixture();
    let mut s = desktop();
    s.set_target(Some(target.clone()), true);
    let request = Manual::new(&target.version, Some("turn".into()), Instant::now());
    let source = Trigger::Manual(request.key.clone());
    s.manual = Some(request);
    s.view.auto_update = true;
    let start = Instant::now();
    s.session.observe(Some(true), start);
    let end = start + MANUAL_LIMIT;
    assert!(!s.still_valid_at(&target, &source, start));
    assert!(!s.confirm_source("other", end));
    assert!(s.confirm_source("turn", end));
    assert!(s.confirm_source("turn", end + seconds(45)));
    assert!(!s.source_matches("other"));
    assert!(s.still_valid_at(&target, &source, end - Duration::from_millis(1)));
    assert!(!s.still_valid_at(&target, &source, end));
    assert!(s.expire_at(end));
    assert!(!s.confirm_source("turn", end + seconds(60)));
    assert!(!s.publish().manual_pending);
    assert!(s.still_valid_at(&target, &Trigger::Locked(s.session.epoch), end));
}

#[test]
fn interrupted_download_can_resume_after_restart_but_never_restores_a_grant() {
    let dir = Journal::new();
    let target = fixture();
    let mut s = desktop();
    s.set_target(Some(target.clone()), false);
    let click = Instant::now();
    s.accept_request(
        &target,
        UpdateRequest::Settings(click),
        1,
        Some(Status::Unrestricted),
        &dir.0,
    )
    .unwrap();
    let initial = Trigger::Manual(s.manual.as_ref().unwrap().key.clone());
    assert_eq!(s.expires(), Some(click + MANUAL_LIMIT));
    s.phase("waiting", Some("download_stalled"));
    s.accept_request(
        &target,
        UpdateRequest::Retry,
        1,
        Some(Status::Unrestricted),
        &dir.0,
    )
    .unwrap();
    assert_eq!(s.expires(), Some(click + MANUAL_LIMIT));
    assert!(s.expire_at(click + MANUAL_LIMIT));
    s.phase("waiting", Some("download_metered"));
    s.accept_request(
        &target,
        UpdateRequest::Retry,
        2,
        Some(Status::Metered),
        &dir.0,
    )
    .unwrap();
    assert!(s.manual.is_none() && s.expires().is_none());
    assert!(s.wants_download());

    let mut resumed = desktop();
    resumed.record = Record::load(&dir.0).unwrap();
    assert!(!resumed.wants_download());
    resumed.set_target(Some(target.clone()), false);
    assert!(resumed.wants_download());
    assert!(resumed.manual.is_none() && resumed.expires().is_none());
    resumed.set_target(Some(target.clone()), true);
    assert_eq!(
        resumed.view.reason.as_deref(),
        Some("install_confirmation_required")
    );
    assert!(!resumed.still_valid(&target, &initial));
    assert!(!resumed.still_valid(&target, &Trigger::Startup));
    let mut other = target;
    other.sha256.push('0');
    resumed.set_target(Some(other.clone()), false);
    assert!(resumed
        .accept_request(&fixture(), UpdateRequest::Settings(click), 3, None, &dir.0)
        .is_err());
    assert!(resumed.manual.is_none());
    assert!(!resumed.wants_download());
    assert!(resumed.record.clear_download());
    resumed.record.save(&dir.0).unwrap();
    assert!(Record::load(&dir.0).unwrap().requested_download.is_none());
}

#[test]
fn only_clean_stable_production_builds_are_eligible() {
    let release = identity("0.4.7");
    assert!(public_release(&release));
    for id in [
        identity("0.04.7"),
        identity("0.4.7-beta.1"),
        BuildIdentity {
            schema_version: 2,
            ..release.clone()
        },
        BuildIdentity {
            dirty: true,
            ..release.clone()
        },
        BuildIdentity {
            build_mode: "local-test".into(),
            ..release.clone()
        },
        BuildIdentity {
            distribution: "preview".into(),
            ..release.clone()
        },
        BuildIdentity {
            profile_id: "development".into(),
            ..release
        },
    ] {
        assert!(!public_release(&id), "{id:?}");
    }
}

#[test]
fn cached_package_waits_for_five_continuous_locked_minutes_then_retries_after_sixty_seconds() {
    let start = Instant::now();
    let mut state = desktop();
    state.view.auto_update = true;
    state.set_target(Some(fixture()), true);
    assert_eq!(state.wait_time(start), None);
    state.session.observe(Some(true), start);
    let epoch = state.session.epoch;
    state.session.observe(Some(true), start + seconds(270));
    assert_eq!(state.session.epoch, epoch);
    assert_eq!(state.wait_time(start + seconds(299)), Some(seconds(1)));
    assert_eq!(state.wait_time(start + seconds(300)), Some(Duration::ZERO));

    // A failed preflight finishes seven seconds after the first deadline.
    let finished = start + seconds(307);
    state.retry_at = Some(finished + RETRY);
    assert_eq!(state.wait_time(finished), Some(seconds(60)));
    assert_eq!(state.wait_time(finished + seconds(59)), Some(seconds(1)));
    assert_eq!(
        state.wait_time(finished + seconds(60)),
        Some(Duration::ZERO)
    );
    state.session.observe(Some(false), finished + seconds(61));
    assert_eq!(state.wait_time(finished + seconds(120)), None);
}

#[test]
fn locking_first_counts_only_the_remaining_delay_once_the_package_is_ready() {
    for elapsed in [120, 300, 400] {
        let start = Instant::now();
        let now = start + seconds(elapsed);
        let mut state = desktop();
        state.view.auto_update = true;
        state.session.observe(Some(true), start);
        assert_eq!(state.wait_time(now), None);
        let target = fixture();
        state.set_target(Some(target.clone()), false);
        assert!(state.wants_download());
        assert_eq!(state.wait_time(now), None);
        state.set_target(Some(target), true);
        assert!(!state.wants_download());
        assert_eq!(
            state.wait_time(now),
            Some(seconds(300_u64.saturating_sub(elapsed)))
        );
        state.view.auto_update = false;
        assert_eq!(state.wait_time(now), None);
    }
}

#[test]
fn unlock_or_loss_of_session_evidence_cancels_wait_and_restarts_the_clock() {
    let start = Instant::now();
    for transition in [Some(false), None] {
        let mut state = desktop();
        state.view.auto_update = true;
        let target = fixture();
        state.set_target(Some(target.clone()), true);
        state.session.observe(Some(true), start);
        let epoch = state.session.epoch;
        state.session.observe(transition, start + seconds(299));
        assert_ne!(state.session.epoch, epoch);
        let resumed = start + seconds(3600);
        assert_eq!(state.wait_time(resumed), None);
        state.session.observe(Some(true), resumed);
        assert_eq!(state.wait_time(resumed), Some(seconds(300)));
        assert_eq!(
            state.wait_time(resumed + seconds(300)),
            Some(Duration::ZERO)
        );
        let deadline = resumed + seconds(300);
        assert!(!state.still_valid_at(&target, &Trigger::Locked(epoch), deadline));
        assert!(state.still_valid_at(&target, &Trigger::Locked(state.session.epoch), deadline));
    }
}

#[test]
fn replacing_then_restoring_a_package_invalidates_the_old_callback_but_keeps_lock_time() {
    let start = Instant::now();
    let deadline = start + seconds(300);
    let mut state = desktop();
    state.view.auto_update = true;
    let target = fixture();
    state.set_target(Some(target.clone()), true);
    state.session.observe(Some(true), start);
    let original = Trigger::Locked(state.session.epoch);
    assert!(!state.still_valid_at(&target, &original, deadline - seconds(1)));
    state.set_target(Some(target.clone()), false);
    assert!(state.still_valid_at(&target, &original, deadline));
    state.set_target(None, false);
    state.set_target(Some(target.clone()), true);
    assert!(!state.still_valid_at(&target, &original, deadline));
    let current = Trigger::Locked(state.session.epoch);
    assert!(state.still_valid_at(&target, &current, deadline));
    state.manual = Some(Manual::new(&target.version, None, start));
    assert!(!state.still_valid_at(&target, &current, deadline));
    state.manual = None;
    state.view.auto_update = false;
    assert!(!state.still_valid_at(&target, &current, deadline));
    state.view.auto_update = true;
    state.stopped = true;
    assert!(!state.still_valid_at(&target, &current, deadline));
}

#[test]
fn startup_permission_expires_as_soon_as_normal_service_begins() {
    let mut state = desktop();
    let target = fixture();
    state.set_target(Some(target.clone()), true);
    assert!(!state.still_valid(&target, &Trigger::Startup));
    state.view.auto_update = true;
    assert!(state.still_valid(&target, &Trigger::Startup));
    state.activated = true;
    assert!(!state.still_valid(&target, &Trigger::Startup));
}

#[test]
fn a_manual_request_binds_to_its_source_and_the_exact_package_without_enabling_auto_update() {
    let mut state = desktop();
    let target = fixture();
    state.set_target(Some(target.clone()), false);
    assert!(!state.wants_download());
    let request = Manual::new(&target.version, Some("operation-1".into()), Instant::now());
    let key = request.key.clone();
    let manual = Trigger::Manual(key.clone());
    state.manual = Some(request);
    assert!(state.wants_download());
    assert!(!state.still_valid(&target, &manual));
    state.set_target(Some(target.clone()), true);
    assert!(!state.still_valid(&target, &manual));
    assert!(state.confirm_source("operation-1", Instant::now() + MANUAL_LIMIT));
    assert!(state.still_valid(&target, &manual));
    assert!(!state.still_valid(
        &target,
        &Trigger::Manual(ManualKey {
            source: None,
            ..key.clone()
        })
    ));
    assert!(!state.still_valid(
        &target,
        &Trigger::Manual(ManualKey {
            source: Some("operation-2".into()),
            ..key
        })
    ));
    let pending = state.publish();
    assert!(pending.manual_pending);
    assert!(!pending.auto_update);
    assert_eq!(pending.downloaded, target.size);

    let mut replacement = target.clone();
    replacement.build_id.push_str("-replacement");
    state.retry_at = Some(Instant::now() + RETRY);
    state.set_target(Some(replacement.clone()), false);
    let changed = state.publish();
    assert!(!changed.manual_pending);
    assert_eq!(
        changed.manual_request.unwrap().state,
        ManualState::Superseded
    );
    assert_eq!(changed.downloaded, 0);
    assert!(state.retry_at.is_none());
    state.set_target(Some(replacement.clone()), true);
    assert!(!state.still_valid(&replacement, &manual));
    state.manual = Some(Manual::new(
        &replacement.version,
        Some("operation-1".into()),
        Instant::now(),
    ));
    assert!(!state.still_valid(&target, &manual));
    state.stopped = true;
    assert!(!state.still_valid(&replacement, &manual));
}

#[test]
fn repeated_checks_refresh_one_available_fact_and_withdraw_it_when_the_target_disappears() {
    let mut state = desktop();
    let first = state.publish();
    assert!(first.events.is_empty());
    assert!(first.notify);
    assert!(!first.auto_update);
    let target = fixture();
    state.set_target(Some(target.clone()), false);
    let discovery = state.publish();
    assert_eq!(
        discovery.events,
        vec![Event {
            kind: "available".into(),
            version: target.version.clone(),
            from_version: first.current_version,
            notes: target.notes.clone(),
            url: Some(target.url.clone()),
            reason: None,
        }]
    );
    state.set_target(Some(target), true);
    state.phase("waiting", Some("busy"));
    let waiting = state.publish();
    assert!(waiting.revision > discovery.revision);
    assert_eq!(waiting.events, discovery.events);
    state.set_target(None, false);
    let withdrawn = state.publish();
    assert!(withdrawn.events.is_empty());
    assert!(withdrawn.notes.is_empty());
    assert_eq!(withdrawn.url, None);
    assert_eq!(withdrawn.size, None);
    assert_eq!(withdrawn.target_version, None);
}

#[test]
fn repeated_failures_survive_restarts_and_block_only_automatic_retries_of_that_version() {
    let journal = Journal::new();
    let dir = &journal.0;
    let target = fixture();
    let mut record = Record::load(dir).unwrap();
    assert!(record.result.is_none());
    record.last_checked_at = Some("2026-12-26T12:30:00Z".into());
    for reason in ["installer_failed", "recovery_required"] {
        record.attempted = Some(target.version.clone());
        record.save(dir).unwrap();
        record = Record::load(dir).unwrap();
        assert!(record.blocks(&target.version));
        record.fail("0.4.7", &target.version, reason);
        record.save(dir).unwrap();
        record = Record::load(dir).unwrap();
        assert_eq!(record.attempted, None);
        assert!(record.blocks(&target.version));
        assert!(!record.blocks("0.4.9"));
        assert_eq!(
            record.result.as_ref().unwrap().reason.as_deref(),
            Some(reason)
        );
    }
    let mut state = desktop();
    state.record = record;
    state.view.auto_update = true;
    state.set_target(Some(target.clone()), false);
    assert!(!state.wants_download());
    let failed = state.publish();
    assert_eq!(failed.phase, "failed");
    assert_eq!(
        failed.last_checked_at.as_deref(),
        Some("2026-12-26T12:30:00Z")
    );
    assert_eq!(failed.events.len(), 1);
    assert_eq!(failed.events[0].kind, "failed");
    let request = Manual::new(&target.version, None, Instant::now());
    let manual = Trigger::Manual(request.key.clone());
    state.manual = Some(request);
    assert!(state.wants_download());
    state.set_target(Some(target.clone()), true);
    // The same cached file could be the cause of the previous failure.
    assert!(state.wants_download());
    assert!(!state.still_valid(&target, &manual));
    state.ready = true; // prepare has verified the cached bytes again
    assert!(state.still_valid(&target, &manual));
    state.manual = None;
    assert!(!state.still_valid(&target, &Trigger::Startup));
    let start = Instant::now();
    state.session.observe(Some(true), start);
    assert_eq!(state.wait_time(start + seconds(300)), None);
    let mut next = target;
    next.version = "0.4.9".into();
    state.set_target(Some(next), false);
    assert!(state.wants_download());
    let superseded = state.publish();
    assert_eq!(superseded.events.len(), 1);
    assert_eq!(superseded.events[0].kind, "available");
    assert_eq!(superseded.events[0].version, "0.4.9");
}

#[test]
fn full_length_chinese_notes_round_trip_and_oversized_state_is_never_truncated() {
    let journal = Journal::new();
    let dir = &journal.0;
    let mut record = Record::default();
    record.installed(&identity("0.4.8"), &identity("0.4.7"), &"新".repeat(48_000));
    record.save(dir).unwrap();
    let persisted = Record::load(dir).unwrap();
    assert_eq!(persisted.result, record.result);
    record.result.as_mut().unwrap().notes = "x".repeat(1024 * 1024);
    assert_eq!(record.save(dir).unwrap_err(), "update_state_error");
    assert_eq!(Record::load(dir).unwrap().result, persisted.result);

    // A valid JSON prefix followed by excess whitespace must also fail.
    let mut bytes = b"{}".to_vec();
    bytes.resize(1024 * 1024 + 1, b' ');
    fs::write(dir.join("status.json"), bytes).unwrap();
    assert_eq!(Record::load(dir).unwrap_err(), "update_state_error");
}

#[test]
fn invalid_records_never_supply_installation_facts() {
    let journal = Journal::new();
    let dir = &journal.0;
    let path = dir.join("status.json");
    for data in [
        "{",
        r#"{"attempted":"0.4.8-preview"}"#,
        r#"{"result":{"kind":"available","version":"0.4.8","notes":""}}"#,
        r#"{"result":{"kind":"installed","version":"0.4.8","notes":"","url":"https://example.org/"}}"#,
    ] {
        fs::write(&path, data).unwrap();
        assert_eq!(Record::load(dir).unwrap_err(), "update_state_error");
    }
}

#[test]
fn only_real_upgrades_replace_failure_with_success_and_repair_retains_the_original_history() {
    let mut state = desktop();
    let previous = identity("0.4.7");
    let current = identity("0.4.10");
    let mut repaired = current.clone();
    repaired.build_id.push_str("-repair");
    state.view.current_version = Some(current.product_version.clone());
    assert!(state.publish().events.is_empty());
    let mut local = previous.clone();
    local.dirty = true;
    for unrelated in [&local, &current, &identity("0.5.0")] {
        state.record.installed(&repaired, unrelated, "ignored");
        assert!(state.record.result.is_none());
    }
    state.record.fail("0.4.7", "0.4.10", "installer_failed");
    state.record.attempted = Some("0.4.10".into());
    assert!(state.record.needs_confirmation("0.4.10"));
    assert!(!state.record.needs_confirmation("0.4.7"));
    state.record.installed(&current, &previous, "New features");
    assert!(!state.record.blocks("0.4.10"));
    assert!(!state.record.needs_confirmation("0.4.10"));
    let installed = state.publish();
    assert_eq!(installed.events.len(), 1);
    let event = &installed.events[0];
    assert_eq!(event.kind, "installed");
    assert_eq!(event.from_version.as_deref(), Some("0.4.7"));
    assert_eq!(event.version, "0.4.10");
    assert_eq!(event.notes, "New features");
    state.record.installed(&repaired, &previous, "Repair");
    assert_eq!(state.publish().events, installed.events);
    state.view.current_version = Some("0.5.0".into());
    assert!(state.publish().events.is_empty());
}

fn upgrade_with_missing_notes() -> State {
    let mut s = desktop();
    s.identity = Some(identity("0.5.0"));
    s.view.current_version = Some("0.5.0".into());
    // The existing 0.5.0 journal after installing the public exe directly.
    s.record = serde_json::from_value(serde_json::json!({
        "result": {"kind":"installed", "version":"0.5.0", "fromVersion":"0.4.7",
                   "notes":"", "url":release_url("0.5.0"), "reason":null},
        "attempted":null, "lastCheckedAt":"2026-12-27T15:28:33.051616+00:00"
    }))
    .unwrap();
    s
}

fn fetched_notes() -> InstalledNotes {
    serde_json::from_value(serde_json::json!({
        "fromVersion":"0.4.7", "version":"0.5.0", "buildId":"release-0.5.0",
        "notes":"可以直接在设置里更新。", "complete":true
    }))
    .unwrap()
}

#[test]
fn installed_notes_repair_existing_journal_and_survive_restart_without_a_new_event() {
    let journal = Journal::new();
    let mut s = upgrade_with_missing_notes();
    let before = s.publish();
    assert!(before.last_result.unwrap().notes.is_empty());
    assert!(s.needs_installed_notes());
    assert!(s
        .apply_installed_notes(fetched_notes(), &journal.0)
        .unwrap());

    let mut restarted = upgrade_with_missing_notes();
    restarted.record = Record::load(&journal.0).unwrap();
    assert!(!restarted.needs_installed_notes());
    let after = restarted.publish();
    let mut expected = before.events;
    expected[0].notes = fetched_notes().notes;
    assert_eq!(after.events, expected);
    assert_eq!(after.last_result.as_ref(), expected.first());
    assert_eq!(after.last_checked_at, before.last_checked_at);
    assert!(after.target_version.is_none());
    assert!(!restarted.wants_download());
}

#[test]
fn a_cached_target_summary_is_preserved_until_the_whole_range_is_known() {
    let journal = Journal::new();
    let mut s = upgrade_with_missing_notes();
    let event = s.record.result.as_mut().unwrap();
    event.from_version = Some("0.4.6".into());
    event.notes = "目标版摘要".into();
    let mut candidate = fixture();
    candidate.version = "0.5.1".into();
    s.record.request_download(&candidate);
    let mut notes = fetched_notes();
    notes.from_version = "0.4.6".into();
    notes.complete = false;
    assert!(!s.apply_installed_notes(notes, &journal.0).unwrap());
    assert_eq!(s.record.result.as_ref().unwrap().notes, "目标版摘要");
    let mut full = fetched_notes();
    full.from_version = "0.4.6".into();
    full.notes = "0.5.0 · 目标版摘要\n\n0.4.7 · 中间版摘要".into();
    assert!(s.apply_installed_notes(full, &journal.0).unwrap());
    let stored = Record::load(&journal.0).unwrap();
    assert!(stored.requested(&candidate));
    assert!(stored.result.unwrap().notes.contains("中间版摘要"));
}

#[test]
fn no_notes_query_without_a_confirmed_supported_upgrade() {
    let mut s = upgrade_with_missing_notes();
    s.view.supported = false;
    assert!(!s.needs_installed_notes());
    s.view.supported = true;
    s.preparing = true;
    assert!(!s.needs_installed_notes());
    s.preparing = false;
    for previous in [None, Some("invalid"), Some("0.5.0"), Some("0.5.1")] {
        s.record.result.as_mut().unwrap().from_version = previous.map(str::to_owned);
        assert!(!s.needs_installed_notes());
    }
    s.record.result = None;
    assert!(!s.needs_installed_notes());
}

#[test]
fn late_or_mismatched_notes_cannot_replace_current_facts() {
    let journal = Journal::new();
    let mut s = upgrade_with_missing_notes();
    for n in [
        InstalledNotes {
            from_version: "0.4.6".into(),
            ..fetched_notes()
        },
        InstalledNotes {
            version: "0.5.1".into(),
            ..fetched_notes()
        },
        InstalledNotes {
            build_id: "other".into(),
            ..fetched_notes()
        },
        InstalledNotes {
            notes: "  ".into(),
            ..fetched_notes()
        },
        InstalledNotes {
            notes: "文".repeat(2049),
            ..fetched_notes()
        },
    ] {
        assert!(!s.apply_installed_notes(n, &journal.0).unwrap());
    }
    assert!(s.record.result.as_ref().unwrap().notes.is_empty());
    s.record.fail("0.5.0", "0.5.1", "installation_failed");
    assert!(!s
        .apply_installed_notes(fetched_notes(), &journal.0)
        .unwrap());
    assert_eq!(s.record.result.unwrap().kind, "failed");
    assert!(!journal.0.join("status.json").exists());
}

#[test]
fn incomplete_notes_are_retryable_and_failed_writes_do_not_replace_the_cache() {
    let journal = Journal::new();
    let mut s = upgrade_with_missing_notes();
    let mut partial = fetched_notes();
    partial.notes = "仅部分说明可用".into();
    partial.complete = false;
    assert!(s.apply_installed_notes(partial, &journal.0).unwrap());
    s.record = Record::load(&journal.0).unwrap();
    assert!(s.needs_installed_notes());
    assert!(s
        .apply_installed_notes(fetched_notes(), &journal.0.join("status.json"))
        .is_err());
    assert_eq!(s.record.result.as_ref().unwrap().notes, "仅部分说明可用");
    assert!(s
        .apply_installed_notes(fetched_notes(), &journal.0)
        .unwrap());
    assert!(!s.needs_installed_notes());
}
