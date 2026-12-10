use super::*;
use serde_json::Value;

const BROKER_TEST: &str = "workspace_recovery::windows_host::settlement_tests::reporting_process";
const WORKER_TEST: &str = "workspace_recovery::coordinator_peer::tests::hold_test_peer";
const TEST_PIPE: &str = "AF_TEST_SETTLEMENT_PIPE";

#[derive(PartialEq)]
enum Outcome {
    WorkerClosed,
    LostWorkerReport,
    LateUacCancel,
    PipeClosedDuringUac,
}

fn child_test(name: &str) -> Command {
    let mut command = Command::new(std::env::current_exe().unwrap());
    command
        .args(["--exact", name])
        .creation_flags(0x0800_0000)
        .stdout(Stdio::null())
        .stderr(Stdio::null());
    command
}

#[test]
fn reporting_process() {
    let Ok(id) = std::env::var(TEST_PIPE) else {
        return;
    };
    let mut pipe = HostPipe::open_coordinator(&id).unwrap();
    let max = Instant::now() + Duration::from_secs(25);
    let expires_ms: u64 = pipe.receive_while(max, || Ok(())).unwrap();
    let pipe = std::cell::RefCell::new(pipe);
    let mut sequence = 0;
    let mut emit = |phase: &str, status: &str, changed: usize, extra: Value| {
        sequence += 1;
        let mut event = json!({"schema_version":1,"request_id":id,"operation_id":"op","attempt":1,"sequence":sequence,
            "phase":phase,"status":status,"changed_count":changed,"first_error":null});
        event
            .as_object_mut()
            .unwrap()
            .extend(extra.as_object().unwrap().clone());
        pipe.borrow_mut().send(&event).unwrap();
        let ack: Value = pipe.borrow_mut().receive_while(max, || Ok(())).unwrap();
        assert_eq!(ack["nonce"], id);
        assert_eq!(ack["request_id"], id);
        assert_eq!(ack["sequence"], sequence);
        if ack["kind"] == "plan_decision" {
            assert_eq!(ack["decision"], "approved");
        }
        ack["kind"].as_str().unwrap().to_owned()
    };
    assert_eq!(emit("broker_ready", "running", 0, json!({})), "ack");
    assert_eq!(emit("awaiting_elevation", "running", 0, json!({})), "ack");
    if std::env::var_os("AF_TEST_DISCONNECT_DURING_UAC").is_some() {
        drop(pipe);
        // The host must stop listening on disconnect, even with this ordinary peer still alive.
        thread::sleep(Duration::from_secs(2));
        return;
    }
    if std::env::var_os("AF_TEST_UAC_CANCEL_AFTER_TIMEOUT").is_some() {
        let wait = expires_ms.saturating_sub(now_ms().unwrap());
        thread::sleep(Duration::from_millis(wait + 11_250));
        assert_eq!(
            emit(
                "finished",
                "cancelled",
                0,
                json!({
                    "worker_state":"not_created",
                    "first_error":{"code":"workspace_elevation_cancelled","winerror":1223}
                })
            ),
            "ack"
        );
        return;
    }
    // Only the scenarios with a worker create one; cancellation has no worker handle.
    let mut worker = child_test(WORKER_TEST)
        .env("AF_WORKSPACE_TEST_PEER_STDIN", "1")
        .stdin(Stdio::piped())
        .spawn()
        .unwrap();
    let worker_pid = worker.id();
    let creation = security::created_at(security::handle(&worker)).unwrap();
    assert_eq!(
        emit(
            "planning",
            "running",
            0,
            json!({"worker_pid":worker_pid,"worker_creation":creation})
        ),
        "ack"
    );
    let target = |path: &str| json!({"target":{"relative_path":path,"binding":{"volume":1,"file_id":if path=="first" {"b".repeat(32)} else {"d".repeat(32)}}}});
    for (index, path) in ["first", "next"].into_iter().enumerate() {
        pipe.borrow_mut().send(&json!({"kind":"plan_item","request_id":id,"nonce":id,"operation_id":"op","attempt":1,"index":index,"target":target(path)["target"]})).unwrap();
        let ack: Value = pipe.borrow_mut().receive_while(max, || Ok(())).unwrap();
        assert_eq!(ack["kind"], "item_received");
    }
    assert_eq!(
        emit(
            "awaiting_confirmation",
            "running",
            0,
            json!({"plan_count":2,"plan_sha256":"bc9a5254ccd459e3884d8ec970683bb99edc92203285aba24719ac74cdd2fc3f"})
        ),
        "plan_decision"
    );
    if std::env::var_os("AF_TEST_DROP_SETTLEMENT_REPLY").is_some() {
        drop(worker.stdin.take());
        assert!(worker.wait().unwrap().success());
        return;
    }
    assert_eq!(emit("before_change", "running", 0, target("first")), "ack");
    thread::sleep(Duration::from_millis(
        expires_ms.saturating_sub(now_ms().unwrap()) + 30,
    ));
    assert_eq!(emit("changed", "running", 1, target("first")), "ack");
    assert_eq!(
        emit("before_change", "running", 1, target("next")),
        "cancel"
    );
    drop(worker.stdin.take());
    assert!(worker.wait().unwrap().success());
    assert_eq!(
        emit(
            "finished",
            "partial",
            1,
            json!({"worker_state":"closed","worker_pid":worker_pid,"worker_creation":creation,
        "first_error":{"code":"workspace_request_expired"}})
        ),
        "ack"
    );
}

fn observe_settlement(outcome: Outcome) {
    let id = format!("{:032x}", rand::random::<u128>());
    let sid = security::host_user(unsafe { GetCurrentProcess() }).unwrap();
    let mut channel = HostPipe::for_coordinator(&id, &sid).unwrap();
    let mut cmd = child_test(BROKER_TEST);
    cmd.env(TEST_PIPE, &id).stdin(Stdio::null());
    match outcome {
        Outcome::LostWorkerReport => {
            cmd.env("AF_TEST_DROP_SETTLEMENT_REPLY", "1");
        }
        Outcome::LateUacCancel => {
            cmd.env("AF_TEST_UAC_CANCEL_AFTER_TIMEOUT", "1");
        }
        Outcome::PipeClosedDuringUac => {
            cmd.env("AF_TEST_DISCONNECT_DURING_UAC", "1");
        }
        Outcome::WorkerClosed => {}
    }
    let mut child = cmd.spawn().unwrap();
    let born = security::created_at(security::handle(&child)).unwrap();
    channel
        .connect(&mut child, born, Instant::now() + Duration::from_secs(6))
        .unwrap();
    let mut resources = Resources {
        broker: Some(child),
        ..Default::default()
    };
    let path = std::env::temp_dir().join(format!("af-settlement-{id}.jsonl"));
    let mut log = File::create_new(&path).unwrap();
    let duration = Duration::from_secs(2);
    let expires = Instant::now() + duration;
    let ticket = Ticket {
        schema_version: 1,
        request_id: id.clone(),
        operation_id: "op".into(),
        attempt: 1,
        expires_at_ms: now_ms().unwrap() + 2000,
        scope: crate::workspace_recovery::consent::test_scope(),
    };
    channel.send(&ticket.expires_at_ms).unwrap();
    struct FixtureDecision;
    impl UserConfirmation for FixtureDecision {
        fn live(&self) -> bool {
            true
        }
        fn choose(&self, plan: &consent::Plan, _: Instant) -> Check<Decision> {
            assert_eq!(
                plan.key.plan_sha256,
                "bc9a5254ccd459e3884d8ec970683bb99edc92203285aba24719ac74cdd2fc3f"
            );
            let transmitted = serde_json::to_string(plan).unwrap();
            assert!(!transmitted.contains("first") && !transmitted.contains("next"));
            Ok(Decision::Approved)
        }
    }
    let result = receive_broker_events(
        &mut channel,
        &mut resources,
        &ticket,
        &mut log,
        &id,
        expires,
        &FixtureDecision,
    );
    if outcome == Outcome::PipeClosedDuringUac {
        assert!(resources
            .broker
            .as_mut()
            .unwrap()
            .try_wait()
            .unwrap()
            .is_none());
    }
    drop(channel);
    drop(log);
    let lines: Vec<Value> = fs::read_to_string(&path)
        .unwrap()
        .lines()
        .map(|s| serde_json::from_str(s).unwrap())
        .collect();
    fs::remove_file(path).unwrap();
    assert!(resources.wait_broker());
    assert!(resources
        .broker
        .as_mut()
        .unwrap()
        .try_wait()
        .unwrap()
        .unwrap()
        .success());
    if outcome == Outcome::PipeClosedDuringUac {
        assert!(result.is_err());
        assert_eq!(resources.worker_state(), "unknown");
        assert!(!lines.iter().any(|line| line["phase"] == "finished"));
        return;
    }
    if outcome == Outcome::LateUacCancel {
        assert_eq!(result.unwrap().status, "cancelled");
        assert_eq!(resources.worker_state(), "not_created");
        assert!(resources.worker.is_none() && resources.worker_handle.is_none());
        assert_eq!(lines.last().unwrap()["phase"], "finished");
        return;
    }
    let actual_worker = resources
        .worker_handle
        .as_ref()
        .expect("original worker handle");
    assert_eq!(
        unsafe { WaitForSingleObject(security::handle(actual_worker), 0) },
        WAIT_OBJECT_0
    );
    if outcome == Outcome::LostWorkerReport {
        assert!(result.is_err());
        assert_eq!(resources.worker_state(), "unknown");
        assert!(!lines.iter().any(|e| e["phase"] == "finished"));
    } else {
        assert_eq!(result.unwrap().status, "partial");
        assert_eq!(resources.worker_state(), "closed");
        assert_eq!(lines.last().unwrap()["changed_count"], 1);
        assert_eq!(lines.iter().filter(|e| e["phase"] == "changed").count(), 1);
    }
}

#[test]
fn late_change_and_verified_exit_settle_but_next_write_is_refused() {
    observe_settlement(Outcome::WorkerClosed);
}

#[test]
fn lost_terminal_frame_stays_unknown_even_after_processes_exit() {
    observe_settlement(Outcome::LostWorkerReport);
}

#[test]
fn uac_cancellation_after_the_reporting_window_settles_on_original_connection() {
    observe_settlement(Outcome::LateUacCancel);
}

#[test]
fn disconnected_uac_observer_settles_without_inventing_a_worker_result() {
    observe_settlement(Outcome::PipeClosedDuringUac);
}
