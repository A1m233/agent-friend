use super::{
    consent::{self, Decision, Items, UserConfirmation},
    image_security::{self as security, Check, Pins},
    pipe::HostPipe,
    protocol::{identifier, request_id, Event, Progress, Ticket},
    settlement, LaunchResult,
};
use rand::{rngs::OsRng, RngCore};
use serde_json::json;
use sha2::{Digest, Sha256};
use std::{
    fs::{self, File, OpenOptions},
    io::{Read, Write},
    os::windows::{
        fs::OpenOptionsExt,
        io::{FromRawHandle, OwnedHandle},
        process::CommandExt,
    },
    path::{Path, PathBuf},
    process::{Child, Command, Stdio},
    thread,
    time::{Duration, Instant, SystemTime, UNIX_EPOCH},
};
use windows::Win32::{
    Foundation::{HANDLE, WAIT_OBJECT_0},
    Security::{TOKEN_IMPERSONATE, TOKEN_QUERY},
    System::{
        Com::CoTaskMemFree,
        Threading::{
            GetCurrentProcess, OpenProcess, OpenProcessToken, WaitForSingleObject,
            PROCESS_QUERY_LIMITED_INFORMATION, PROCESS_SYNCHRONIZE,
        },
    },
    UI::Shell::{FOLDERID_RoamingAppData, SHGetKnownFolderPath, KF_FLAG_DONT_VERIFY},
};

#[cfg(workspace_maintenance_embedded)]
const HELPER: &[u8] = include_bytes!(concat!(env!("OUT_DIR"), "/workspace-maintenance.bin"));
#[cfg(not(workspace_maintenance_embedded))]
const HELPER: &[u8] = &[];
const HELPER_NAME: &str = "agent-friend-workspace-maintenance.exe";
const AUDIT: &str = "workspace_admin_audit_unavailable";
const UNAVAILABLE: &str = "workspace_admin_host_unqualified";

pub(super) fn now_ms() -> Check<u64> {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map_err(|_| UNAVAILABLE)?
        .as_millis()
        .try_into()
        .map_err(|_| UNAVAILABLE)
}

fn state_root() -> Check<PathBuf> {
    let mut raw = HANDLE::default();
    unsafe {
        OpenProcessToken(
            GetCurrentProcess(),
            TOKEN_QUERY | TOKEN_IMPERSONATE,
            &mut raw,
        )
    }
    .map_err(|_| UNAVAILABLE)?;
    let token = unsafe { OwnedHandle::from_raw_handle(raw.0) };
    let folder = unsafe {
        SHGetKnownFolderPath(
            &FOLDERID_RoamingAppData,
            KF_FLAG_DONT_VERIFY,
            Some(security::handle(&token)),
        )
    }
    .map_err(|_| UNAVAILABLE)?;
    let value = unsafe { folder.to_string() };
    unsafe {
        CoTaskMemFree(Some(folder.0.cast()));
    }
    let profile = crate::install_contract::embedded_profile().map_err(|_| UNAVAILABLE)?;
    let expected = PathBuf::from(value.map_err(|_| UNAVAILABLE)?).join(profile.data_namespace);
    let selected = crate::paths::user_data_dir();
    if selected != expected {
        return Err("workspace_admin_wrong_profile");
    }
    Ok(selected.join("workspace-state"))
}

fn private_dir(
    pins: &mut Pins,
    parent: &Path,
    name: &str,
    sid: &str,
    exclusive: bool,
) -> Check<PathBuf> {
    let path = parent.join(name);
    match fs::create_dir(&path) {
        Ok(()) => (),
        Err(e) if !exclusive && e.kind() == std::io::ErrorKind::AlreadyExists => (),
        _ => return Err("workspace_admin_staging_unavailable"),
    }
    pins.private_directory(&path, sid)?;
    Ok(path)
}

fn append(log: &mut File, record: &impl serde::Serialize) -> Check<()> {
    let mut line = serde_json::to_vec(record).map_err(|_| AUDIT)?;
    line.push(b'\n');
    log.write_all(&line)
        .and_then(|_| log.sync_all())
        .map_err(|_| AUDIT)
}

struct Admission {
    ticket: Ticket,
    log: File,
    state: PathBuf,
    pins: Pins,
    sid: String,
    source: security::VerifiedHost,
    _receipt: File,
    _ticket_file: File,
}

fn ticket_for_claim(bytes: &[u8], request: &str) -> Check<Ticket> {
    let ticket: Ticket =
        serde_json::from_slice(bytes).map_err(|_| "workspace_admin_invalid_ticket")?;
    if ticket.schema_version != 1
        || ticket.request_id != request
        || ticket.attempt == 0
        || !identifier(&ticket.operation_id)
    {
        return Err("workspace_admin_invalid_ticket");
    }
    // Never claim a leftover accounting ticket. An unclaimed ticket will
    // expire through the existing Bridge journal without starting a worker.
    if ticket.scope.capability == consent::Capability::Count {
        return Err("workspace_admin_ineligible");
    }
    Ok(ticket)
}

impl Admission {
    fn claim(
        request: &str,
        qualified: QualifiedHost,
        requester_live: &impl Fn() -> bool,
    ) -> Check<Self> {
        if !request_id(request) {
            return Err("workspace_admin_invalid_request");
        }
        let QualifiedHost {
            sid,
            state,
            mut pins,
            source,
            receipt,
        } = qualified;
        let ticket_file = pins.image(
            &state.join("admin-requests").join(format!("{request}.json")),
            &sid,
        )?;
        let mut bytes = Vec::new();
        (&ticket_file)
            .take(65537)
            .read_to_end(&mut bytes)
            .map_err(|_| "workspace_admin_invalid_ticket")?;
        if bytes.len() > 65536 {
            return Err("workspace_admin_invalid_ticket");
        }
        let ticket = ticket_for_claim(&bytes, request)?;
        ticket_remaining_ms(&ticket, now_ms()?)?;
        if !requester_live() {
            return Err("workspace_admin_requester_closed");
        }
        let results = private_dir(&mut pins, &state, "admin-results", &sid, false)?;
        let host_creation = security::created_at(unsafe { GetCurrentProcess() })?;
        // The bridge can win the same CREATE_NEW after a never-dispatched ticket expires.
        let mut log = OpenOptions::new()
            .write(true)
            .create_new(true)
            .share_mode(1)
            .open(results.join(format!("{request}.jsonl")))
            .map_err(|e| {
                if e.kind() == std::io::ErrorKind::AlreadyExists {
                    "workspace_admin_already_claimed"
                } else {
                    AUDIT
                }
            })?;
        security::check_private_file(&log, &sid)?;
        append(
            &mut log,
            &json!({"kind":"host_started","schema_version":1,"request_id":request,
            "operation_id":ticket.operation_id,"attempt":ticket.attempt,
            "host_pid":std::process::id(),"host_creation":host_creation,
            "uptime_ms":unsafe{windows::Win32::System::SystemInformation::GetTickCount64()}}),
        )?;
        Ok(Self {
            ticket,
            log,
            state,
            pins,
            sid,
            source,
            _receipt: receipt,
            _ticket_file: ticket_file,
        })
    }
}

#[derive(Default)]
struct Resources {
    broker: Option<Child>,
    broker_born: Option<u64>,
    worker: Option<(u32, u64)>,
    elevation: bool,
    final_worker_state: Option<String>,
    code_path: Option<PathBuf>,
    image: Option<File>,
    worker_handle: Option<OwnedHandle>,
}

impl Resources {
    fn worker_state(&self) -> &str {
        self.final_worker_state
            .as_deref()
            .unwrap_or(if self.elevation {
                "unknown"
            } else {
                "not_created"
            })
    }
    fn wait_broker(&mut self) -> bool {
        let Some(child) = self.broker.as_mut() else {
            return true;
        };
        let deadline = Instant::now() + Duration::from_secs(5);
        loop {
            match child.try_wait() {
                Ok(Some(_)) => return true,
                Ok(None) if Instant::now() < deadline => thread::sleep(Duration::from_millis(20)),
                _ => return false,
            }
        }
    }
}

pub(super) fn run(
    request: &str,
    qualified: QualifiedHost,
    presentation: Option<super::presentation::Presentation>,
    gui: &impl UserConfirmation,
) -> LaunchResult {
    let mut admission = match Admission::claim(request, qualified, &|| gui.live()) {
        Ok(a) => a,
        Err(e) => {
            return LaunchResult::new(
                request,
                if e == "workspace_admin_already_claimed" {
                    "requires_reconciliation"
                } else {
                    "unavailable"
                },
                Some(e),
            )
        }
    };
    let mut resources = Resources::default();
    let native = launch(&mut admission, &mut resources, presentation, gui);
    let closed = resources.wait_broker();
    let worker_state = resources.worker_state().to_owned();
    let (mut status, mut code) = match &native {
        Ok(event) => (
            event.status.as_str(),
            event.first_error.as_ref().map(|f| f.code.as_str()),
        ),
        Err(e) if resources.broker.is_none() => ("unavailable", Some(*e)),
        Err(e) => ("requires_reconciliation", Some(*e)),
    };
    if !closed || worker_state == "unknown" {
        status = "requires_reconciliation";
        code = Some("workspace_admin_resources_unverified");
    } else if status == "applied"
        && !resources
            .broker
            .as_mut()
            .and_then(|p| p.try_wait().ok().flatten())
            .is_some_and(|s| s.success())
    {
        status = "requires_reconciliation";
        code = Some("workspace_admin_broker_exit_unverified");
    }
    let terminal = json!({"kind":"host_finished","schema_version":1,"request_id":request,
        "operation_id":admission.ticket.operation_id,"attempt":admission.ticket.attempt,"status":status,"error_code":code,
        "broker_closed":closed,"broker_pid":resources.broker.as_ref().map(Child::id),"broker_creation":resources.broker_born,
        "worker_state":worker_state,"worker_pid":resources.worker.map(|w|w.0),"worker_creation":resources.worker.map(|w|w.1)});
    if append(&mut admission.log, &terminal).is_err() {
        return LaunchResult::new(request, "requires_reconciliation", Some(AUDIT));
    }
    if closed && worker_state != "unknown" {
        drop(resources.image.take());
        if let Some(path) = resources.code_path.take() {
            // All objects were created under the exclusive, host-private request directory.
            // Never delete recursively, and never remove files at an unrecognised name.
            let _ = fs::remove_file(&path);
            if let Some(parent) = path.parent() {
                if admission.pins.release_directory(parent).is_ok() {
                    let _ = fs::remove_dir(parent);
                }
            }
        }
    }
    LaunchResult::new(request, status, code)
}

fn qualified_host(sid: &str, pins: &mut Pins) -> Check<(security::VerifiedHost, File)> {
    if HELPER.len() < 4096 || !HELPER.starts_with(b"MZ") {
        return Err(UNAVAILABLE);
    }
    let (identity, identity_sha) = crate::install_contract::embedded_identity()
        .map_err(|_| UNAVAILABLE)?
        .ok_or(UNAVAILABLE)?;
    let profile = option_env!("AGENT_FRIEND_INSTALL_PROFILE_JSON").ok_or(UNAVAILABLE)?;
    let expected = security::registered_host_image(sid, profile)?;
    let profile_info = crate::install_contract::embedded_profile().map_err(|_| UNAVAILABLE)?;
    if identity.profile_id != profile_info.profile_id || identity.build_id.is_empty() {
        return Err(UNAVAILABLE);
    }
    let host = security::verify_host(unsafe { GetCurrentProcess() }, sid, &expected)?;
    // The existing activation receipt binds the running shell version to the active
    // installation. Its contents alone do not establish the installation's provenance.
    let active = expected
        .parent()
        .ok_or(UNAVAILABLE)?
        .join(crate::install_contract::ACTIVE_INSTALL_FILE);
    let mut bytes = Vec::new();
    let receipt_file = pins.image(&active, sid)?;
    (&receipt_file)
        .take(65537)
        .read_to_end(&mut bytes)
        .map_err(|_| UNAVAILABLE)?;
    if bytes.len() > 65536 {
        return Err(UNAVAILABLE);
    }
    let receipt: crate::install_contract::ActiveInstallReceipt =
        serde_json::from_slice(&bytes).map_err(|_| UNAVAILABLE)?;
    if receipt.schema_version != 1
        || receipt.profile_id != identity.profile_id
        || receipt.build_id != identity.build_id
        || receipt.build_identity_sha256 != identity_sha
    {
        return Err(UNAVAILABLE);
    }
    Ok((host, receipt_file))
}

pub(super) struct QualifiedHost {
    sid: String,
    state: PathBuf,
    pins: Pins,
    source: security::VerifiedHost,
    receipt: File,
}

pub(super) fn qualify() -> Check<QualifiedHost> {
    let sid = security::host_user(unsafe { GetCurrentProcess() })?;
    let mut pins = Pins::default();
    let (source, receipt) = qualified_host(&sid, &mut pins)?;
    let state = state_root()?;
    pins.workspace_state(&state, &sid)?;
    Ok(QualifiedHost {
        sid,
        state,
        pins,
        source,
        receipt,
    })
}

fn ticket_remaining_ms(ticket: &Ticket, now: u64) -> Check<u64> {
    ticket
        .expires_at_ms
        .checked_sub(now)
        .filter(|ms| (1..=120_000).contains(ms))
        .ok_or("workspace_admin_ticket_expired")
}

// Only these frames confer permission to begin another externally visible
// action. In particular, "changed" must still be recorded after disconnect.
fn may_acknowledge(phase: &str, expires: Instant, requester_live: &impl Fn() -> bool) -> bool {
    if settlement::effect_or_terminal(phase) {
        return true;
    }
    Instant::now() < expires
        && (!matches!(
            phase,
            "awaiting_elevation" | "awaiting_confirmation" | "before_change"
        ) || requester_live())
}

fn launch(
    a: &mut Admission,
    r: &mut Resources,
    presentation: Option<super::presentation::Presentation>,
    gui: &impl UserConfirmation,
) -> Check<Event> {
    ticket_remaining_ms(&a.ticket, now_ms()?)?;
    if !gui.live() {
        return Err("workspace_admin_requester_closed");
    }
    let host = unsafe { GetCurrentProcess() };
    let code = private_dir(&mut a.pins, &a.state, "admin-code", &a.sid, false)?;
    let dest =
        private_dir(&mut a.pins, &code, &a.ticket.request_id, &a.sid, true)?.join(HELPER_NAME);
    let mut output = OpenOptions::new()
        .create_new(true)
        .write(true)
        .share_mode(0)
        .open(&dest)
        .map_err(|_| UNAVAILABLE)?;
    r.code_path = Some(dest.clone());
    output
        .write_all(HELPER)
        .and_then(|_| output.sync_all())
        .map_err(|_| UNAVAILABLE)?;
    drop(output);
    let mut image = a.pins.image(&dest, &a.sid)?;
    let helper_sha = format!("{:x}", Sha256::digest(HELPER));
    if security::digest(&mut image)? != helper_sha {
        return Err(UNAVAILABLE);
    }
    let host_sha = &a.source.sha256;
    r.image = Some(image);
    let mut pipe = HostPipe::create(&a.ticket.request_id, &a.sid)?;
    let mut random = [0u8; 32];
    OsRng.try_fill_bytes(&mut random).map_err(|_| UNAVAILABLE)?;
    let nonce: String = random.iter().map(|b| format!("{b:02x}")).collect();
    let remaining = ticket_remaining_ms(&a.ticket, now_ms()?)?;
    let deadline = Instant::now() + Duration::from_millis(remaining);
    let child = Command::new(&dest)
        .arg("--broker")
        .arg(&a.ticket.request_id)
        .current_dir(dest.parent().ok_or(UNAVAILABLE)?)
        .creation_flags(0x0800_0000)
        .stdin(Stdio::null())
        .stdout(Stdio::null())
        .stderr(Stdio::null())
        .spawn()
        .map_err(|_| "workspace_admin_broker_start_failed")?;
    r.broker = Some(child);
    let broker = r.broker.as_mut().ok_or(UNAVAILABLE)?;
    let born = security::created_at(security::handle(broker))?;
    r.broker_born = Some(born);
    append(
        &mut a.log,
        &json!({"kind":"broker_started","schema_version":1,"request_id":a.ticket.request_id,
        "operation_id":a.ticket.operation_id,"attempt":a.ticket.attempt,"broker_pid":broker.id(),"broker_creation":born}),
    )?;
    pipe.connect(broker, born, deadline)?;
    if !gui.live() {
        return Err("workspace_admin_requester_closed");
    }
    if presentation.is_some() {
        super::presentation::handoff(security::handle(broker));
    }
    pipe.send(
        &json!({"kind":"launch","request_id":a.ticket.request_id,"nonce":nonce,
        "host_pid":std::process::id(),"host_creation":security::created_at(host)?,
        "host_sha256":host_sha,"helper_sha256":helper_sha,"presentation":presentation}),
    )?;
    receive_broker_events(&mut pipe, r, &a.ticket, &mut a.log, &nonce, deadline, gui)
}

fn receive_broker_events(
    pipe: &mut HostPipe,
    r: &mut Resources,
    ticket: &Ticket,
    log: &mut File,
    nonce: &str,
    deadline: Instant,
    gui: &impl UserConfirmation,
) -> Check<Event> {
    #[derive(serde::Deserialize)]
    #[serde(rename_all = "snake_case")]
    enum ItemKind {
        PlanItem,
    }
    #[derive(serde::Deserialize)]
    #[serde(deny_unknown_fields)]
    struct BrokerItem {
        kind: ItemKind,
        request_id: String,
        operation_id: String,
        attempt: u32,
        nonce: String,
        index: usize,
        target: super::protocol::Target,
    }
    #[derive(serde::Deserialize)]
    #[serde(untagged)]
    enum Incoming {
        Item(BrokerItem),
        Event(Event),
    }
    let broker = r.broker.as_mut().ok_or(UNAVAILABLE)?;
    let mut progress = Progress::default();
    let mut items = Items::default();
    let mut approved: Option<std::collections::HashSet<super::protocol::Target>> = None;
    let mut permitted_write = None;
    let reports_until = settlement::broker_reports_until(deadline);
    loop {
        let awaiting_uac = r.elevation && r.worker.is_none();
        let receive_until = if awaiting_uac {
            pipe.wait_for_uac_outcome(broker)?;
            reports_until.max(Instant::now() + settlement::FINAL_DELIVERY)
        } else {
            reports_until
        };
        let incoming = pipe.receive(broker, receive_until)?;
        if awaiting_uac && Instant::now() >= reports_until {
            let Incoming::Event(ref event) = incoming else {
                return Err("workspace_admin_resources_unverified");
            };
            let frame = serde_json::to_value(event).map_err(|_| "workspace_admin_invalid_event")?;
            if !settlement::is_unstarted_uac_cancellation(&frame) {
                return Err("workspace_admin_resources_unverified");
            }
        }
        let event = match incoming {
            Incoming::Item(item) => {
                let ItemKind::PlanItem = item.kind;
                if !progress.collecting_plan()
                    || item.request_id != ticket.request_id
                    || item.operation_id != ticket.operation_id
                    || item.attempt != ticket.attempt
                    || item.nonce != nonce
                    || Instant::now() >= deadline
                    || !gui.live()
                {
                    return Err(consent::INVALID);
                }
                items.add(item.index, item.target)?;
                pipe.send(&json!({"kind":"item_received","request_id":ticket.request_id,"nonce":nonce,"index":item.index}))?;
                continue;
            }
            Incoming::Event(event) => event,
        };
        progress.accept(ticket, &event)?;
        if event.phase == "changed" && permitted_write.take().as_ref() != event.target.as_ref() {
            return Err("workspace_admin_unverified_change");
        }
        if event.phase == "finished"
            && event.status == "applied"
            && !approved.as_ref().is_some_and(|left| left.is_empty())
        {
            return Err(consent::INVALID);
        }
        if let (Some(pid), Some(time)) = (event.worker_pid, event.worker_creation) {
            if r.worker.is_some_and(|known| known != (pid, time)) {
                return Err("workspace_admin_worker_changed");
            }
            if r.worker.is_none() {
                // A different administrator's token can deny this low process a handle.
                // In that case the authenticated broker retains the actual runas handle.
                if let Ok(raw) = unsafe {
                    OpenProcess(
                        PROCESS_SYNCHRONIZE | PROCESS_QUERY_LIMITED_INFORMATION,
                        false,
                        pid,
                    )
                } {
                    let held = unsafe { OwnedHandle::from_raw_handle(raw.0) };
                    if security::created_at(security::handle(&held))? != time {
                        return Err("workspace_admin_worker_changed");
                    }
                    r.worker_handle = Some(held);
                }
                r.worker = Some((pid, time));
            }
        }
        if event.phase == "finished"
            && event.worker_state.as_deref() == Some("closed")
            && r.worker_handle.as_ref().is_some_and(
                |w| unsafe { WaitForSingleObject(security::handle(w), 0) } != WAIT_OBJECT_0,
            )
        {
            return Err("workspace_admin_resources_unverified");
        }
        if event.phase == "finished"
            && (event.worker_state.as_deref() == Some("not_created") && r.worker.is_some()
                || event.status == "applied" && event.worker_state.as_deref() != Some("closed"))
        {
            return Err("workspace_admin_resources_unverified");
        }
        append(log, &event)?;
        if event.phase == "awaiting_confirmation" {
            let (plan, members) = std::mem::take(&mut items).bind(
                ticket,
                event.plan_count,
                event.plan_sha256.as_deref(),
            )?;
            let ready = || {
                if Instant::now() >= deadline {
                    Err("workspace_confirmation_expired")
                } else if !gui.live() {
                    Err("workspace_admin_requester_closed")
                } else {
                    Ok(())
                }
            };
            match ready().and_then(|_| gui.choose(&plan, deadline)).and_then(|choice|ready().map(|_|choice)) {
            Ok(choice) => {
                pipe.send(&json!({"kind":"plan_decision","request_id":ticket.request_id,"nonce":nonce,"sequence":event.sequence,
                    "operation_id":ticket.operation_id,"attempt":ticket.attempt,"plan_sha256":plan.key.plan_sha256,"decision":choice}))?;
                if choice == Decision::Approved {
                    approved = Some(members);
                }
            }
            Err(code)=>pipe.send(&json!({"kind":"plan_interrupted","request_id":ticket.request_id,"nonce":nonce,"sequence":event.sequence,
                "operation_id":ticket.operation_id,"attempt":ticket.attempt,"plan_sha256":plan.key.plan_sha256,"reason":consent::Interruption::from_code(code)}))?,
            }
            continue;
        }
        if event.phase == "finished" {
            r.final_worker_state = event.worker_state.clone();
        }
        // Record completed effects and terminal evidence even after the GUI
        // is gone. No new elevation, confirmation or write permission follows
        // a closed GUI or a lost request connection.
        let permit = may_acknowledge(&event.phase, deadline, &|| gui.live())
            && (event.phase != "before_change"
                || approved
                    .as_mut()
                    .is_some_and(|left| event.target.as_ref().is_some_and(|t| left.remove(t))));
        if event.phase == "before_change" && permit {
            permitted_write = event.target.clone();
        }
        if event.phase == "awaiting_elevation" && permit {
            // A broken write can leave delivery uncertain.
            r.elevation = true;
        }
        pipe.send(&json!({"kind":if permit {"ack"} else {"cancel"},"request_id":ticket.request_id,"nonce":nonce,"sequence":event.sequence}))?;
        if event.phase == "finished" {
            return Ok(event);
        }
    }
}

#[cfg(test)]
#[path = "settlement_tests.rs"]
mod settlement_tests;

#[cfg(test)]
#[path = "state_pin_tests.rs"]
mod state_pin_tests;

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn count_ticket_cannot_be_claimed_for_a_new_launch() {
        let id = "a".repeat(32);
        let mut ticket = json!({
            "schema_version": 1, "request_id": id, "operation_id": "op",
            "attempt": 1, "expires_at_ms": 200_000, "session_id": "session",
            "session_key": format!("session-{:x}", Sha256::digest(b"session")),
            "root_binding": {"volume": 1, "file_id": "1".repeat(32)},
            "capability": "count", "selected": []
        });
        assert_eq!(
            ticket_for_claim(&serde_json::to_vec(&ticket).unwrap(), &id).err(),
            Some("workspace_admin_ineligible")
        );
        ticket["capability"] = json!("delete");
        assert!(ticket_for_claim(&serde_json::to_vec(&ticket).unwrap(), &id).is_ok());
        ticket["capability"] = json!("read");
        ticket["selected"] = json!([{
            "relative_path": "file.png", "binding": {"volume": 1, "file_id": "2".repeat(32)}
        }]);
        assert!(ticket_for_claim(&serde_json::to_vec(&ticket).unwrap(), &id).is_ok());
    }

    #[test]
    fn disconnection_revokes_each_new_permit_and_preserves_completed_effects() {
        let connected = std::cell::Cell::new(true);
        let live = || connected.get();
        let valid = Instant::now() + Duration::from_secs(3);
        assert!(may_acknowledge("awaiting_confirmation", valid, &live));
        assert!(may_acknowledge("before_change", valid, &live));
        connected.set(false);
        assert!(may_acknowledge("changed", valid, &live));
        for next in [
            "awaiting_elevation",
            "awaiting_confirmation",
            "before_change",
        ] {
            assert!(!may_acknowledge(next, valid, &live));
        }
        assert!(may_acknowledge("finished", valid, &live));
    }

    #[test]
    fn ticket_must_be_live_and_within_original_lifetime_to_claim() {
        let ticket = Ticket {
            schema_version: 1,
            request_id: "a".repeat(32),
            operation_id: "op".into(),
            attempt: 1,
            expires_at_ms: 200_000,
            scope: super::super::consent::test_scope(),
        };
        assert!(ticket_remaining_ms(&ticket, 79_999).is_err());
        assert_eq!(ticket_remaining_ms(&ticket, 80_000), Ok(120_000));
        assert!(ticket_remaining_ms(&ticket, 200_000).is_err());
        assert!(ticket_remaining_ms(&ticket, u64::MAX).is_err());
    }
}
