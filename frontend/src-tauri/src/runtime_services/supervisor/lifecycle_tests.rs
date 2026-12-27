//! Real supervisor, loopback controls and an owned subprocess. No installed
//! service, user files or production port participates in these exchanges.
use super::*;
use serde_json::{json, Value};
use std::{
    env,
    io::{Read, Write},
    net::{TcpListener, UdpSocket},
};

const BRIDGE: RuntimeServiceKind = RuntimeServiceKind::Bridge;
const VOICE: RuntimeServiceKind = RuntimeServiceKind::Voice;

pub(super) fn command(port: u16, scenario: &str, service: RuntimeServiceKind) -> Command {
    let mut command = Command::new(env::current_exe().unwrap());
    command
        .args([
            "--exact",
            "runtime_services::supervisor::lifecycle_tests::fixture_main",
            "--nocapture",
        ])
        .env("AF_TEST_CONTROL_PORT", port.to_string())
        .env("AF_TEST_CONTROL_CASE", scenario)
        .env("AF_TEST_CONTROL_SERVICE", service.command());
    command
}

#[test]
fn fixture_main() {
    let Ok(port) = env::var("AF_TEST_CONTROL_PORT") else {
        return;
    };
    let case = env::var("AF_TEST_CONTROL_CASE").unwrap();
    let service = env::var("AF_TEST_CONTROL_SERVICE").unwrap();
    let token = env::var("AGENT_FRIEND_LIFECYCLE_TOKEN").unwrap();
    let boot = env::var("AGENT_FRIEND_BRIDGE_SUPERVISOR_GENERATION")
        .unwrap()
        .parse::<u64>()
        .unwrap();
    let maintenance = env::var("AGENT_FRIEND_BRIDGE_MIGRATION_ONLY").is_ok();
    let listener = TcpListener::bind(format!("127.0.0.1:{port}")).unwrap();
    let id = format!("test-{boot}");
    let mut accepting = !maintenance;
    let mut operation = boot;
    let mut resumed = false;
    let mut update = None;
    let mut source_checked = false;
    for stream in listener.incoming() {
        let mut stream = stream.unwrap();
        let mut reader = BufReader::new(&stream);
        let mut line = String::new();
        reader.read_line(&mut line).unwrap();
        if line.is_empty() {
            continue;
        }
        let route = line.split_whitespace().nth(1).unwrap().to_owned();
        let mut length = 0;
        let mut authorized = false;
        loop {
            line.clear();
            reader.read_line(&mut line).unwrap();
            if line.trim().is_empty() {
                break;
            }
            let (key, value) = line.split_once(':').unwrap();
            if key.eq_ignore_ascii_case("content-length") {
                length = value.trim().parse::<usize>().unwrap();
            }
            if key.eq_ignore_ascii_case("x-agent-friend-lifecycle-token") {
                authorized = value.trim() == token;
            }
        }
        assert!(authorized);
        let mut data = vec![0; length];
        reader.read_exact(&mut data).unwrap();
        let payload: Value = if length == 0 {
            Value::Null
        } else {
            serde_json::from_slice(&data).unwrap()
        };
        let ready = |accepting, id: &str| {
            json!({
                "status": if maintenance {"maintenance"} else if accepting {"ready"} else {"not_ready"},
                "service": service, "accepting": accepting,
                "voiceInstanceId": id, "supervisorGeneration": boot, "supportsTargetedCalls": true,
                "runtime": {"supervisorGeneration": boot, "bridgeInstanceId": id},
                "activity": {"pendingCallIds": [], "activeCallIds": ["call"]},
            })
        };
        let mut status = "200 OK";
        let mut done = false;
        let body = match route.as_str() {
            "/internal/lifecycle/readiness" if case == "old_voice" => {
                json!({"status": "ready", "service": service, "accepting": true})
            }
            "/internal/lifecycle/readiness" => {
                let current = if resumed && case == "changed" {
                    "other"
                } else {
                    &id
                };
                ready(accepting, current)
            }
            "/internal/lifecycle/shutdown" if service == "voice" && case == "normal" => {
                done = true;
                json!({"status": "shutting_down"})
            }
            "/internal/lifecycle/shutdown" if service == "voice" => {
                assert_eq!(payload, Value::Null);
                status = "409 Conflict";
                json!({"detail": {"code": "voice_activity_blocked", "activeCallIds": ["call"]}})
            }
            "/internal/lifecycle/shutdown" => {
                assert_eq!(payload["supervisorGeneration"], boot);
                assert_eq!(payload["bridgeInstanceId"], id);
                assert_eq!(payload["grace_timeout"], 5.0);
                assert_eq!(payload["cancel_timeout"], 5.0);
                let next = payload["operationGeneration"].as_u64().unwrap();
                assert!(next > operation);
                operation = next;
                accepting = false;
                if operation == 2 && !maintenance && case != "normal" {
                    if case == "stop" || case == "exit" || case == "migration" {
                        assert_eq!(payload["purpose"], case);
                    } else {
                        assert_eq!(payload["purpose"], "config_restart");
                    }
                    status = "409 Conflict";
                    json!({"detail": {"code": if case == "other" {"other"} else {"drain_timeout"}}})
                } else {
                    done = true;
                    json!({"status": "shutting_down"})
                }
            }
            "/internal/lifecycle/resume" => {
                assert!(matches!(case.as_str(), "blocked" | "changed" | "lost"));
                assert!(!resumed);
                assert_eq!(
                    payload,
                    json!({
                        "purpose": "config_restart", "supervisorGeneration": boot,
                        "bridgeInstanceId": id, "operationGeneration": operation
                    })
                );
                resumed = true;
                accepting = true;
                if case == "lost" {
                    continue;
                }
                ready(accepting, &id)
            }
            "/internal/lifecycle/quiesce" => {
                assert_eq!(payload["purpose"], "stop");
                assert_eq!(payload["bridgeInstanceId"], id);
                assert_eq!(payload["supervisorGeneration"], boot);
                assert_eq!(payload["operationGeneration"], operation + 1);
                operation += 1;
                accepting = false;
                json!({"accepting": false})
            }
            path if path.starts_with("/internal/lifecycle/update/") => {
                assert_eq!(payload["bootGeneration"], boot);
                assert_eq!(payload["instanceId"], id);
                assert_eq!(payload["attemptId"].as_str().unwrap().len(), 32);
                assert_eq!(payload["automatic"], true);
                match path.rsplit('/').next().unwrap() {
                    "probe" => {}
                    "prepare" => assert!(update.replace(payload).is_none()),
                    "recheck" => assert_eq!(update.as_ref(), Some(&payload)),
                    "release" => assert_eq!(update.take(), Some(payload)),
                    _ => panic!("unexpected operation {route}"),
                }
                json!({"ready": true, "reason": null})
            }
            "/test/update" => json!({"reserved": update.is_some()}),
            "/internal/app-updates/install-status" => {
                assert_eq!(payload["instanceId"], id);
                assert_eq!(payload["id"], "0123456789abcdef0123456789abcdef");
                if source_checked {
                    json!({"status": "ready", "remainingMs": 30000})
                } else {
                    source_checked = true;
                    json!({"status": "waiting"})
                }
            }
            "/internal/migration/inventory" => json!({"maintenance": maintenance}),
            "/test/admission" => {
                json!({"accepting": accepting, "resumed": resumed, "operation": operation})
            }
            _ => panic!("unexpected endpoint {route}"),
        }
        .to_string();
        write!(stream, "HTTP/1.1 {status}\r\nContent-Type: application/json\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{body}", body.len()).unwrap();
        if done {
            return;
        }
    }
}

// A temporary TCP bind to :0 releases its port before the supervisor or
// subprocess can use it. Reserve the number across fixture processes on UDP,
// leaving TCP available for the real port check, startup and later restarts.
fn reserve_fixture_port() -> UdpSocket {
    for _ in 0..128 {
        // Keep test listeners away from the normal ephemeral client port range
        // and the production and installer-smoke service ports.
        let address = (Ipv4Addr::LOCALHOST, 21000 + rand::random::<u16>() % 6000);
        let Ok(lease) = UdpSocket::bind(address) else {
            continue;
        };
        if TcpListener::bind(address).is_ok() {
            return lease;
        }
    }
    panic!("no available loopback port for the lifecycle fixture");
}

fn fixture(scenario: &'static str) -> RuntimeServiceSupervisor {
    let lease = reserve_fixture_port();
    let port = lease.local_addr().unwrap().port();
    let root = std::env::temp_dir().join(format!("af-control-{}", rand::random::<u64>()));
    let mut supervisor = RuntimeServiceSupervisor::with_discovery(
        Discovery::new(move |_| {
            // Discovery owns the closure for the entire supervisor lifetime.
            let _reservation = &lease;
            Ok(RuntimeLaunchContext::Fixture { port, scenario })
        }),
        None,
        root,
        None,
    );
    supervisor.control_url = Some(format!("http://127.0.0.1:{port}"));
    supervisor
}

fn expected(snapshot: &RuntimeServiceSnapshot) -> ExpectedService {
    serde_json::from_value(serde_json::to_value(snapshot).unwrap()).unwrap()
}

// Simulate an external exit of our isolated test subprocess without advancing
// the supervisor's state. The next observation must reap the original handle.
async fn exit_tree(supervisor: &RuntimeServiceSupervisor, service: RuntimeServiceKind) {
    supervisor
        .slot(service)
        .lock()
        .await
        .child
        .as_mut()
        .unwrap()
        .terminate()
        .unwrap();
}

#[tokio::test]
async fn update_guard_reserves_the_live_boot_and_undoes_an_aborted_handoff() {
    use crate::app_updates::services::{prepare_services, source_ready};

    let supervisor = Arc::new(fixture("normal"));
    let owner = supervisor.start(None, BRIDGE).await.unwrap();
    let reserved = || async {
        let status: Value = supervisor
            .update_post(&owner, "/test/update", json!({}))
            .await
            .unwrap();
        status["reserved"].as_bool().unwrap()
    };
    let mut stale = owner.clone();
    stale.boot_generation += 1;
    assert!(supervisor
        .update_post::<Value>(&stale, "/test/update", json!({}))
        .await
        .is_err());
    let source = format!(
        "{}:{}:0123456789abcdef0123456789abcdef",
        owner.boot_generation,
        owner.instance_id.as_ref().unwrap()
    );
    assert!(source_ready(&supervisor, &format!("stale:{source}"))
        .await
        .is_err());
    assert_eq!(source_ready(&supervisor, &source).await.unwrap(), None);
    let guard = prepare_services(supervisor.clone(), true).await.unwrap();
    assert!(reserved().await);
    assert!(supervisor.reserve_for_update().is_err());
    let deadline = tokio::time::timeout(Duration::from_secs(3), source_ready(&supervisor, &source))
        .await
        .unwrap()
        .unwrap()
        .unwrap();
    let remaining = deadline.saturating_duration_since(std::time::Instant::now());
    assert!(!remaining.is_zero() && remaining <= Duration::from_secs(30));
    guard.recheck().await.unwrap();
    drop(guard);
    tokio::time::timeout(Duration::from_secs(3), async {
        while reserved().await {
            tokio::time::sleep(Duration::from_millis(10)).await;
        }
    })
    .await
    .expect("aborted handoff did not re-open admission");
    let guard = prepare_services(supervisor.clone(), true).await.unwrap();
    guard.recheck().await.unwrap();
    guard.commit();
    assert!(reserved().await);
    supervisor.cleanup_owned_children().await;
}

#[tokio::test]
async fn a_replacement_bridge_cannot_reissue_an_existing_restart_grant() {
    use crate::app_updates::services::source_ready;

    let supervisor = fixture("normal");
    let owner = supervisor.start(None, BRIDGE).await.unwrap();
    let source = format!(
        "{}:{}:0123456789abcdef0123456789abcdef",
        owner.boot_generation,
        owner.instance_id.as_ref().unwrap()
    );
    assert_eq!(source_ready(&supervisor, &source).await.unwrap(), None);
    assert!(source_ready(&supervisor, &source).await.unwrap().is_some());
    exit_tree(&supervisor, BRIDGE).await;
    supervisor.checked_snapshot(None, BRIDGE, None).await;
    let replacement = supervisor.start(None, BRIDGE).await.unwrap();
    assert_ne!(replacement.boot_generation, owner.boot_generation);
    assert!(source_ready(&supervisor, &source).await.is_err());
    supervisor.cleanup_owned_children().await;
}

#[tokio::test]
async fn post_ready_exit_is_observed_and_concurrent_clients_share_one_replacement() {
    for service in [BRIDGE, VOICE] {
        let supervisor = fixture("normal");
        let mut events = supervisor.subscribe(service);
        let initial = supervisor.start(None, service).await.unwrap();
        assert!(initial.desired && !initial.recovering);
        events.borrow_and_update();
        exit_tree(&supervisor, service).await;
        let failed = supervisor.checked_snapshot(None, service, None).await;
        assert_eq!(failed.phase, RuntimeServicePhase::Failed);
        assert!(failed.recovering && failed.instance_id.is_none());
        assert_eq!(events.borrow_and_update().revision, failed.revision);

        let ((), first, second) = tokio::join!(
            supervisor.observe(None, service, false),
            supervisor.start(None, service),
            supervisor.start(None, service)
        );
        let ready = first.unwrap();
        assert_eq!(ready.instance_id, second.unwrap().instance_id);
        assert_ne!(ready.instance_id, initial.instance_id);
        assert_eq!(ready.boot_generation, initial.boot_generation + 1);
        assert_eq!(events.borrow_and_update().revision, ready.revision);
        let stale = supervisor
            .stop_checked(None, service, expected(&initial))
            .await
            .unwrap_err();
        assert!(stale.starts_with("stale_service_control"));
        let stale = supervisor
            .restart_checked(
                None,
                service,
                "controlled_restart",
                Some(expected(&initial)),
            )
            .await
            .unwrap_err();
        assert!(stale.starts_with("stale_service_control"));
        let verified = supervisor
            .checked_snapshot(None, service, Some(&expected(&ready)))
            .await;
        assert_eq!(verified.revision, ready.revision);
        let stopped = supervisor
            .stop_checked(None, service, expected(&ready))
            .await
            .unwrap();
        assert!(!stopped.desired && stopped.instance_id.is_none());
        supervisor.observe(None, service, true).await;
        assert!(supervisor
            .start(None, service)
            .await
            .unwrap_err()
            .contains("service_stopped"));
        assert_eq!(
            supervisor.snapshot(service).await.revision,
            stopped.revision
        );
        supervisor.cleanup_owned_children().await;
    }
}

#[tokio::test]
async fn loss_of_control_keeps_the_tree_and_rechecks_the_original_boot() {
    let mut supervisor = fixture("normal");
    let original = supervisor.start(None, BRIDGE).await.unwrap();
    // Fail the management connection, leaving the service itself running.
    let real_url = supervisor
        .control_url
        .replace("http://127.0.0.1:0".to_string());
    let blocked = supervisor
        .checked_snapshot(None, BRIDGE, Some(&expected(&original)))
        .await;
    assert_eq!(blocked.phase, RuntimeServicePhase::Blocked);
    assert!(!blocked.recovering);
    assert_eq!(blocked.instance_id, original.instance_id);
    assert!(supervisor.start(None, BRIDGE).await.is_err());
    supervisor.observe(None, BRIDGE, false).await;
    supervisor.control_url = real_url;
    supervisor.observe(None, BRIDGE, true).await;
    let refreshed = supervisor.snapshot(BRIDGE).await;
    assert_eq!(refreshed.instance_id, original.instance_id);
    assert_eq!(refreshed.generation, original.generation);
    assert_eq!(refreshed.phase, RuntimeServicePhase::Ready);
    assert!(refreshed.revision > blocked.revision);
    assert!(supervisor
        .stop_checked(None, BRIDGE, expected(&original))
        .await
        .is_err());
    supervisor.cleanup_owned_children().await;
}

#[tokio::test]
async fn recovery_yields_to_migration_and_exit() {
    let supervisor = fixture("normal");
    supervisor.start(None, BRIDGE).await.unwrap();
    exit_tree(&supervisor, BRIDGE).await;
    let failed = supervisor.checked_snapshot(None, BRIDGE, None).await;
    assert!(failed.recovering);
    let reservation = supervisor.reserve_data_migration().await;
    supervisor.observe(None, BRIDGE, true).await;
    assert_eq!(supervisor.snapshot(BRIDGE).await.revision, failed.revision);
    reservation.start_maintenance(None).await.unwrap();
    assert!(supervisor.snapshot(BRIDGE).await.desired);
    assert_eq!(
        supervisor.snapshot(BRIDGE).await.phase,
        RuntimeServicePhase::Starting
    );
    reservation.stop(None, BRIDGE).await.unwrap();
    drop(reservation);
    supervisor.cancel_startup();
    supervisor.observe(None, BRIDGE, true).await;
    assert!(supervisor.start(None, BRIDGE).await.is_err());
    supervisor.cleanup_owned_children().await;
    assert!(!supervisor.snapshot(BRIDGE).await.desired);
}

#[tokio::test]
async fn incompatible_voice_and_foreign_port_do_not_trigger_replacement() {
    let supervisor = fixture("old_voice");
    assert!(supervisor
        .start(None, VOICE)
        .await
        .unwrap_err()
        .contains("runtime_identity_mismatch"));
    let failed = supervisor.snapshot(VOICE).await;
    assert!(!failed.recovering);
    supervisor.observe(None, VOICE, true).await;
    assert_eq!(supervisor.snapshot(VOICE).await.revision, failed.revision);
    let supervisor = fixture("normal");
    let address = supervisor
        .control_url
        .as_ref()
        .unwrap()
        .strip_prefix("http://")
        .unwrap();
    let _occupied = TcpListener::bind(address).unwrap();
    assert!(supervisor
        .start(None, BRIDGE)
        .await
        .unwrap_err()
        .contains("port_conflict"));
    let failed = supervisor.snapshot(BRIDGE).await;
    assert!(!failed.recovering);
    supervisor.observe(None, BRIDGE, true).await;
    assert_eq!(supervisor.snapshot(BRIDGE).await.revision, failed.revision);
}

#[tokio::test]
async fn first_client_waits_for_bootstrap_but_can_see_a_credential_free_verification_failure() {
    let supervisor = fixture("normal");
    supervisor.bootstrapping.send_replace(true);
    let client = supervisor.start(None, BRIDGE);
    tokio::pin!(client);
    tokio::select! {
        biased;
        result = &mut client => panic!("start overtook bootstrap: {result:?}"),
        _ = std::future::ready(()) => {}
    }
    let slot_ref = supervisor.slot(BRIDGE);
    let mut slot = slot_ref.lock().await;
    slot.fail(
        RuntimeServicePhase::Unavailable,
        "install_integrity_unavailable",
        "fixture error".into(),
    );
    supervisor.publish(None, &mut slot);
    let previous = slot.snapshot.clone();
    drop(slot);
    assert!(client
        .await
        .unwrap_err()
        .contains("install_integrity_unavailable"));
    let retry = supervisor.retry_start(None, BRIDGE, expected(&previous));
    tokio::pin!(retry);
    tokio::select! {
        biased;
        result = &mut retry => panic!("retry overtook bootstrap: {result:?}"),
        _ = std::future::ready(()) => {}
    }
    supervisor.finish_bootstrap();
    assert_eq!(retry.await.unwrap().phase, RuntimeServicePhase::Ready);
    supervisor.cleanup_owned_children().await;
}

#[tokio::test]
async fn short_lived_services_share_one_budget_until_explicit_retry() {
    let supervisor = fixture("normal");
    supervisor.start(None, BRIDGE).await.unwrap();
    for (index, delay) in [0, 2, 8].into_iter().enumerate() {
        exit_tree(&supervisor, BRIDGE).await;
        let failed = supervisor.checked_snapshot(None, BRIDGE, None).await;
        assert!(failed.recovering);
        if delay > 0 {
            assert!(supervisor
                .start(None, BRIDGE)
                .await
                .unwrap_err()
                .contains("service_recovery_wait"));
            tokio::time::pause();
            tokio::time::advance(Duration::from_secs(delay)).await;
            tokio::time::resume();
        }
        supervisor.observe(None, BRIDGE, false).await;
        let ready = supervisor.snapshot(BRIDGE).await;
        assert_eq!(ready.boot_generation, index as u64 + 2);
        assert_eq!(ready.phase, RuntimeServicePhase::Ready);
    }
    exit_tree(&supervisor, BRIDGE).await;
    supervisor.observe(None, BRIDGE, false).await;
    let failed = supervisor.snapshot(BRIDGE).await;
    assert!(!failed.recovering);
    assert_eq!(
        failed.error.as_ref().unwrap().code,
        "service_recovery_exhausted"
    );
    assert!(supervisor.start(None, BRIDGE).await.is_err());
    assert_eq!(supervisor.snapshot(BRIDGE).await.revision, failed.revision);
    let recovered = supervisor
        .retry_start(None, BRIDGE, expected(&failed))
        .await
        .unwrap();
    assert_eq!(recovered.boot_generation, 5);
    supervisor.cleanup_owned_children().await;
}

#[tokio::test]
async fn late_hangup_cannot_release_the_new_call_or_disrupt_its_service() {
    let supervisor = fixture("normal");
    let original = supervisor.start(None, VOICE).await.unwrap();
    let tunnel = command(0, "normal", VOICE)
        .env("AGENT_FRIEND_LIFECYCLE_TOKEN", "test-tunnel")
        .env("AGENT_FRIEND_BRIDGE_SUPERVISOR_GENERATION", "1")
        .stdin(Stdio::null())
        .stdout(Stdio::null())
        .stderr(Stdio::null())
        .spawn()
        .unwrap();
    *supervisor.tunnel.lock().await = Some(voice::VoiceTunnel {
        request_id: "old".into(),
        public_url: "https://fixture.invalid".into(),
        child: tunnel,
    });
    let second = supervisor
        .prepare_voice_runtime(None, "new", &expected(&original))
        .await
        .unwrap();
    assert_eq!(second.instance_id, original.instance_id);
    assert!(second.revision > original.revision);
    supervisor.stop_voice_tunnel(None, "old").await.unwrap();
    assert_eq!(supervisor.snapshot(VOICE).await.revision, second.revision);
    assert_eq!(
        supervisor.tunnel.lock().await.as_ref().unwrap().request_id,
        "new"
    );
    assert!(supervisor
        .prepare_voice_runtime(None, "old", &expected(&original))
        .await
        .is_err());
    let local = supervisor.stop_voice_tunnel(None, "new").await.unwrap();
    assert_ne!(local.instance_id, second.instance_id);
    assert!(supervisor.tunnel.lock().await.is_none());
    assert_eq!(local.phase, RuntimeServicePhase::Ready);
    supervisor.cleanup_owned_children().await;
}

#[tokio::test]
async fn stable_period_replenishes_the_budget_and_health_reuse_avoids_http() {
    let mut supervisor = fixture("normal");
    let first = supervisor.start(None, BRIDGE).await.unwrap();
    let url = supervisor.control_url.take();
    supervisor.control_url = Some("http://127.0.0.1:0".into());
    // A normal reuse checks the native tree alone. Only an explicit probe or
    // a loss of contact requests a new HTTP admission check.
    assert_eq!(
        supervisor.start(None, BRIDGE).await.unwrap().revision,
        first.revision
    );
    supervisor.control_url = url;
    exit_tree(&supervisor, BRIDGE).await;
    supervisor.observe(None, BRIDGE, false).await;
    tokio::time::pause();
    tokio::time::advance(Duration::from_secs(60)).await;
    tokio::time::resume();
    exit_tree(&supervisor, BRIDGE).await;
    supervisor.observe(None, BRIDGE, false).await;
    let last = supervisor.snapshot(BRIDGE).await;
    assert_eq!(last.boot_generation, 3);
    assert_eq!(last.phase, RuntimeServicePhase::Ready);
    supervisor.cleanup_owned_children().await;
}

async fn admission(supervisor: &RuntimeServiceSupervisor) -> Value {
    let token = supervisor.slot(BRIDGE).lock().await.token.clone().unwrap();
    supervisor
        .client
        .get(format!(
            "{}/test/admission",
            supervisor.lifecycle_url(BRIDGE)
        ))
        .header("X-Agent-Friend-Lifecycle-Token", token)
        .timeout(Duration::from_secs(2))
        .send()
        .await
        .unwrap()
        .json()
        .await
        .unwrap()
}

#[tokio::test]
async fn config_restart_recovers_the_original_boot_and_retry_replaces_it() {
    let supervisor = fixture("blocked");
    supervisor.start(None, BRIDGE).await.unwrap();
    let result = supervisor
        .restart_with_reason(None, BRIDGE, "model_provider_changed")
        .await;
    assert!(result.unwrap_err().starts_with("service_activity_blocked:"));
    let previous = supervisor.snapshot(BRIDGE).await;
    assert_eq!(previous.phase, RuntimeServicePhase::Ready);
    assert_eq!(previous.generation, 2);
    assert_eq!(
        previous.last_error.unwrap().code,
        "service_activity_blocked"
    );
    assert_eq!(
        admission(&supervisor).await,
        json!({"accepting":true, "resumed":true, "operation":2})
    );
    let retried = supervisor
        .restart_with_reason(None, BRIDGE, "model_provider_changed")
        .await
        .unwrap();
    assert_eq!(retried.phase, RuntimeServicePhase::Ready);
    assert_eq!(retried.generation, 4);
    assert_eq!(
        admission(&supervisor).await,
        json!({"accepting":true, "resumed":false, "operation":4})
    );
    supervisor.cleanup_owned_children().await;
}

#[tokio::test]
async fn unknown_rejection_or_unconfirmed_resume_stays_blocked_but_retry_can_complete() {
    for case in ["other", "lost", "changed"] {
        let supervisor = fixture(case);
        supervisor.start(None, BRIDGE).await.unwrap();
        supervisor
            .restart_with_reason(None, BRIDGE, "request_settings_changed")
            .await
            .unwrap_err();
        let failed = supervisor.snapshot(BRIDGE).await;
        assert_eq!(failed.phase, RuntimeServicePhase::Blocked);
        assert!(failed.error.unwrap().retryable);
        assert_eq!(
            admission(&supervisor).await,
            json!({"accepting":false, "resumed":case!="other", "operation":3})
        );
        let retry = supervisor
            .restart_with_reason(None, BRIDGE, "request_settings_changed")
            .await
            .unwrap();
        assert_eq!(retry.phase, RuntimeServicePhase::Ready);
        assert_eq!(retry.generation, 5);
        supervisor.cleanup_owned_children().await;
    }
}

#[tokio::test]
async fn ordinary_stop_and_migration_never_resume_on_timeout() {
    for case in ["stop", "migration"] {
        let supervisor = fixture(case);
        supervisor.start(None, BRIDGE).await.unwrap();
        let blocked = if case == "migration" {
            supervisor
                .reserve_data_migration()
                .await
                .stop(None, BRIDGE)
                .await
        } else {
            supervisor.stop(None, BRIDGE).await
        };
        assert!(blocked.unwrap_err().starts_with("drain_timeout:"));
        assert_eq!(
            supervisor.snapshot(BRIDGE).await.phase,
            RuntimeServicePhase::Blocked
        );
        assert_eq!(
            admission(&supervisor).await,
            json!({"accepting":false, "resumed":false, "operation":2})
        );
        if case == "migration" {
            // Import retry goes through the actual preflight first. A
            // blocked owned child cannot be replaced by an ordinary start.
            assert!(supervisor.start(None, BRIDGE).await.is_err());
            let inventory = supervisor.migration_inventory(None).await.unwrap();
            assert_eq!(inventory["maintenance"], true);
            assert_eq!(
                supervisor.snapshot(BRIDGE).await.phase,
                RuntimeServicePhase::Stopped
            );
        } else {
            supervisor.stop(None, BRIDGE).await.unwrap();
        }
    }
}

#[tokio::test]
async fn migration_bridge_never_publishes_ready_or_serves_ordinary_controls() {
    let supervisor = fixture("normal");
    let migration = supervisor.reserve_data_migration().await;
    let transaction = supervisor.migration_work_dir.join("op");
    std::fs::create_dir_all(&transaction).unwrap();
    let journal = transaction.join("journal.json");
    std::fs::write(
        &journal,
        br#"{"schemaVersion":1,"phase":"servicesStarting"}"#,
    )
    .unwrap();
    migration.start_maintenance(None).await.unwrap();
    assert_ne!(
        supervisor.snapshot(BRIDGE).await.phase,
        RuntimeServicePhase::Ready
    );
    assert!(supervisor.bridge_token(true).await.is_some());
    assert!(supervisor.bridge_token(false).await.is_none());
    assert_eq!(admission(&supervisor).await["accepting"], false);
    migration.stop(None, BRIDGE).await.unwrap();
    assert!(migration
        .start(None, BRIDGE)
        .await
        .unwrap_err()
        .starts_with("migration_recovery_required"));
    std::fs::write(&journal, br#"{"schemaVersion":1,"phase":"rolledBack"}"#).unwrap();
    migration.start(None, BRIDGE).await.unwrap();
    assert_eq!(admission(&supervisor).await["accepting"], true);
    drop(migration);
    let boot = supervisor.snapshot(BRIDGE).await.generation;
    let inventory = supervisor.migration_inventory(None).await.unwrap();
    assert_eq!(inventory["maintenance"], false);
    assert_eq!(supervisor.snapshot(BRIDGE).await.generation, boot);
    supervisor.cleanup_owned_children().await;
    std::fs::remove_dir_all(&supervisor.migration_work_dir).unwrap();
}

#[tokio::test]
async fn active_voice_call_refuses_shutdown_without_bridge_resume() {
    let supervisor = fixture("voice");
    supervisor.start(None, VOICE).await.unwrap();
    let blocked = supervisor
        .restart_with_reason(None, VOICE, "request_settings_changed")
        .await
        .unwrap_err();
    assert!(blocked.starts_with("service_activity_blocked:"));
    assert_eq!(
        supervisor.snapshot(VOICE).await.phase,
        RuntimeServicePhase::Ready
    );
    supervisor.cleanup_owned_children().await;
}

#[tokio::test]
async fn exit_revokes_restart_and_cleans_owned_tree_after_drain_timeout() {
    let supervisor = fixture("exit");
    supervisor.start(None, BRIDGE).await.unwrap();
    supervisor.cleanup_owned_children().await;
    let stopped = supervisor.snapshot(BRIDGE).await;
    assert_eq!(stopped.phase, RuntimeServicePhase::Stopped);
    assert_eq!(stopped.last_error.unwrap().code, "drain_timeout");
    assert!(supervisor.start(None, BRIDGE).await.is_err());
}

#[tokio::test]
async fn exit_requested_while_shutdown_outstanding_revokes_late_resume() {
    let supervisor = fixture("blocked");
    supervisor.start(None, BRIDGE).await.unwrap();
    let restart = supervisor.restart_with_reason(None, BRIDGE, "model_provider_changed");
    tokio::pin!(restart);
    tokio::select! {
        biased;
        result = &mut restart => panic!("expected a pending control request, got {result:?}"),
        _ = std::future::ready(()) => {}
    }
    assert_eq!(
        supervisor.snapshot(BRIDGE).await.phase,
        RuntimeServicePhase::Quiescing
    );
    supervisor.cancel_startup();
    assert!(restart.await.is_err());
    assert_eq!(
        supervisor.snapshot(BRIDGE).await.phase,
        RuntimeServicePhase::Blocked
    );
    assert_eq!(
        admission(&supervisor).await,
        json!({"accepting":false, "resumed":false, "operation":2})
    );
    supervisor.cleanup_owned_children().await;
}
