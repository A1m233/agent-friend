//! Single-purpose workspace maintenance executable. The native core receives
//! only an authenticated operation; path arguments cannot invoke it.

#[cfg(windows)]
#[path = "workspace_maintenance/descriptor.rs"]
mod descriptor;
#[cfg(windows)]
#[path = "workspace_maintenance/identity.rs"]
mod identity;
#[cfg(windows)]
#[rustfmt::skip]
#[path = "../workspace_recovery/image_security.rs"]
mod image_security;
#[cfg(windows)]
#[path = "../workspace_recovery/native_loader.rs"]
mod native_loader;
#[cfg(windows)]
#[path = "workspace_maintenance/objects.rs"]
mod objects;
#[cfg(windows)]
#[path = "workspace_maintenance/operation.rs"]
mod operation;
#[cfg(windows)]
#[path = "../workspace_recovery/presentation.rs"]
mod presentation;
#[cfg(windows)]
#[path = "workspace_maintenance/protocol.rs"]
mod protocol;
#[cfg(windows)]
#[path = "../workspace_recovery/settlement.rs"]
mod settlement;
#[cfg(windows)]
#[path = "workspace_maintenance/transport.rs"]
mod transport;
#[cfg(windows)]
#[path = "workspace_maintenance/worker_exit.rs"]
mod worker_exit;

fn main() -> std::process::ExitCode {
    let args = std::env::args_os().skip(1).collect::<Vec<_>>();
    if args.iter().eq(["--version"]) {
        println!(
            "agent-friend-workspace-maintenance {}",
            env!("CARGO_PKG_VERSION")
        );
        return std::process::ExitCode::SUCCESS;
    }
    #[cfg(windows)]
    if let [mode, id] = args.as_slice() {
        if let Some(id) = id.to_str().filter(|v| protocol::request_id_valid(v)) {
            let is_worker = mode == "--worker";
            if !is_worker && mode != "--broker" {
                return std::process::ExitCode::from(2);
            }
            if let Err(error) = configure_loader() {
                if is_worker {
                    std::process::exit(worker_exit::encode(worker_exit::Stage::DllPolicy, &error));
                }
                return std::process::ExitCode::from(2);
            }
            let result = if is_worker {
                let mut stage = worker_exit::Stage::WorkerToken;
                match worker(id, &mut stage) {
                    Err(error) => std::process::exit(worker_exit::encode(stage, &error)),
                    ok => ok,
                }
            } else {
                broker(id)
            };
            return if matches!(result, Ok(true)) {
                std::process::ExitCode::SUCCESS
            } else {
                std::process::ExitCode::from(1)
            };
        }
    }
    std::process::ExitCode::from(2)
}

#[cfg(windows)]
use objects::{Error, Result};
#[cfg(windows)]
use protocol::{FirstError, Target, WorkerFrame};
#[cfg(windows)]
use std::{
    collections::BTreeMap,
    time::{Duration, Instant},
};

#[cfg(windows)]
fn configure_loader() -> Result<()> {
    native_loader::configure_loader().map_err(|error| Error {
        code: error.code,
        winerror: error.winerror,
    })
}

#[cfg(windows)]
fn worker(channel_id: &str, stage: &mut worker_exit::Stage) -> Result<bool> {
    use worker_exit::Stage;
    *stage = Stage::WorkerToken;
    let me = identity::Process::open(std::process::id())?;
    if !me.principal.elevated
        || me.principal.restricted
        || me.principal.app_container
        || me.principal.session == 0
    {
        return Err("workspace_administrator_required".into());
    }
    *stage = Stage::PipeCreate;
    let mut pipe = transport::Pipe::create(channel_id)?;
    let handshake = Instant::now() + Duration::from_secs(20);
    *stage = Stage::PipeAccept;
    pipe.accept(handshake)?;
    *stage = Stage::Hello;
    let WorkerFrame::Hello {
        launch,
        channel_id: received,
    } = pipe.receive(handshake)?
    else {
        return Err("workspace_invalid_frame".into());
    };
    if received != channel_id {
        return Err("workspace_invalid_channel".into());
    }
    let broker = identity::authenticated_client(pipe.handle(), |value| *stage = value)?;
    if broker.principal.session != me.principal.session {
        return Err("workspace_caller_identity_unverified".into());
    }
    let trust = identity::VerifiedLaunch::attest(&broker, &launch, |value| *stage = value)?;
    *stage = Stage::HostIdentity;
    let sid = image_security::host_user(identity::handle(&trust.host.handle))?;
    *stage = Stage::WorkerImage;
    let _worker_image =
        image_security::verify_image(identity::handle(&me.handle), &sid, &trust.image)?;
    if _worker_image.sha256 != launch.helper_sha256 {
        return Err("workspace_image_untrusted".into());
    }
    let mut run = || -> Result<operation::Outcome> {
        let supply = protocol::Supply::open(&trust, &launch.request_id)?;
        let root = supply.bind_root(&trust)?;
        let selected = supply.ticket.selected_bindings()?;
        let actors = identity::sandbox_owners()?;
        let auth = operation::Authorization {
            session_key: &supply.ticket.session_key,
            root: supply.ticket.root_binding.native()?,
            host_sid: &trust.host.principal.sid,
            original_sids: &actors,
            expires: supply.expires,
            selection: match supply.ticket.capability {
                protocol::Capability::Count => operation::Selection::Count,
                protocol::Capability::Delete => operation::Selection::Delete,
                protocol::Capability::Read => operation::Selection::Read(&selected),
            },
        };
        Ok(operation::maintain(
            &root,
            &auth,
            &mut transport::WorkerJournal {
                pipe: &mut pipe,
                broker: &broker,
                supply: &supply,
                trust: &trust,
                nonce: &launch.nonce,
                consent: transport::PlanConsent::Pending,
            },
        ))
    };
    let (changed_count, error) = match run() {
        Ok(outcome) => (
            outcome.changed.len() as u32,
            outcome.first_error.map(|(path, e)| FirstError {
                code: e.code.to_owned(),
                relative_path: Some(path),
                winerror: e.winerror,
            }),
        ),
        Err(e) => (
            0,
            Some(FirstError {
                code: e.code.to_owned(),
                relative_path: None,
                winerror: e.winerror,
            }),
        ),
    };
    let complete = error.is_none();
    *stage = Stage::FinalReply;
    pipe.send(
        &WorkerFrame::Finished {
            complete,
            changed_count,
            error,
        },
        Instant::now() + settlement::FINAL_DELIVERY,
    )?;
    Ok(complete)
}

#[cfg(windows)]
struct Dispatch {
    worker: Option<identity::LaunchedWorker>,
    resource: &'static str,
    pending: Option<Target>,
    cancelled_write_intent: bool,
}

#[cfg(windows)]
fn broker(id: &str) -> Result<bool> {
    use serde_json::json;
    let me = identity::Process::open(std::process::id())?;
    if !me.principal.ordinary() {
        return Err("workspace_host_identity_required".into());
    }
    let parent = identity::parent_of(&me)?;
    if parent.principal != me.principal {
        return Err("workspace_caller_identity_unverified".into());
    }
    let hello = Instant::now() + Duration::from_secs(5);
    let mut pipe = transport::Pipe::connect_host(id, hello)?;
    identity::match_server(pipe.handle(), &parent)?;
    let launch: protocol::Launch = pipe.receive(hello)?;
    launch.validate(id)?;
    let trust = identity::VerifiedLaunch::attest(&me, &launch, |_| {})?;
    let supply = protocol::Supply::open(&trust, id)?;
    let mut host = transport::HostLink {
        pipe,
        launch: &launch,
        ticket: &supply.ticket,
        sequence: 0,
        changed: 0,
        expires: supply.expires,
    };
    let mut dispatch = Dispatch {
        worker: None,
        resource: "not_created",
        pending: None,
        cancelled_write_intent: false,
    };
    // Keep the ordinary host root pin until the original elevated process is
    // settled. Changed/missing roots get a terminal result before any UAC.
    let root = host
        .event("broker_ready", "running", json!({}))
        .and_then(|()| supply.bind_root(&trust));
    let outcome = match root.as_ref() {
        Ok(_) => broker_attempt(&trust, &supply, &mut host, &mut dispatch),
        Err(error) => Err(error.clone()),
    };
    let lost_worker_reply = outcome.is_err();
    let mut first_error = match outcome {
        Ok(value) => value,
        Err(e) => Some(FirstError {
            code: e.code.to_owned(),
            relative_path: None,
            winerror: e.winerror,
        }),
    };
    let mut extra = json!({});
    let mut exit_code = None;
    if let Some(process) = &dispatch.worker {
        let deadline = Instant::now() + settlement::WORKER_EXIT_WAIT;
        while !process.closed() && Instant::now() < deadline {
            std::thread::sleep(Duration::from_millis(20));
        }
        dispatch.resource = if process.closed() {
            "closed"
        } else {
            "unknown"
        };
        extra["worker_pid"] = json!(process.pid);
        extra["worker_creation"] = json!(process.creation);
        if process.closed() {
            match process.exit_status() {
                Ok(code) => {
                    exit_code = Some(code);
                    if lost_worker_reply {
                        if let Some(detail) = first_error
                            .as_ref()
                            .and_then(|error| worker_exit::underlying(error, code))
                        {
                            first_error = Some(detail);
                        }
                    }
                }
                Err(error) => {
                    first_error.get_or_insert(FirstError {
                        code: error.code.to_owned(),
                        relative_path: None,
                        winerror: error.winerror,
                    });
                }
            }
        }
    }
    let status = if dispatch.resource == "unknown" || dispatch.pending.is_some() {
        "requires_reconciliation"
    } else if first_error.is_none() && exit_code == Some(0) {
        "applied"
    } else if host.changed > 0 {
        "partial"
    } else if !dispatch.cancelled_write_intent
        && first_error.as_ref().is_some_and(|e| {
            matches!(
                e.code.as_str(),
                "workspace_cancelled" | "workspace_elevation_cancelled"
            )
        })
    {
        "cancelled"
    } else {
        "failed"
    };
    extra["worker_state"] = json!(dispatch.resource);
    extra["first_error"] = if status == "applied" {
        serde_json::Value::Null
    } else {
        json!(first_error.unwrap_or(FirstError {
            code: "workspace_worker_outcome_unverified".into(),
            relative_path: None,
            winerror: None
        }))
    };
    host.event("finished", status, extra)?;
    Ok(status == "applied")
}

#[cfg(all(windows, test))]
#[path = "workspace_maintenance/extension_tests.rs"]
mod extension_tests;

#[cfg(all(windows, test))]
mod launch_tests {
    use super::*;
    #[test]
    fn an_interrupted_dialog_is_not_a_user_denial_or_a_worker_failure() {
        let native = |code: &str| {
            Some(FirstError {
                code: code.into(),
                relative_path: None,
                winerror: None,
            })
        };
        let reason = Some("workspace_confirmation_unavailable");
        assert_eq!(
            settle_plan_interruption(native("workspace_cancelled"), reason, 0)
                .unwrap()
                .code,
            "workspace_confirmation_unavailable"
        );
        for (error, why, changes) in [
            ("workspace_cancelled", None, 0),
            ("workspace_cancelled", reason, 1),
            ("workspace_peer_closed", reason, 0),
        ] {
            assert_eq!(
                settle_plan_interruption(native(error), why, changes)
                    .unwrap()
                    .code,
                error
            );
        }
    }

    #[test]
    fn pre_authentication_failure_round_trips_through_original_process_handle() {
        use std::{
            os::windows::io::AsRawHandle,
            process::{Command, Stdio},
        };
        use windows::Win32::{Foundation::HANDLE, System::Threading::GetExitCodeProcess};
        const CHILD: &str = "AF_TEST_WORKSPACE_EARLY_EXIT_CHILD";
        if std::env::var_os(CHILD).is_some() {
            let mut stage = worker_exit::Stage::WorkerToken;
            let me = identity::Process::open(std::process::id()).unwrap();
            assert!(me.principal.ordinary(), "ordinary test process required");
            let error = worker("7ad57d95cca846ef89feef2c11ab7d3c", &mut stage).unwrap_err();
            std::process::exit(worker_exit::encode(stage, &error));
        }
        let mut child=Command::new(std::env::current_exe().unwrap())
            .args(["--exact","launch_tests::pre_authentication_failure_round_trips_through_original_process_handle"])
            .env(CHILD,"1").stdin(Stdio::null()).stdout(Stdio::null()).spawn().unwrap();
        child.wait().unwrap();
        let mut code = 0;
        unsafe {
            GetExitCodeProcess(HANDLE(child.as_raw_handle()), &mut code).unwrap();
        }
        let lost = FirstError {
            code: "workspace_native_io".into(),
            winerror: Some(109),
            relative_path: None,
        };
        let cause = worker_exit::underlying(&lost, code).unwrap();
        assert_eq!(cause.code, "workspace_worker_token_administrator_required");
        assert_eq!(cause.winerror, None);
    }
    #[test]
    fn low_process_and_forged_launch_cannot_enter_worker_or_broker() {
        let me = identity::Process::open(std::process::id()).unwrap();
        assert!(
            me.principal.ordinary(),
            "this no-elevation check requires an ordinary test runner"
        );
        let id = "7ad57d95cca846ef89feef2c11ab7d3c";
        assert_eq!(
            worker(id, &mut worker_exit::Stage::WorkerToken)
                .unwrap_err()
                .code,
            "workspace_administrator_required"
        );
        let forged = protocol::Launch {
            kind: "launch".into(),
            request_id: id.into(),
            nonce: "a".repeat(64),
            host_pid: me.pid,
            host_creation: me.creation,
            host_sha256: "b".repeat(64),
            helper_sha256: "c".repeat(64),
            presentation: None,
        };
        assert!(matches!(
            identity::VerifiedLaunch::attest(&me, &forged, |_| {}),
            Err(Error {
                code: "workspace_caller_identity_unverified",
                ..
            })
        ));
    }
}

#[cfg(windows)]
fn broker_attempt(
    trust: &identity::VerifiedLaunch,
    supply: &protocol::Supply,
    host: &mut transport::HostLink<'_>,
    dispatch: &mut Dispatch,
) -> Result<Option<FirstError>> {
    use rand::RngCore;
    use serde_json::json;
    host.event("awaiting_elevation", "running", json!({}))?;
    let mut random = [0u8; 16];
    rand::rngs::OsRng.fill_bytes(&mut random);
    random[6] = random[6] & 0x0f | 0x40;
    random[8] = random[8] & 0x3f | 0x80;
    let channel: String = random.iter().map(|b| format!("{b:02x}")).collect();
    if Instant::now() >= supply.expires {
        return Err("workspace_request_expired".into());
    }
    dispatch.resource = "unknown";
    let worker = match trust.request_worker(&channel) {
        Ok(worker) => worker,
        Err(error) => {
            if matches!(
                error.code,
                "workspace_elevation_cancelled"
                    | "workspace_elevation_not_started"
                    | "workspace_caller_identity_unverified"
                    | "workspace_peer_closed"
                    | "workspace_system_directory_unavailable"
            ) {
                dispatch.resource = "not_created";
            }
            return Err(error);
        }
    };
    let worker = dispatch.worker.insert(worker);
    host.event(
        "planning",
        "running",
        json!({"worker_pid":worker.pid,"worker_creation":worker.creation}),
    )?;
    let mut pipe = transport::Pipe::connect(&channel, supply.expires)?;
    worker.matches_server(pipe.handle())?;
    pipe.send(
        &WorkerFrame::Hello {
            launch: protocol::Launch {
                presentation: None,
                ..host.launch.clone()
            },
            channel_id: channel,
        },
        supply.expires,
    )?;
    let mut targets = Vec::new();
    let mut planned = BTreeMap::new();
    let mut decision_for_plan = None;
    let mut plan_interruption = None;
    let mut confirmed = false;
    loop {
        let frame = transport::next_worker_event(&mut pipe, supply.expires)?;
        match frame {
            WorkerFrame::PlanItem { target }
                if decision_for_plan.is_none() && targets.len() < 4096 =>
            {
                if target.relative_path.is_empty()
                    || target.relative_path.len() > 4096
                    || target.relative_path.split('/').count() > 32
                {
                    return Err("workspace_invalid_frame".into());
                }
                for part in target.relative_path.split('/') {
                    objects::component(part)?;
                }
                if planned
                    .insert(target.relative_path.clone(), target.binding.native()?)
                    .is_some()
                {
                    return Err("workspace_object_changed".into());
                }
                host.relay_plan_item(targets.len(), &target)?;
                targets.push(target);
            }
            WorkerFrame::Plan { count, digest }
                if decision_for_plan.is_none()
                    && count as usize == targets.len()
                    && protocol::plan_digest(&targets)? == digest =>
            {
                match host.plan_decision(count, &digest) {
                    Ok(decision) => {
                        decision_for_plan = Some((digest, decision.decision));
                        pipe.send(&WorkerFrame::PlanDecision(decision), supply.expires)?;
                    }
                    Err(error)
                        if matches!(
                            error.code,
                            "workspace_confirmation_unavailable"
                                | "workspace_confirmation_expired"
                                | "workspace_admin_requester_closed"
                                | "workspace_plan_unconfirmed"
                        ) =>
                    {
                        decision_for_plan = Some((digest, protocol::Choice::Denied));
                        plan_interruption = Some(error.code);
                        pipe.send(&WorkerFrame::Cancel, supply.expires)?;
                    }
                    Err(error)
                        if Instant::now() >= supply.expires
                            && matches!(
                                error.code,
                                "workspace_request_expired" | "workspace_channel_timeout"
                            ) =>
                    {
                        // The worker has its own cutoff. Drain its terminal evidence
                        // without sending any late authorization.
                        decision_for_plan = Some((digest, protocol::Choice::Denied));
                    }
                    Err(error) => return Err(error),
                }
            }
            WorkerFrame::Confirmed { digest }
                if !confirmed
                    && matches!(decision_for_plan.as_ref(), Some((approved, protocol::Choice::Approved)) if approved == &digest) =>
            {
                confirmed = true;
            }
            WorkerFrame::BeforeChange { target } if confirmed && dispatch.pending.is_none() => {
                if planned.remove(&target.relative_path) != Some(target.binding.native()?) {
                    return Err("workspace_object_changed".into());
                }
                // Once sent, the coordinator may have persisted this intent
                // even if the reply is lost. Keep it until the worker settles.
                dispatch.pending = Some(target.clone());
                match host.event("before_change", "running", json!({"target":target})) {
                    Ok(()) => {
                        pipe.send(&WorkerFrame::Ack, supply.expires)?;
                    }
                    Err(error) if error.code == "workspace_cancelled" => {
                        dispatch.cancelled_write_intent = true;
                        pipe.send(&WorkerFrame::Cancel, supply.expires)?;
                    }
                    Err(error) => return Err(error),
                }
            }
            WorkerFrame::Changed { target } if dispatch.pending.as_ref() == Some(&target) => {
                host.changed += 1;
                host.event("changed", "running", json!({"target":target}))?;
                dispatch.pending = None;
                pipe.send(
                    &WorkerFrame::Ack,
                    settlement::worker_reports_until(supply.expires),
                )?;
            }
            WorkerFrame::Finished {
                complete,
                changed_count,
                error,
            } if changed_count == host.changed && complete == error.is_none() => {
                if complete && (!confirmed || dispatch.pending.is_some() || !planned.is_empty()) {
                    return Err("workspace_worker_outcome_unverified".into());
                }
                // A final error from the qualified worker includes every
                // accepted write. An unacknowledged pending item was not applied.
                dispatch.pending = None;
                return Ok(settle_plan_interruption(
                    error,
                    plan_interruption,
                    changed_count,
                ));
            }
            _ => return Err("workspace_invalid_frame".into()),
        }
    }
}

#[cfg(windows)]
fn settle_plan_interruption(
    error: Option<FirstError>,
    interruption: Option<&'static str>,
    changed_count: u32,
) -> Option<FirstError> {
    if changed_count == 0
        && error
            .as_ref()
            .is_some_and(|e| e.code == "workspace_cancelled")
    {
        if let Some(reason) = interruption {
            // The coordinator couldn't obtain a choice. Preserve its reason once
            // the authenticated worker acknowledges cancellation with zero effects.
            return Some(FirstError {
                code: reason.to_owned(),
                relative_path: None,
                winerror: None,
            });
        }
    }
    error
}
