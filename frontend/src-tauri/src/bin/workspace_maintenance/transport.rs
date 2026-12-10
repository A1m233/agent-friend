//! Single-instance local IPC. A pipe rendezvous identifier locates an
//! endpoint. Its actual process and connecting token must still be verified.

use super::{
    objects::{Error, Result},
    protocol::{request_id_valid, MAX_FRAME},
};
use serde::{de::DeserializeOwned, Serialize};
use std::{
    fs::{File, OpenOptions},
    io::{Read, Write},
    mem::size_of,
    os::windows::{
        fs::OpenOptionsExt,
        io::{AsRawHandle, FromRawHandle},
    },
    thread,
    time::{Duration, Instant},
};
use windows::{
    core::{w, PCWSTR},
    Win32::{
        Foundation::{LocalFree, HANDLE, HLOCAL},
        Security::{
            Authorization::{
                ConvertStringSecurityDescriptorToSecurityDescriptorW, SDDL_REVISION_1,
            },
            PSECURITY_DESCRIPTOR, SECURITY_ATTRIBUTES,
        },
        Storage::FileSystem::{
            FILE_FLAG_FIRST_PIPE_INSTANCE, PIPE_ACCESS_DUPLEX, SECURITY_IDENTIFICATION,
        },
        System::Pipes::{
            ConnectNamedPipe, CreateNamedPipeW, GetNamedPipeClientProcessId,
            SetNamedPipeHandleState, PIPE_NOWAIT, PIPE_READMODE_BYTE, PIPE_REJECT_REMOTE_CLIENTS,
            PIPE_TYPE_BYTE,
        },
    },
};

fn name(id: &str, role: &str) -> Result<String> {
    if !request_id_valid(id) {
        return Err("workspace_invalid_channel".into());
    }
    Ok(format!(
        r"\\.\pipe\agent-friend.workspace-maintenance.{role}.{id}"
    ))
}

fn wait(deadline: Instant) -> Result<()> {
    let remaining = deadline
        .checked_duration_since(Instant::now())
        .ok_or("workspace_channel_timeout")?;
    thread::sleep(remaining.min(Duration::from_millis(10)));
    Ok(())
}

pub(crate) struct Pipe(File);

impl Pipe {
    pub(crate) fn create(id: &str) -> Result<Self> {
        let wide: Vec<u16> = name(id, "worker")?.encode_utf16().chain([0]).collect();
        // Only local interactive clients may exchange data. 0x12019b excludes
        // FILE_CREATE_PIPE_INSTANCE. Neither a second server nor remote clients
        // are allowed even if an identifier becomes known.
        let mut sd = PSECURITY_DESCRIPTOR::default();
        unsafe {
            ConvertStringSecurityDescriptorToSecurityDescriptorW(
                w!("D:P(A;;FA;;;SY)(A;;FA;;;BA)(A;;0x12019b;;;IU)S:(ML;;NW;;;ME)"),
                SDDL_REVISION_1,
                &mut sd,
                None,
            )?;
        }
        let security = SECURITY_ATTRIBUTES {
            nLength: size_of::<SECURITY_ATTRIBUTES>() as u32,
            lpSecurityDescriptor: sd.0,
            bInheritHandle: false.into(),
        };
        let raw = unsafe {
            CreateNamedPipeW(
                PCWSTR(wide.as_ptr()),
                PIPE_ACCESS_DUPLEX | FILE_FLAG_FIRST_PIPE_INSTANCE,
                PIPE_TYPE_BYTE | PIPE_READMODE_BYTE | PIPE_NOWAIT | PIPE_REJECT_REMOTE_CLIENTS,
                1,
                64 * 1024,
                64 * 1024,
                0,
                Some(&security),
            )
        };
        let error = raw.is_invalid().then(windows::core::Error::from_win32);
        unsafe {
            LocalFree(Some(HLOCAL(sd.0)));
        }
        if let Some(error) = error {
            return Err(error.into());
        }
        Ok(Self(unsafe { File::from_raw_handle(raw.0) }))
    }
    pub(crate) fn accept(&self, deadline: Instant) -> Result<()> {
        loop {
            match unsafe { ConnectNamedPipe(self.handle(), None) } {
                Ok(()) => {}
                Err(error) if matches!(error.code().0 as u32 & 0xffff, 535 | 536) => {}
                Err(error) => return Err(error.into()),
            }
            let mut pid = 0;
            if unsafe { GetNamedPipeClientProcessId(self.handle(), &mut pid) }.is_ok() && pid != 0 {
                return Ok(());
            }
            wait(deadline)?;
        }
    }
    pub(crate) fn connect(id: &str, deadline: Instant) -> Result<Self> {
        Self::connect_role(id, "worker", deadline)
    }
    pub(crate) fn connect_host(id: &str, deadline: Instant) -> Result<Self> {
        Self::connect_role(id, "host", deadline)
    }
    fn connect_role(id: &str, role: &str, deadline: Instant) -> Result<Self> {
        let path = name(id, role)?;
        loop {
            match OpenOptions::new()
                .access_mode(0x100103)
                .share_mode(0)
                .security_qos_flags(SECURITY_IDENTIFICATION.0)
                .open(&path)
            {
                Ok(file) => {
                    let channel = Self(file);
                    unsafe {
                        SetNamedPipeHandleState(channel.handle(), Some(&PIPE_NOWAIT), None, None)
                    }
                    .map_err(|e| Error {
                        code: "workspace_pipe_mode_failed",
                        winerror: Some(e.code().0 as u32 & 0xffff),
                    })?;
                    return Ok(channel);
                }
                Err(error) if matches!(error.raw_os_error(), Some(2 | 231)) => wait(deadline)?,
                Err(error) => {
                    return Err(Error::windows(error.raw_os_error().unwrap_or(31) as u32))
                }
            }
        }
    }
    pub(crate) fn handle(&self) -> HANDLE {
        HANDLE(self.0.as_raw_handle())
    }

    fn exact(&mut self, mut dst: &mut [u8], deadline: Instant) -> Result<()> {
        while !dst.is_empty() {
            if Instant::now() >= deadline {
                return Err("workspace_channel_timeout".into());
            }
            let mut available = 0;
            unsafe {
                windows::Win32::System::Pipes::PeekNamedPipe(
                    self.handle(),
                    None,
                    0,
                    None,
                    Some(&mut available),
                    None,
                )?;
            }
            if available == 0 {
                wait(deadline)?;
                continue;
            }
            let n = dst.len().min(available as usize);
            match self.0.read(&mut dst[..n]) {
                Ok(0) => return Err("workspace_peer_closed".into()),
                Ok(n) => dst = &mut dst[n..],
                Err(e) if e.raw_os_error() == Some(232) => wait(deadline)?,
                Err(e) => return Err(Error::windows(e.raw_os_error().unwrap_or(31) as u32)),
            }
        }
        Ok(())
    }
    pub(crate) fn receive<T: DeserializeOwned>(&mut self, deadline: Instant) -> Result<T> {
        let mut prefix = [0; 4];
        self.exact(&mut prefix, deadline)?;
        let n = u32::from_le_bytes(prefix) as usize;
        if n == 0 || n > MAX_FRAME {
            return Err("workspace_invalid_frame".into());
        }
        let mut bytes = vec![0; n];
        self.exact(&mut bytes, deadline)?;
        serde_json::from_slice(&bytes).map_err(|_| "workspace_invalid_frame".into())
    }
    pub(crate) fn send<T: Serialize>(&mut self, value: &T, deadline: Instant) -> Result<()> {
        let json = serde_json::to_vec(value).map_err(|_| Error::from("workspace_invalid_frame"))?;
        if json.is_empty() || json.len() > MAX_FRAME {
            return Err("workspace_invalid_frame".into());
        }
        let mut frame = Vec::with_capacity(json.len() + 4);
        frame.extend_from_slice(&(json.len() as u32).to_le_bytes());
        frame.extend_from_slice(&json);
        let mut pending = frame.as_slice();
        while !pending.is_empty() {
            if Instant::now() >= deadline {
                return Err("workspace_channel_timeout".into());
            }
            match self.0.write(&pending[..pending.len().min(16 * 1024)]) {
                Ok(0) => wait(deadline)?,
                Ok(n) => pending = &pending[n..],
                Err(e) if e.raw_os_error() == Some(232) => wait(deadline)?,
                Err(e) => return Err(Error::windows(e.raw_os_error().unwrap_or(31) as u32)),
            }
        }
        Ok(())
    }
}

pub(crate) struct HostLink<'a> {
    pub(crate) pipe: Pipe,
    pub(crate) launch: &'a super::protocol::Launch,
    pub(crate) ticket: &'a super::protocol::Ticket,
    pub(crate) sequence: u32,
    pub(crate) changed: u32,
    pub(crate) expires: Instant,
}

/// After ticket expiry the worker can still report an effect for a pending
/// write or its final outcome. Earlier operation frames may already be buffered.
/// Consume them without granting anything. The worker independently enforces
/// its original deadline while waiting for any permission.
pub(crate) fn next_worker_event(
    pipe: &mut Pipe,
    expires: Instant,
) -> Result<super::protocol::WorkerFrame> {
    use super::protocol::WorkerFrame;
    loop {
        let frame = pipe.receive(super::settlement::worker_reports_until(expires))?;
        if Instant::now() < expires {
            return Ok(frame);
        }
        match frame {
            WorkerFrame::Changed { .. } | WorkerFrame::Finished { .. } => return Ok(frame),
            WorkerFrame::PlanItem { .. }
            | WorkerFrame::Plan { .. }
            | WorkerFrame::Confirmed { .. }
            | WorkerFrame::BeforeChange { .. } => continue,
            _ => return Err("workspace_invalid_frame".into()),
        }
    }
}

fn delivery_deadline(frame: &serde_json::Value, expires: Instant, now: Instant) -> Instant {
    let drain = super::settlement::broker_reports_until(expires);
    if super::settlement::is_unstarted_uac_cancellation(frame) {
        // The original Windows prompt can outlive the ticket and its reporting window.
        now + super::settlement::FINAL_DELIVERY
    } else if frame["phase"] == "finished" {
        drain.min(now + super::settlement::FINAL_DELIVERY)
    } else if frame["phase"] == "changed" {
        drain
    } else {
        expires
    }
}

impl HostLink<'_> {
    fn publish(&mut self, phase: &str, status: &str, extra: serde_json::Value) -> Result<Instant> {
        let sequence = self
            .sequence
            .checked_add(1)
            .ok_or("workspace_invalid_frame")?;
        let mut frame = serde_json::json!({"schema_version":1,"request_id":self.ticket.request_id,
            "operation_id":self.ticket.operation_id,"attempt":self.ticket.attempt,"sequence":sequence,
            "phase":phase,"status":status,"changed_count":self.changed,"first_error":null});
        let value = extra.as_object().ok_or("workspace_invalid_frame")?;
        frame.as_object_mut().unwrap().extend(value.clone());
        let report = super::settlement::effect_or_terminal(phase);
        let deadline = delivery_deadline(&frame, self.expires, Instant::now());
        self.pipe.send(&frame, deadline)?;
        self.sequence = sequence;
        Ok(if report {
            deadline
        } else {
            super::settlement::broker_reports_until(self.expires)
        })
    }

    pub(crate) fn relay_plan_item(
        &mut self,
        index: usize,
        target: &super::protocol::Target,
    ) -> Result<()> {
        #[derive(serde::Deserialize)]
        #[serde(deny_unknown_fields)]
        struct ItemReceipt {
            kind: String,
            request_id: String,
            nonce: String,
            index: usize,
        }
        let frame = serde_json::json!({"kind":"plan_item","request_id":self.ticket.request_id,
            "nonce":self.launch.nonce,"operation_id":self.ticket.operation_id,
            "attempt":self.ticket.attempt,"index":index,"target":target});
        if serde_json::to_vec(&frame)
            .map_err(|_| "workspace_invalid_frame")?
            .len()
            > 32 * 1024
        {
            return Err("workspace_invalid_frame".into());
        }
        self.pipe.send(&frame, self.expires)?;
        let ack: ItemReceipt = self.pipe.receive(self.expires)?;
        if ack.kind != "item_received"
            || ack.request_id != self.ticket.request_id
            || ack.nonce != self.launch.nonce
            || ack.index != index
        {
            return Err("workspace_host_ack_mismatch".into());
        }
        Ok(())
    }

    pub(crate) fn plan_decision(
        &mut self,
        count: u32,
        digest: &str,
    ) -> Result<super::protocol::PlanDecision> {
        use super::protocol::PlanReply;
        self.publish(
            "awaiting_confirmation",
            "running",
            serde_json::json!({"plan_count":count,"plan_sha256":digest}),
        )?;
        // Drain the matching decision across expiry before reporting closure,
        // but never forward a new permission beyond the ticket deadline.
        let reply: PlanReply = self
            .pipe
            .receive(super::settlement::worker_reports_until(self.expires))?;
        if Instant::now() >= self.expires {
            return Err("workspace_request_expired".into());
        }
        reply
            .resolve(self.ticket, &self.launch.nonce, self.sequence, digest)
            .map_err(Into::into)
    }
    pub(crate) fn event(
        &mut self,
        phase: &str,
        status: &str,
        extra: serde_json::Value,
    ) -> Result<()> {
        use super::protocol::Acknowledgement;
        let deadline = self.publish(phase, status, extra)?;
        // Consume the matching ACK even if delivery crossed expiry. It may
        // settle a report; it can never authorize a new action after expiry.
        let ack: Acknowledgement = self.pipe.receive(deadline)?;
        if ack.request_id != self.ticket.request_id
            || ack.nonce != self.launch.nonce
            || ack.sequence != self.sequence
        {
            return Err("workspace_host_ack_mismatch".into());
        }
        match ack.kind.as_str() {
            "ack"
                if !super::settlement::effect_or_terminal(phase)
                    && Instant::now() >= self.expires =>
            {
                Err("workspace_request_expired".into())
            }
            "ack" => Ok(()),
            "cancel" => Err("workspace_cancelled".into()),
            _ => Err("workspace_host_ack_mismatch".into()),
        }
    }
}

pub(crate) struct WorkerJournal<'a> {
    pub(crate) pipe: &'a mut Pipe,
    pub(crate) broker: &'a super::identity::Process,
    pub(crate) trust: &'a super::identity::VerifiedLaunch,
    pub(crate) supply: &'a super::protocol::Supply,
    pub(crate) nonce: &'a str,
    pub(crate) consent: PlanConsent,
}
impl WorkerJournal<'_> {
    fn target(
        &mut self,
        path: &str,
        binding: super::objects::Binding,
        changed: bool,
    ) -> Result<()> {
        use super::protocol::{Target, WorkerFrame};
        if self.consent != PlanConsent::Approved {
            return Err("workspace_plan_unconfirmed".into());
        }
        let target = Target {
            relative_path: path.to_owned(),
            binding: binding.into(),
        };
        let frame = if changed {
            WorkerFrame::Changed { target }
        } else {
            WorkerFrame::BeforeChange { target }
        };
        let deadline = if changed {
            super::settlement::worker_reports_until(self.supply.expires)
        } else {
            self.supply.expires
        };
        self.pipe.send(&frame, deadline)?;
        match self.pipe.receive(deadline)? {
            WorkerFrame::Ack => Ok(()),
            WorkerFrame::Cancel if !changed => Err("workspace_cancelled".into()),
            _ => Err("workspace_host_ack_mismatch".into()),
        }
    }
}
impl super::operation::Journal for WorkerJournal<'_> {
    fn check(&self) -> Result<()> {
        if !self.trust.host.live() || !self.broker.live() {
            return Err("workspace_peer_closed".into());
        }
        if Instant::now() >= self.supply.expires {
            return Err("workspace_request_expired".into());
        }
        Ok(())
    }
    fn confirm(
        &mut self,
        targets: &[(String, super::objects::Binding)],
        expires: Instant,
    ) -> Result<()> {
        use super::protocol::{plan_digest, Target, WorkerFrame};
        if self.consent != PlanConsent::Pending {
            return Err("workspace_plan_unconfirmed".into());
        }
        let members = targets
            .iter()
            .map(|(p, id)| Target {
                relative_path: p.clone(),
                binding: (*id).into(),
            })
            .collect::<Vec<_>>();
        let digest = plan_digest(&members)?;
        for target in members {
            self.pipe.send(&WorkerFrame::PlanItem { target }, expires)?;
        }
        self.pipe.send(
            &WorkerFrame::Plan {
                count: targets.len() as u32,
                digest: digest.clone(),
            },
            expires,
        )?;
        let decision = match self.pipe.receive(expires) {
            Err(e) if e.code == "workspace_channel_timeout" && Instant::now() >= expires => {
                return Err("workspace_request_expired".into())
            }
            other => other?,
        };
        self.consent
            .decide(decision, &self.supply.ticket, self.nonce, &digest, expires)?;
        self.check()?;
        self.pipe.send(&WorkerFrame::Confirmed { digest }, expires)
    }
    fn before_change(&mut self, path: &str, id: super::objects::Binding) -> Result<()> {
        self.target(path, id, false)
    }
    fn changed(&mut self, path: &str, id: super::objects::Binding) -> Result<()> {
        self.target(path, id, true)
    }
}

/// The GUI provides the choice. The worker independently binds it to this live
/// channel, immutable ticket and the target handles it is still holding.
#[derive(Clone, Copy, PartialEq, Eq, Debug)]
pub(crate) enum PlanConsent {
    Pending,
    Closed,
    Approved,
}
impl PlanConsent {
    fn decide(
        &mut self,
        frame: super::protocol::WorkerFrame,
        ticket: &super::protocol::Ticket,
        nonce: &str,
        digest: &str,
        expires: Instant,
    ) -> Result<()> {
        use super::protocol::{Choice, WorkerFrame};
        if std::mem::replace(self, Self::Closed) != Self::Pending {
            return Err("workspace_plan_unconfirmed".into());
        }
        if Instant::now() >= expires {
            return Err("workspace_request_expired".into());
        }
        match frame {
            WorkerFrame::PlanDecision(value) if value.matches(ticket, nonce, digest) => {
                match value.decision {
                    Choice::Approved => {
                        *self = Self::Approved;
                        Ok(())
                    }
                    Choice::Denied => Err("workspace_cancelled".into()),
                }
            }
            WorkerFrame::Cancel => Err("workspace_cancelled".into()),
            _ => Err("workspace_plan_unconfirmed".into()),
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::identity::{authenticated_client, match_server, Process};

    #[test]
    fn a_late_windows_cancellation_can_be_delivered_without_renewing_permission() {
        use crate::settlement::{broker_reports_until, FINAL_DELIVERY};
        use serde_json::json;
        let expires = Instant::now();
        let drain = broker_reports_until(expires);
        let later = drain + Duration::from_secs(30);
        let mut frame = json!({"phase":"finished","status":"cancelled","changed_count":0,
            "worker_state":"not_created","first_error":{"code":"workspace_elevation_cancelled","winerror":1223}});
        assert_eq!(
            delivery_deadline(&frame, expires, later),
            later + FINAL_DELIVERY
        );
        frame["worker_state"] = json!("unknown");
        assert_eq!(delivery_deadline(&frame, expires, later), drain);
        for phase in [
            "awaiting_elevation",
            "planning",
            "awaiting_confirmation",
            "before_change",
        ] {
            frame["phase"] = json!(phase);
            assert_eq!(delivery_deadline(&frame, expires, later), expires);
        }
    }
    use crate::protocol::WorkerFrame;

    #[test]
    fn settlement_drains_expired_pipe_without_permitting_another_write() {
        use crate::protocol::{FirstError, Target};
        let id = format!("68a1532005f8459eabe5{:012x}", std::process::id());
        let mut sender = Pipe::create(&id).unwrap();
        let mut broker = Pipe::connect(&id, Instant::now() + Duration::from_secs(2)).unwrap();
        let elapsed = Instant::now() - Duration::from_millis(50);
        let cutoff = crate::settlement::worker_reports_until(elapsed);
        let target: Target = serde_json::from_value(serde_json::json!({
            "relative_path":"cache", "binding":{"volume":1, "file_id":"a".repeat(32)}
        }))
        .unwrap();
        for frame in [
            WorkerFrame::Plan {
                count: 1,
                digest: "b".repeat(64),
            },
            WorkerFrame::Confirmed {
                digest: "b".repeat(64),
            },
            WorkerFrame::BeforeChange {
                target: target.clone(),
            },
            WorkerFrame::Changed { target },
            WorkerFrame::Finished {
                complete: false,
                changed_count: 1,
                error: Some(FirstError {
                    code: "workspace_request_expired".into(),
                    relative_path: None,
                    winerror: None,
                }),
            },
        ] {
            sender.send(&frame, cutoff).unwrap();
        }
        assert!(matches!(
            next_worker_event(&mut broker, elapsed).unwrap(),
            WorkerFrame::Changed { .. }
        ));
        assert!(matches!(
            next_worker_event(&mut broker, elapsed).unwrap(),
            WorkerFrame::Finished {
                complete: false,
                changed_count: 1,
                ..
            }
        ));
        let mut unsolicited = 0;
        unsafe {
            windows::Win32::System::Pipes::PeekNamedPipe(
                sender.handle(),
                None,
                0,
                None,
                Some(&mut unsolicited),
                None,
            )
            .unwrap();
        }
        assert_eq!(
            unsolicited, 0,
            "draining expired requests must not grant a write"
        );
        assert!(next_worker_event(&mut broker, Instant::now() - Duration::from_secs(5)).is_err());
    }

    fn fixture() -> super::super::protocol::Ticket {
        use super::super::protocol::{Capability, Ticket, WireBinding};
        Ticket {
            schema_version: 1,
            request_id: "61d86996045a480484ea000000000000".into(),
            operation_id: "maintenance-2".into(),
            attempt: 3,
            session_id: "fixture".into(),
            session_key: "session".into(),
            root_binding: WireBinding {
                volume: 3,
                file_id: "e".repeat(32),
            },
            capability: Capability::Count,
            selected: vec![],
            expires_at_ms: 200,
        }
    }

    #[test]
    fn exact_plan_decision_is_required_and_consumed_once() {
        use super::super::protocol::{Choice, PlanDecision};
        let ticket = fixture();
        let nonce = "1".repeat(64);
        let digest = "e".repeat(64);
        let expires = Instant::now() + Duration::from_secs(2);
        let decision = PlanDecision {
            request_id: ticket.request_id.clone(),
            operation_id: ticket.operation_id.clone(),
            attempt: ticket.attempt,
            nonce: nonce.clone(),
            sequence: 4,
            plan_sha256: digest.clone(),
            decision: Choice::Approved,
        };
        let mut gate = PlanConsent::Pending;
        assert!(gate
            .decide(
                WorkerFrame::PlanDecision(decision.clone()),
                &ticket,
                &nonce,
                &digest,
                expires
            )
            .is_ok());
        assert_eq!(gate, PlanConsent::Approved);
        assert!(gate
            .decide(
                WorkerFrame::PlanDecision(decision.clone()),
                &ticket,
                &nonce,
                &digest,
                expires
            )
            .is_err());
        for (key, wrong) in [
            ("request_id", serde_json::json!("other")),
            ("operation_id", serde_json::json!("other")),
            ("attempt", serde_json::json!(9)),
            ("nonce", serde_json::json!("wrong")),
            ("plan_sha256", serde_json::json!("wrong")),
            ("sequence", serde_json::json!(0)),
        ] {
            let mut raw = serde_json::to_value(&decision).unwrap();
            raw[key] = wrong;
            let mut gate = PlanConsent::Pending;
            assert_eq!(
                gate.decide(
                    WorkerFrame::PlanDecision(serde_json::from_value(raw).unwrap()),
                    &ticket,
                    &nonce,
                    &digest,
                    expires
                )
                .unwrap_err()
                .code,
                "workspace_plan_unconfirmed"
            );
            assert_eq!(gate, PlanConsent::Closed);
        }
        for (frame, limit, code) in [
            (
                WorkerFrame::PlanDecision(PlanDecision {
                    decision: Choice::Denied,
                    ..decision.clone()
                }),
                expires,
                "workspace_cancelled",
            ),
            (WorkerFrame::Cancel, expires, "workspace_cancelled"),
            (WorkerFrame::Ack, expires, "workspace_plan_unconfirmed"),
            (
                WorkerFrame::Confirmed {
                    digest: digest.clone(),
                },
                expires,
                "workspace_plan_unconfirmed",
            ),
            (
                WorkerFrame::PlanDecision(decision.clone()),
                Instant::now(),
                "workspace_request_expired",
            ),
        ] {
            let mut gate = PlanConsent::Pending;
            assert_eq!(
                gate.decide(frame, &ticket, &nonce, &digest, limit)
                    .unwrap_err()
                    .code,
                code
            );
            assert_eq!(gate, PlanConsent::Closed);
            assert!(gate
                .decide(
                    WorkerFrame::PlanDecision(decision.clone()),
                    &ticket,
                    &nonce,
                    &digest,
                    expires
                )
                .is_err());
        }
    }

    #[test]
    fn plan_interruption_preserves_only_a_matching_allowlisted_nondecision() {
        use super::super::protocol::PlanReply;
        use serde_json::json;
        let ticket = fixture();
        let nonce = "a".repeat(64);
        let digest = "b".repeat(64);
        let mut frame = json!({"kind":"plan_interrupted","request_id":ticket.request_id,"nonce":nonce,
            "sequence":4,"operation_id":ticket.operation_id,"attempt":ticket.attempt,
            "plan_sha256":digest,"reason":"unavailable"});
        for (reason, code) in [
            ("unavailable", "workspace_confirmation_unavailable"),
            ("expired", "workspace_confirmation_expired"),
            ("requester_closed", "workspace_admin_requester_closed"),
        ] {
            frame["reason"] = json!(reason);
            assert_eq!(
                serde_json::from_value::<PlanReply>(frame.clone())
                    .unwrap()
                    .resolve(&ticket, &nonce, 4, &digest)
                    .unwrap_err(),
                code
            );
        }
        for (field, value) in [
            ("request_id", json!("x")),
            ("nonce", json!("x")),
            ("sequence", json!(3)),
            ("operation_id", json!("x")),
            ("attempt", json!(0)),
            ("plan_sha256", json!("x")),
        ] {
            let mut wrong = frame.clone();
            wrong[field] = value;
            assert_eq!(
                serde_json::from_value::<PlanReply>(wrong)
                    .unwrap()
                    .resolve(&ticket, &nonce, 4, &digest)
                    .unwrap_err(),
                "workspace_host_ack_mismatch"
            );
        }
        frame["reason"] = json!("approved");
        assert!(serde_json::from_value::<PlanReply>(frame).is_err());
    }

    #[test]
    fn receipts_and_unbound_approvals_cannot_be_parsed_as_plan_decisions() {
        use super::super::protocol::PlanReply;
        for input in [
            r#"{"kind":"ack"}"#,
            r#"{"kind":"plan_recorded","digest":"pinned"}"#,
            r#"{"kind":"plan_decision","decision":"approved","plan_sha256":"pinned"}"#,
        ] {
            assert!(serde_json::from_str::<PlanReply>(input).is_err());
        }
        assert!(serde_json::from_str::<WorkerFrame>(
            r#"{"kind":"plan_recorded","digest":"pinned"}"#
        )
        .is_err());
    }
    #[test]
    fn host_streams_bound_targets_and_waits_for_the_distinct_decision_frame() {
        use super::super::protocol::{plan_digest, Choice, Launch, Target};
        use serde_json::{json, Value};
        let ticket = fixture();
        let launch = Launch {
            kind: "launch".into(),
            request_id: ticket.request_id.clone(),
            nonce: "a".repeat(64),
            host_pid: 11,
            host_creation: 22,
            host_sha256: "b".repeat(64),
            helper_sha256: "c".repeat(64),
            presentation: None,
        };
        let expires = Instant::now() + Duration::from_secs(5);
        let channel = format!("3d27801ae01a44e6837c{:012x}", std::process::id());
        let server = Pipe::create(&channel).unwrap();
        let target = Target {
            relative_path: "private/item".into(),
            binding: ticket.root_binding.clone(),
        };
        let digest = plan_digest(std::slice::from_ref(&target)).unwrap();
        let expected = serde_json::to_value(&target).unwrap();
        let mut forged = ticket.clone();
        forged.attempt += 1;
        let peer = thread::spawn(move || {
            let mut pipe = Pipe::connect(&channel, expires).unwrap();
            let item: Value = pipe.receive(expires).unwrap();
            assert_eq!(item["kind"], "plan_item");
            assert_eq!(item["index"], 0);
            assert_eq!(item["target"], expected);
            pipe.send(&json!({"kind":"item_received","request_id":item["request_id"],"nonce":item["nonce"],"index":0}), expires).unwrap();
            let event: Value = pipe.receive(expires).unwrap();
            assert_eq!(event["phase"], "awaiting_confirmation");
            assert_eq!(event["plan_count"], 1);
            pipe.send(&json!({"kind":"plan_decision","request_id":item["request_id"],"nonce":item["nonce"],
              "operation_id":item["operation_id"],"attempt":item["attempt"],"sequence":event["sequence"],
              "plan_sha256":event["plan_sha256"],"decision":"approved"}), expires).unwrap();
        });
        server.accept(expires).unwrap();
        let mut link = HostLink {
            pipe: server,
            launch: &launch,
            ticket: &ticket,
            sequence: 3,
            changed: 0,
            expires,
        };
        link.relay_plan_item(0, &target).unwrap();
        let decision = link.plan_decision(1, &digest).unwrap();
        assert_eq!(decision.decision, Choice::Approved);
        assert_eq!(decision.sequence, 4);
        assert!(!decision.matches(&forged, &launch.nonce, &digest));
        peer.join().unwrap();
    }

    #[test]
    fn real_pipe_attests_process_time_and_connected_principal() {
        let id = format!("09dff9e083ef4a8f9ab3{:012x}", std::process::id());
        let mut server = Pipe::create(&id).unwrap();
        assert!(Pipe::create(&id).is_err());
        let deadline = Instant::now() + Duration::from_secs(4);
        let peer = thread::spawn(move || -> Result<()> {
            let mut channel =
                Pipe::connect(&id, deadline).expect("ordinary helper client opens IPC");
            let mut current =
                Process::open(std::process::id()).expect("query current primary token");
            match_server(channel.handle(), &current).expect("match retained server process");
            assert!(
                match_server(channel.handle(), &crate::identity::parent_of(&current)?).is_err()
            );
            current.creation = current.creation.wrapping_add(1);
            assert!(match_server(channel.handle(), &current).is_err());
            channel.send(&"hello", deadline).expect("client hello");
            let response: String = channel.receive(deadline).expect("server reply");
            assert_eq!(response, "ok");
            Ok(())
        });
        server.accept(deadline).unwrap();
        let hello: String = server.receive(deadline).unwrap();
        assert_eq!(hello, "hello");
        let verified = authenticated_client(server.handle(), |_| {}).unwrap();
        assert_eq!(verified.pid, std::process::id());
        assert!(verified.principal.ordinary());
        server.send(&"ok", deadline).unwrap();
        peer.join().unwrap().unwrap();
    }
}
