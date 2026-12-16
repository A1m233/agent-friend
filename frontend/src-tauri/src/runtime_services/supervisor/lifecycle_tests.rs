//! Real supervisor, loopback controls and an owned subprocess. No installed
//! service, user files or production port participates in these exchanges.
use super::*;
use serde_json::{json, Value};
use std::{
    env,
    io::{Read, Write},
    net::TcpListener,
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
                "runtime": {"supervisorGeneration": boot, "bridgeInstanceId": id},
                "activity": {"pendingCallIds": [], "activeCallIds": ["call"]},
            })
        };
        let mut status = "200 OK";
        let mut done = false;
        let body = match route.as_str() {
            "/internal/lifecycle/readiness" => {
                let current = if resumed && case == "changed" {
                    "other"
                } else {
                    &id
                };
                ready(accepting, current)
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

fn fixture(scenario: &'static str) -> RuntimeServiceSupervisor {
    let port = TcpListener::bind("127.0.0.1:0")
        .unwrap()
        .local_addr()
        .unwrap()
        .port();
    let root = std::env::temp_dir().join(format!("af-control-{}", rand::random::<u64>()));
    let mut supervisor = RuntimeServiceSupervisor::with_discovery(
        Discovery::new(move |_| Ok(RuntimeLaunchContext::Fixture { port, scenario })),
        None,
        root,
        None,
    );
    supervisor.control_url = Some(format!("http://127.0.0.1:{port}"));
    supervisor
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
