//! One authenticated request per early native process. The GUI only names
//! an already issued ticket. Admission and durable results belong to the
//! coordinator. The native desktop obtains one decision for the worker's
//! fixed plan; the worker independently enforces its ticket and objects.

use super::{
    consent::{self, Decision, DecisionKey, Interruption, Plan, UserConfirmation},
    coordinator_peer::{Endpoint, Presenter},
    image_security::{self as security, Check},
    native_loader,
    pipe::HostPipe,
    presentation::{handoff, Presentation},
    protocol::{identifier, request_id},
    windows_host, LaunchResult,
};
use rand::{rngs::OsRng, RngCore};
use serde::{Deserialize, Serialize};
use sha2::{Digest, Sha256};
use std::{
    cell::RefCell,
    os::windows::process::CommandExt,
    process::{Command, Stdio},
    time::{Duration, Instant},
};

pub(super) const MODE: &str = "--workspace-recovery-coordinator";
const INVALID: &str = "workspace_admin_invalid_frame";
const UNAVAILABLE: &str = "workspace_admin_host_unqualified";
const HANDSHAKE: Duration = Duration::from_secs(30);
// A ticket has at most 120 seconds remaining, followed by bounded cleanup.
const OUTCOME: Duration = Duration::from_secs(140);

#[derive(Serialize, Deserialize)]
#[serde(tag = "operation", rename_all = "snake_case", deny_unknown_fields)]
enum Request {
    Probe {},
    Start {
        request_id: String,
        #[serde(default, skip_serializing_if = "Option::is_none")]
        owner_hwnd: Option<u64>,
    },
}

impl Request {
    fn id(&self) -> &str {
        match self {
            Self::Probe {} => "",
            Self::Start { request_id, .. } => request_id,
        }
    }
    fn valid(&self) -> bool {
        match self {
            Self::Probe {} => true,
            Self::Start {
                request_id: id,
                owner_hwnd,
            } => request_id(id) && *owner_hwnd != Some(0),
        }
    }
    fn owner(&self) -> Option<u64> {
        match self {
            Self::Start { owner_hwnd, .. } => *owner_hwnd,
            Self::Probe {} => None,
        }
    }
    fn accepts_presentation(&self) -> bool {
        matches!(self, Self::Probe {}) || self.owner().is_some()
    }
}

#[derive(Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
struct Challenge {
    nonce: String,
    gui_creation: u64,
    coordinator_creation: u64,
    request: Request,
}
impl Challenge {
    fn matches(&self, gui: u64, coordinator: u64) -> bool {
        request_id(&self.nonce)
            && self.gui_creation == gui
            && self.coordinator_creation == coordinator
            && self.request.valid()
    }
}

#[derive(Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
struct Ready {
    nonce: String,
    error: Option<String>,
}

#[derive(Serialize, Deserialize)]
#[serde(rename_all = "snake_case", tag = "kind", deny_unknown_fields)]
enum Receipt {
    Dispatch {
        nonce: String,
    },
    Received {
        nonce: String,
    },
    PartReceived {
        nonce: String,
        request_id: String,
        index: u32,
    },
    Decision {
        nonce: String,
        key: DecisionKey,
        decision: Decision,
    },
    Abandoned {
        nonce: String,
        key: DecisionKey,
        reason: Interruption,
    },
}

#[derive(Serialize, Deserialize)]
#[serde(rename_all = "snake_case", tag = "kind", deny_unknown_fields)]
enum Notice {
    PlanPart {
        nonce: String,
        request_id: String,
        index: u32,
        text: String,
    },
    ShowPlan {
        nonce: String,
        key: DecisionKey,
        parts: u32,
        projection_sha256: String,
    },
    Outcome {
        nonce: String,
        result: LaunchResult,
    },
}

fn random_id() -> Check<String> {
    let mut bytes = [0; 16];
    OsRng.try_fill_bytes(&mut bytes).map_err(|_| UNAVAILABLE)?;
    Ok(format!("{:032x}", u128::from_be_bytes(bytes)))
}

pub(super) fn probe() -> Result<(), String> {
    route(Request::Probe {})
        .map(|_| ())
        .map_err(|failure| failure.code)
}

pub(super) fn start(id: &str, owner_hwnd: Option<u64>) -> LaunchResult {
    match route(Request::Start {
        request_id: id.into(),
        owner_hwnd,
    }) {
        Ok(Some(result)) => result,
        Err(failure) => LaunchResult::new(
            id,
            if failure.dispatched {
                "requires_reconciliation"
            } else {
                "unavailable"
            },
            Some(&failure.code),
        ),
        Ok(None) => LaunchResult::new(id, "requires_reconciliation", Some(INVALID)),
    }
}

struct RouteFailure {
    code: String,
    dispatched: bool,
}
impl From<&'static str> for RouteFailure {
    fn from(code: &'static str) -> Self {
        Self {
            code: code.into(),
            dispatched: false,
        }
    }
}

fn route(request: Request) -> Result<Option<LaunchResult>, RouteFailure> {
    if !request.valid() {
        return Err(INVALID.into());
    }
    if !request.accepts_presentation() {
        return Err("workspace_admin_chat_required".into());
    }
    let endpoint = Endpoint::current()?;
    let id = random_id()?;
    let mut pipe = HostPipe::for_coordinator(&id, endpoint.sid())?;
    let mut child = Command::new(&endpoint.installed)
        .args([MODE, &id])
        .current_dir(endpoint.installed.parent().ok_or(UNAVAILABLE)?)
        .creation_flags(0x0800_0000)
        .stdin(Stdio::null())
        .stdout(Stdio::null())
        .stderr(Stdio::null())
        .spawn()
        .map_err(|_| UNAVAILABLE)?;
    let born = security::created_at(security::handle(&child))?;
    let deadline = Instant::now() + HANDSHAKE;
    pipe.connect(&mut child, born, deadline)?;
    let _peer = endpoint.check_child(security::handle(&child))?;
    let challenge = Challenge {
        nonce: random_id()?,
        gui_creation: endpoint.creation,
        coordinator_creation: born,
        request,
    };
    pipe.send(&challenge)?;
    let ready: Ready = pipe.receive(&mut child, deadline)?;
    if ready.nonce != challenge.nonce || ready.error.as_deref().is_some_and(|e| !identifier(e)) {
        return Err(INVALID.into());
    }
    if let Some(error) = ready.error {
        pipe.send(&Receipt::Received {
            nonce: challenge.nonce,
        })?;
        return Err(RouteFailure {
            code: error,
            dispatched: false,
        });
    }
    if matches!(challenge.request, Request::Probe {}) {
        pipe.send(&Receipt::Received {
            nonce: challenge.nonce,
        })?;
        return Ok(None);
    }
    // Only this frame permits a qualified peer to claim the ticket. If its
    // delivery or the reply is uncertain the journal decides the outcome.
    let after_dispatch = |code: &'static str| RouteFailure {
        code: code.into(),
        dispatched: true,
    };
    let owner = Presentation::bind(challenge.request.owner().ok_or(INVALID)?, unsafe {
        windows::Win32::System::Threading::GetCurrentProcess()
    })?;
    handoff(security::handle(&child));
    pipe.send(&Receipt::Dispatch {
        nonce: challenge.nonce.clone(),
    })
    .map_err(after_dispatch)?;
    let request_id = challenge.request.id();
    let (result, approved) =
        present_until_finished(&mut pipe, &mut child, owner, request_id, &challenge.nonce)
            .map_err(after_dispatch)?;
    if result.request_id != request_id
        || result.schema_version != 1
        || (result.status == "applied" && !approved)
        || !matches!(
            result.status.as_str(),
            "applied"
                | "cancelled"
                | "failed"
                | "partial"
                | "unavailable"
                | "requires_reconciliation"
        )
        || result.error_code.as_deref().is_some_and(|e| !identifier(e))
    {
        return Err(after_dispatch(INVALID));
    }
    // The coordinator has already durably recorded this outcome.
    let _ = pipe.send(&Receipt::Received {
        nonce: challenge.nonce,
    });
    Ok(Some(result))
}

// Bound every encoded frame below the pipe's 32 KiB limit even when JSON
// escapes each byte twice. The complete projection may contain 4096 entries.
const PART: usize = 8 * 1024;

fn present_until_finished(
    pipe: &mut HostPipe,
    child: &mut std::process::Child,
    owner: Presentation,
    id: &str,
    nonce: &str,
) -> Check<(LaunchResult, bool)> {
    let deadline = Instant::now() + OUTCOME;
    let mut wire = String::new();
    let mut next = 0u32;
    let mut displayed = false;
    let mut approved = false;
    loop {
        match pipe.receive(child, deadline)? {
            Notice::PlanPart {
                nonce: n,
                request_id,
                index,
                text,
            } if !displayed
                && n == nonce
                && request_id == id
                && index == next
                && !text.is_empty()
                && text.len() <= PART
                && wire.len() + text.len() <= consent::MAX_PROJECTION
                && index < (consent::MAX_PROJECTION / (PART - 3) + 2) as u32 =>
            {
                wire.push_str(&text);
                next += 1;
                pipe.send(&Receipt::PartReceived {
                    nonce: n,
                    request_id,
                    index,
                })?;
            }
            Notice::ShowPlan {
                nonce: n,
                key,
                parts,
                projection_sha256,
            } if !displayed && n == nonce && key.request_id == id && parts > 0 && parts == next => {
                if format!("{:x}", Sha256::digest(wire.as_bytes())) != projection_sha256 {
                    return Err(INVALID);
                }
                let plan: Plan = serde_json::from_str(&wire).map_err(|_| INVALID)?;
                wire.clear();
                plan.check_received(id)?;
                if plan.key != key {
                    return Err(INVALID);
                }
                displayed = true;
                let remaining = plan.expires_at_ms.saturating_sub(windows_host::now_ms()?);
                let live = || {
                    (unsafe {
                        windows::Win32::System::Threading::WaitForSingleObject(
                            security::handle(child),
                            0,
                        ) == windows::Win32::Foundation::WAIT_TIMEOUT
                    }) && pipe.client_still_waiting()
                };
                let until = Instant::now() + Duration::from_millis(remaining.min(120_000));
                let answer = if (1..=120_000).contains(&remaining) && live() {
                    super::consent_dialog::ask(owner, &plan.text(), until, live)
                } else {
                    Err("workspace_confirmation_expired")
                };
                let message = match answer {
                    Ok(yes)
                        if Instant::now() < until
                            && live()
                            && owner
                                .resolve(unsafe {
                                    windows::Win32::System::Threading::GetCurrentProcess()
                                })
                                .is_ok() =>
                    {
                        approved = yes;
                        Receipt::Decision {
                            nonce: n,
                            key,
                            decision: if yes {
                                Decision::Approved
                            } else {
                                Decision::Denied
                            },
                        }
                    }
                    other => Receipt::Abandoned {
                        nonce: n,
                        key,
                        reason: match other {
                            Err(code) => Interruption::from_code(code),
                            Ok(_) if Instant::now() >= until => Interruption::Expired,
                            Ok(_) => Interruption::RequesterClosed,
                        },
                    },
                };
                pipe.send(&message)?;
            }
            Notice::Outcome { nonce: n, result } if n == nonce => return Ok((result, approved)),
            _ => return Err(INVALID),
        }
    }
}

struct GuiLink<'a> {
    parent: &'a Presenter,
    pipe: RefCell<&'a mut HostPipe>,
    owner: Presentation,
    nonce: &'a str,
    outstanding: RefCell<Option<Pending>>,
}
enum Pending {
    Part(u32),
    Decision(DecisionKey),
}
impl Pending {
    fn holds(&self, receipt: &Receipt, expected_nonce: &str, id: &str) -> bool {
        match (self, receipt) {
            (
                Self::Part(index),
                Receipt::PartReceived {
                    nonce,
                    request_id,
                    index: i,
                },
            ) => nonce == expected_nonce && request_id == id && i == index,
            (
                Self::Decision(key),
                Receipt::Decision { nonce, key: k, .. } | Receipt::Abandoned { nonce, key: k, .. },
            ) => nonce == expected_nonce && k == key,
            _ => false,
        }
    }
}
impl GuiLink<'_> {
    fn check_peer(&self) -> Check<()> {
        self.parent.check()?;
        self.owner.resolve(self.parent.handle()).map(|_| ())
    }
}
impl UserConfirmation for GuiLink<'_> {
    fn live(&self) -> bool {
        self.check_peer().is_ok() && self.pipe.borrow().client_still_waiting()
    }
    fn choose(&self, plan: &Plan, expires: Instant) -> Check<Decision> {
        if !self.live() {
            return Err("workspace_admin_requester_closed");
        }
        exchange_plan(
            &mut self.pipe.borrow_mut(),
            self.nonce,
            plan,
            expires,
            &self.outstanding,
            || self.check_peer(),
        )
    }
}

fn exchange_plan(
    pipe: &mut HostPipe,
    channel_nonce: &str,
    plan: &Plan,
    expires: Instant,
    outstanding: &RefCell<Option<Pending>>,
    check_peer: impl Fn() -> Check<()>,
) -> Check<Decision> {
    let text = serde_json::to_string(plan).map_err(|_| INVALID)?;
    if text.len() > consent::MAX_PROJECTION {
        return Err(INVALID);
    }
    let mut start = 0;
    let mut index = 0u32;
    let id = &plan.key.request_id;
    while start < text.len() {
        if Instant::now() >= expires {
            return Err("workspace_confirmation_expired");
        }
        let mut end = (start + PART).min(text.len());
        while !text.is_char_boundary(end) {
            end -= 1;
        }
        pipe.send(&Notice::PlanPart {
            nonce: channel_nonce.into(),
            request_id: id.clone(),
            index,
            text: text[start..end].into(),
        })?;
        *outstanding.borrow_mut() = Some(Pending::Part(index));
        let reply = pipe.receive_while(expires, &check_peer)?;
        outstanding.take();
        match reply {
            Receipt::PartReceived {
                nonce,
                request_id,
                index: i,
            } if nonce == channel_nonce && request_id == *id && i == index => (),
            _ => return Err(INVALID),
        }
        start = end;
        index += 1;
    }
    pipe.send(&Notice::ShowPlan {
        nonce: channel_nonce.into(),
        key: plan.key.clone(),
        parts: index,
        projection_sha256: format!("{:x}", Sha256::digest(text.as_bytes())),
    })?;
    *outstanding.borrow_mut() = Some(Pending::Decision(plan.key.clone()));
    let reply = pipe.receive_while(expires, &check_peer)?;
    outstanding.take();
    match reply {
        Receipt::Decision {
            nonce,
            key,
            decision,
        } if nonce == channel_nonce && key == plan.key => {
            check_peer()?;
            if Instant::now() >= expires || !pipe.client_still_waiting() {
                return Err("workspace_confirmation_expired");
            }
            Ok(decision)
        }
        Receipt::Abandoned { nonce, key, reason } if nonce == channel_nonce && key == plan.key => {
            Err(reason.code())
        }
        _ => Err(INVALID),
    }
}

pub(super) fn serve(id: &str) -> Check<()> {
    let loader = native_loader::configure_loader().map_err(|e| e.code);
    if !request_id(id) {
        return Err(INVALID);
    }
    let endpoint = Endpoint::current()?;
    let mut pipe = HostPipe::open_coordinator(id)?;
    let parent = endpoint.check_parent(pipe.server_pid()?)?;
    let deadline = Instant::now() + HANDSHAKE;
    let challenge: Challenge = pipe.receive_while(deadline, || parent.check())?;
    if !challenge.matches(parent.creation, endpoint.creation) {
        return Err(INVALID);
    }
    let qualified = loader.and_then(|_| {
        let qualified = windows_host::qualify()?;
        if !challenge.request.accepts_presentation() {
            return Err(INVALID);
        }
        let presentation = challenge
            .request
            .owner()
            .map(|hwnd| Presentation::bind(hwnd, parent.handle()))
            .transpose()?;
        Ok((qualified, presentation))
    });
    pipe.send(&Ready {
        nonce: challenge.nonce.clone(),
        error: qualified.as_ref().err().map(|e| (*e).to_owned()),
    })?;
    let receipt: Receipt = pipe.receive_while(deadline, || parent.check())?;
    if qualified.is_err() || matches!(challenge.request, Request::Probe {}) {
        return match receipt {
            Receipt::Received { nonce } if nonce == challenge.nonce => Ok(()),
            _ => Err(INVALID),
        };
    }
    if !matches!(receipt, Receipt::Dispatch {nonce} if nonce == challenge.nonce) {
        return Err(INVALID);
    }
    let (qualified, presentation) = qualified?;
    let owner = presentation.ok_or(INVALID)?;
    let gui = GuiLink {
        parent: &parent,
        pipe: RefCell::new(&mut pipe),
        owner,
        nonce: &challenge.nonce,
        outstanding: RefCell::new(None),
    };
    if !gui.live() {
        return Err("workspace_admin_requester_closed");
    }
    let result = windows_host::run(challenge.request.id(), qualified, presentation, &gui);
    let mut outstanding = gui.outstanding.take();
    drop(gui);
    pipe.send(&Notice::Outcome {
        nonce: challenge.nonce.clone(),
        result,
    })?;
    let closed_by = Instant::now() + Duration::from_secs(3);
    loop {
        let reply = pipe.receive_while(closed_by, || parent.check())?;
        if matches!(&reply,Receipt::Received {nonce} if nonce==&challenge.nonce) {
            return Ok(());
        }
        // A modal window closes on the next timer tick. An answer already
        // abandoned at expiry may cross the terminal report and is discarded.
        if !outstanding
            .take()
            .is_some_and(|pending| pending.holds(&reply, &challenge.nonce, challenge.request.id()))
        {
            return Err(INVALID);
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;
    #[test]
    fn real_gui_pipe_binds_multiframe_read_list_and_rejects_mismatched_or_abandoned_choices() {
        use std::sync::mpsc;
        let sid =
            security::host_user(unsafe { windows::Win32::System::Threading::GetCurrentProcess() })
                .unwrap();
        for scenario in [
            "approved",
            "denied",
            "wrong_digest",
            "wrong_nonce",
            "unavailable",
        ] {
            let id = random_id().unwrap();
            let nonce = random_id().unwrap();
            let mut gui = HostPipe::for_coordinator(&id, &sid).unwrap();
            let mut coordinator = HostPipe::open_coordinator(&id).unwrap();
            let paths = (0..100)
                .map(|n| format!("资料/{n}-{}.txt", "选".repeat(60)))
                .collect::<Vec<_>>();
            let plan:Plan=serde_json::from_value(json!({"key":{"request_id":id,"operation_id":"op","attempt":1,"plan_sha256":"b".repeat(64)},
                "expires_at_ms":windows_host::now_ms().unwrap()+5000,"session_key":format!("session-{}","c".repeat(64)),
                "root_binding":{"volume":1,"file_id":"a".repeat(32)},"capability":"read","selected":paths,"count":100})).unwrap();
            let deadline = Instant::now() + Duration::from_secs(5);
            let (tx, rx) = mpsc::channel::<()>();
            let peer = std::thread::spawn(move || {
                let mut content = String::new();
                let mut i = 0;
                loop {
                    match gui.receive_while(deadline, || Ok(())).unwrap() {
                        Notice::PlanPart {
                            nonce,
                            request_id,
                            index,
                            text,
                        } => {
                            assert_eq!(i, index);
                            content.push_str(&text);
                            gui.send(&Receipt::PartReceived {
                                nonce,
                                request_id,
                                index,
                            })
                            .unwrap();
                            i += 1;
                        }
                        Notice::ShowPlan {
                            mut nonce,
                            mut key,
                            parts,
                            projection_sha256,
                        } => {
                            assert!(parts > 1);
                            assert_eq!(i, parts);
                            assert_eq!(
                                projection_sha256,
                                format!("{:x}", Sha256::digest(content.as_bytes()))
                            );
                            let received: Plan = serde_json::from_str(&content).unwrap();
                            received.check_received(&id).unwrap();
                            assert!(received.text().contains(&paths[99]));
                            if scenario == "wrong_digest" {
                                key.plan_sha256 = "e".repeat(64);
                            }
                            if scenario == "wrong_nonce" {
                                nonce = random_id().unwrap();
                            }
                            let reply = if scenario == "unavailable" {
                                Receipt::Abandoned {
                                    nonce,
                                    key,
                                    reason: Interruption::Unavailable,
                                }
                            } else {
                                Receipt::Decision {
                                    nonce,
                                    key,
                                    decision: if scenario == "denied" {
                                        Decision::Denied
                                    } else {
                                        Decision::Approved
                                    },
                                }
                            };
                            gui.send(&reply).unwrap();
                            let _ = rx.recv_timeout(Duration::from_secs(5));
                            break;
                        }
                        _ => panic!("unexpected frame"),
                    }
                }
            });
            let answer = exchange_plan(
                &mut coordinator,
                &nonce,
                &plan,
                deadline,
                &RefCell::new(None),
                || Ok(()),
            );
            let _ = tx.send(());
            peer.join().unwrap();
            assert_eq!(
                answer,
                match scenario {
                    "approved" => Ok(Decision::Approved),
                    "denied" => Ok(Decision::Denied),
                    "unavailable" => Err("workspace_confirmation_unavailable"),
                    _ => Err(INVALID),
                }
            );
        }
    }
    #[test]
    fn handshake_binds_instances_and_rejects_extra_authority() {
        let mut challenge = json!({"nonce":"a".repeat(32),"gui_creation":23,"coordinator_creation":42,"request":{"operation":"start","request_id":"b".repeat(32)}});
        let good: Challenge = serde_json::from_value(challenge.clone()).unwrap();
        assert!(good.matches(23, 42));
        assert!(!good.request.accepts_presentation());
        let mut desktop = challenge.clone();
        desktop["request"]["owner_hwnd"] = json!(432);
        let owned: Challenge = serde_json::from_value(desktop).unwrap();
        assert_eq!(owned.request.owner(), Some(432));
        assert!(owned.request.accepts_presentation());
        assert!(!good.matches(24, 42));
        assert!(!good.matches(23, 43));
        challenge["request"]["request_id"] = json!("../x");
        assert!(!serde_json::from_value::<Challenge>(challenge.clone())
            .unwrap()
            .matches(23, 42));
        for key in [
            "approve",
            "path",
            "sid",
            "mask",
            "hwnd",
            "owner_hwnd",
            "presentation",
        ] {
            let mut bogus = json!({"operation":"probe"});
            bogus[key] = json!(true);
            assert!(serde_json::from_value::<Request>(bogus).is_err());
        }
    }
}
