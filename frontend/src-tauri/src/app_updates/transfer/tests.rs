use super::super::state::{Trigger, MANUAL_LIMIT};
use super::*;

#[test]
fn only_interrupted_work_retries_a_failed_startup_check_and_only_for_network_errors() {
    let mut s = State::default();
    s.phase("failed", Some("update_timeout"));
    assert!(!s.needs_manifest(|| panic!("automatic downloads disabled")));
    s.view.auto_update = true;
    assert!(!s.needs_manifest(|| false));
    assert!(s.needs_manifest(|| true));
    s.view.auto_update = false;
    let target = download::fixture();
    s.record.request_download(&target);
    assert!(s.needs_manifest(|| false));
    s.phase("failed", Some("update_invalid_signature"));
    assert!(!s.needs_manifest(|| true));
    s.set_target(Some(target), false);
    s.phase("failed", Some("update_timeout"));
    assert!(!s.needs_manifest(|| true));
}

#[test]
fn restricted_network_exceptions_never_follow_a_route_or_cost_change() {
    let mut d = Transfer::default();
    let now = Instant::now();
    let reason =
        |d: &mut Transfer, generation, status| d.wait(generation, status, now).map(|p| p.0);
    assert_eq!(reason(&mut d, 1, Status::Unrestricted), None);
    assert_eq!(reason(&mut d, 1, Status::Offline), Some("download_offline"));
    assert_eq!(
        reason(&mut d, 2, Status::Unknown),
        Some("download_network_unknown")
    );
    d.resume(2, Some(Status::Unknown));
    assert_eq!(reason(&mut d, 2, Status::Unknown), None);
    assert_eq!(reason(&mut d, 2, Status::Metered), Some("download_metered"));
    d.resume(2, Some(Status::Metered));
    assert_eq!(reason(&mut d, 2, Status::Metered), None);
    assert_eq!(reason(&mut d, 3, Status::Metered), Some("download_metered"));
    d.resume(3, Some(Status::Metered));
    assert_eq!(reason(&mut d, 3, Status::Offline), Some("download_offline"));
    assert_eq!(reason(&mut d, 3, Status::Metered), Some("download_metered"));
    assert_eq!(reason(&mut d, 4, Status::Unrestricted), None);
}

#[test]
fn network_failure_backoff_caps_at_one_hour_and_never_retries_a_security_failure() {
    let mut d = Transfer::default();
    let mut now = Instant::now();
    for delay in [60, 300, 900, 3600, 3600] {
        assert!(d.failed("update_timeout", now));
        now += Duration::from_secs(delay);
        assert_eq!(
            d.wait(1, Status::Unrestricted, now - Duration::from_secs(1)),
            Some(("download_stalled", Duration::from_secs(1)))
        );
        assert_eq!(d.wait(1, Status::Unrestricted, now), None);
    }
    for error in [
        "update_invalid_signature",
        "update_invalid_package",
        "update_insufficient_space",
    ] {
        assert!(!d.failed(error, now));
    }
    assert!(d.failed("update_proxy_auth", now));
    assert_eq!(
        d.wait(1, Status::Unrestricted, now),
        Some(("update_proxy_auth", RESAMPLE))
    );
    d.reconnect();
    assert_eq!(d.wait(2, Status::Unrestricted, now), None);
    assert!(d.failed("update_unavailable", now));
    assert_eq!(d.wait(2, Status::Unrestricted, now + RESAMPLE), None);
}

#[test]
fn stale_request_keeps_downloading_but_retries_cannot_extend_settings_authority() {
    let mut s = State::default();
    let target = download::fixture();
    let start = Instant::now();
    let deadline = start + MANUAL_LIMIT;
    s.set_target(Some(target.clone()), false);
    s.record.request_download(&target);
    s.manual = Some(Trigger::Manual(None));
    s.manual_deadline = Some(deadline);
    s.phase("waiting", Some("download_stalled"));
    assert!(s.can_retry_download());
    s.transfer.resume(1, Some(Status::Unrestricted));
    assert_eq!(s.manual_deadline, Some(deadline));
    assert!(!s.expire_at(deadline - Duration::from_nanos(1)));
    assert!(s.expire_at(deadline));
    assert!(s.can_retry_download());
    s.transfer.resume(2, Some(Status::Metered));
    assert!(s.transferring(&target));
    assert!(s.manual.is_none() && s.manual_deadline.is_none());
    s.set_target(None, false);
    assert!(!s.transferring(&target));
    assert!(!s.can_retry_download());
}

#[test]
fn resumed_offset_does_not_inflate_display_speed_or_change_the_bridge_shape() {
    let mut s = State::default();
    let now = Instant::now();
    s.view.size = Some(500_000);
    s.view.downloaded = 400_000;
    s.phase("downloading", None);
    assert!(s.transfer.progress(400_000, now));
    assert!(s.desktop_snapshot().bytes_per_second.is_none());
    assert!(!s
        .transfer
        .progress(400_300, now + Duration::from_millis(500)));
    assert!(s.transfer.progress(401_000, now + Duration::from_secs(1)));
    s.view.downloaded = 401_000;
    let desktop = serde_json::to_value(s.desktop_snapshot()).unwrap();
    assert_eq!(desktop["bytesPerSecond"], 1000);
    assert_eq!(desktop["remainingSeconds"], 99);
    let bridge = serde_json::to_value(&s.view).unwrap();
    assert!(bridge.get("bytesPerSecond").is_none() && bridge.get("remainingSeconds").is_none());
    s.phase("waiting", Some("download_offline"));
    assert!(s.desktop_snapshot().bytes_per_second.is_none());
    assert!(s.transfer.progress(0, now + Duration::from_secs(2)));
    assert!(s.transfer.speed().is_none());
}
