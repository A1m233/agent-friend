//! Bounded, unprivileged candidate tickets. Parsing a ticket grants no authority.

use super::objects::{component, Binding};
use serde::{Deserialize, Serialize};
use sha2::{Digest, Sha256};
use std::collections::BTreeMap;

pub(crate) const MAX_TICKET: usize = 64 * 1024;
pub(crate) const MAX_FRAME: usize = 64 * 1024;
const MAX_TTL_MS: u64 = 120_000;
type Result<T> = std::result::Result<T, &'static str>;

pub(crate) fn hex_digest(s: &str) -> bool {
    s.len() == 64
        && s.bytes()
            .all(|b| b.is_ascii_digit() || (b'a'..=b'f').contains(&b))
}

#[derive(Clone, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub(crate) struct Launch {
    pub(crate) kind: String,
    pub(crate) request_id: String,
    pub(crate) nonce: String,
    pub(crate) host_pid: u32,
    pub(crate) host_creation: u64,
    pub(crate) host_sha256: String,
    pub(crate) helper_sha256: String,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub(crate) presentation: Option<super::presentation::Presentation>,
}
impl Launch {
    pub(crate) fn validate(&self, id: &str) -> Result<()> {
        if self.kind != "launch"
            || !request_id_valid(id)
            || self.request_id != id
            || self.host_pid == 0
            || self.host_creation == 0
            || !hex_digest(&self.nonce)
            || !hex_digest(&self.host_sha256)
            || !hex_digest(&self.helper_sha256)
        {
            return Err("workspace_caller_identity_unverified");
        }
        Ok(())
    }
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
pub(crate) struct Acknowledgement {
    pub(crate) kind: String,
    pub(crate) request_id: String,
    pub(crate) nonce: String,
    pub(crate) sequence: u32,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Deserialize, Serialize)]
#[serde(rename_all = "lowercase")]
pub(crate) enum Choice {
    Approved,
    Denied,
}

#[derive(Debug, Clone, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub(crate) struct PlanDecision {
    pub(crate) request_id: String,
    pub(crate) nonce: String,
    pub(crate) sequence: u32,
    pub(crate) operation_id: String,
    pub(crate) attempt: u32,
    pub(crate) plan_sha256: String,
    pub(crate) decision: Choice,
}

impl PlanDecision {
    pub(crate) fn matches(&self, ticket: &Ticket, nonce: &str, digest: &str) -> bool {
        self.request_id == ticket.request_id
            && self.operation_id == ticket.operation_id
            && self.attempt == ticket.attempt
            && self.nonce == nonce
            && self.sequence != 0
            && self.plan_sha256 == digest
    }
}

#[derive(Deserialize)]
#[serde(tag = "kind", rename_all = "snake_case", deny_unknown_fields)]
pub(crate) enum PlanReply {
    PlanDecision(PlanDecision),
    PlanInterrupted {
        request_id: String,
        nonce: String,
        sequence: u32,
        operation_id: String,
        attempt: u32,
        plan_sha256: String,
        reason: Interruption,
    },
    Cancel {
        request_id: String,
        nonce: String,
        sequence: u32,
    },
}

#[derive(Deserialize)]
#[serde(rename_all = "snake_case")]
pub(crate) enum Interruption {
    Unavailable,
    Expired,
    RequesterClosed,
}
impl Interruption {
    fn code(self) -> &'static str {
        match self {
            Self::Unavailable => "workspace_confirmation_unavailable",
            Self::Expired => "workspace_confirmation_expired",
            Self::RequesterClosed => "workspace_admin_requester_closed",
        }
    }
}

impl PlanReply {
    pub(crate) fn resolve(
        self,
        ticket: &Ticket,
        expected_nonce: &str,
        expected_sequence: u32,
        digest: &str,
    ) -> Result<PlanDecision> {
        match self {
            Self::PlanDecision(value)
                if value.sequence == expected_sequence
                    && value.matches(ticket, expected_nonce, digest) =>
            {
                Ok(value)
            }
            Self::PlanInterrupted {
                request_id,
                nonce,
                sequence,
                operation_id,
                attempt,
                plan_sha256,
                reason,
            } if request_id == ticket.request_id
                && nonce == expected_nonce
                && sequence == expected_sequence
                && operation_id == ticket.operation_id
                && attempt == ticket.attempt
                && plan_sha256 == digest =>
            {
                Err(reason.code())
            }
            // A control-channel cancellation isn't a decision made in the dialog.
            Self::Cancel {
                request_id,
                nonce,
                sequence,
            } if request_id == ticket.request_id
                && nonce == expected_nonce
                && sequence == expected_sequence =>
            {
                Err("workspace_plan_unconfirmed")
            }
            _ => Err("workspace_host_ack_mismatch"),
        }
    }
}

#[derive(Debug, Clone, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub(crate) struct FirstError {
    pub(crate) code: String,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub(crate) relative_path: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub(crate) winerror: Option<u32>,
}

#[derive(Serialize, Deserialize)]
#[serde(tag = "kind", rename_all = "snake_case", deny_unknown_fields)]
pub(crate) enum WorkerFrame {
    Hello {
        launch: Launch,
        channel_id: String,
    },
    PlanItem {
        target: Target,
    },
    Plan {
        count: u32,
        digest: String,
    },
    PlanDecision(PlanDecision),
    Confirmed {
        digest: String,
    },
    Cancel,
    BeforeChange {
        target: Target,
    },
    Changed {
        target: Target,
    },
    Ack,
    Finished {
        complete: bool,
        changed_count: u32,
        error: Option<FirstError>,
    },
}

pub(crate) fn plan_digest(targets: &[Target]) -> Result<String> {
    let mut hash = Sha256::new();
    for target in targets {
        let binding = target.binding.native()?;
        hash.update((target.relative_path.len() as u32).to_le_bytes());
        hash.update(target.relative_path.as_bytes());
        hash.update(binding.volume.to_le_bytes());
        hash.update(binding.file_id);
    }
    Ok(format!("{:x}", hash.finalize()))
}

pub(crate) fn unix_ms() -> Result<u64> {
    use std::time::{SystemTime, UNIX_EPOCH};
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map_err(|_| "workspace_request_expired")?
        .as_millis()
        .try_into()
        .map_err(|_| "workspace_request_expired")
}

pub(crate) struct Supply {
    pub(crate) ticket: Ticket,
    pub(crate) expires: std::time::Instant,
    _state: super::objects::PinnedRoot,
    _pins: [super::objects::Object; 3],
}
impl Supply {
    pub(crate) fn open(
        trust: &super::identity::VerifiedLaunch,
        id: &str,
    ) -> super::objects::Result<Self> {
        use super::objects::{Access, PinnedRoot};
        use std::time::{Duration, Instant};
        if !request_id_valid(id) {
            return Err("workspace_invalid_request".into());
        }
        let host = &trust.host.principal.sid;
        let state = PinnedRoot::open(&trust.data.join("workspace-state"))?;
        let top = state.root().reopen(Access::Inspect)?;
        top.descriptor()?.check_supplier(host)?;
        let requests = top.child("admin-requests", true, Access::Inspect)?;
        requests.descriptor()?.check_supplier(host)?;
        let file = requests.child(&format!("{id}.json"), false, Access::Supply)?;
        let now = unix_ms()?;
        let ticket = Ticket::parse(&file.ticket(host)?, id, now)?;
        let expires = Instant::now() + Duration::from_millis(ticket.expires_at_ms - now);
        Ok(Self {
            ticket,
            expires,
            _state: state,
            _pins: [top, requests, file],
        })
    }

    pub(crate) fn bind_root(
        &self,
        trust: &super::identity::VerifiedLaunch,
    ) -> super::objects::Result<super::objects::PinnedRoot> {
        use super::objects::{Access, PinnedRoot};
        let root = PinnedRoot::open(
            &trust
                .data
                .join("command-workspaces")
                .join(&self.ticket.session_key),
        )?;
        if root.root().binding != self.ticket.root_binding.native()?
            || root.root().reopen(Access::Inspect)?.descriptor()?.owner != trust.host.principal.sid
        {
            return Err("workspace_object_changed".into());
        }
        Ok(root)
    }
}

pub(crate) fn request_id_valid(id: &str) -> bool {
    id.len() == 32
        && id
            .bytes()
            .all(|c| c.is_ascii_digit() || (b'a'..=b'f').contains(&c))
        && id.as_bytes()[12] == b'4'
        && matches!(id.as_bytes()[16], b'8' | b'9' | b'a' | b'b')
}

#[derive(Debug, Clone, PartialEq, Eq, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub(crate) struct WireBinding {
    pub(crate) volume: u64,
    pub(crate) file_id: String,
}

impl WireBinding {
    pub(crate) fn native(&self) -> Result<Binding> {
        if self.file_id.len() != 32 {
            return Err("workspace_invalid_binding");
        }
        let mut file_id = [0; 16];
        for (out, pair) in file_id
            .iter_mut()
            .zip(self.file_id.as_bytes().chunks_exact(2))
        {
            let digit = |c| match c {
                b'0'..=b'9' => Ok(c - b'0'),
                b'a'..=b'f' => Ok(c - b'a' + 10),
                _ => Err("workspace_invalid_binding"),
            };
            *out = (digit(pair[0])? << 4) | digit(pair[1])?;
        }
        if file_id == [0; 16] {
            return Err("workspace_invalid_binding");
        }
        Ok(Binding {
            volume: self.volume,
            file_id,
        })
    }
}

impl From<Binding> for WireBinding {
    fn from(binding: Binding) -> Self {
        Self {
            volume: binding.volume,
            file_id: binding.file_id.iter().map(|b| format!("{b:02x}")).collect(),
        }
    }
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub(crate) struct Target {
    pub(crate) relative_path: String,
    pub(crate) binding: WireBinding,
}

#[derive(Debug, Copy, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "lowercase")]
pub(crate) enum Capability {
    Count,
    Read,
    Delete,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub(crate) struct Ticket {
    pub(crate) schema_version: u32,
    pub(crate) request_id: String,
    pub(crate) operation_id: String,
    pub(crate) attempt: u32,
    pub(crate) session_id: String,
    pub(crate) session_key: String,
    pub(crate) root_binding: WireBinding,
    pub(crate) capability: Capability,
    pub(crate) selected: Vec<Target>,
    pub(crate) expires_at_ms: u64,
}

impl Ticket {
    pub(crate) fn parse(bytes: &[u8], id: &str, now_ms: u64) -> Result<Self> {
        if bytes.is_empty() || bytes.len() > MAX_TICKET || !request_id_valid(id) {
            return Err("workspace_invalid_request");
        }
        let ticket: Self =
            serde_json::from_slice(bytes).map_err(|_| "workspace_invalid_request")?;
        if ticket.schema_version != 1
            || ticket.request_id != id
            || ticket.attempt == 0
            || ticket.operation_id.is_empty()
            || ticket.operation_id.len() > 96
            || !ticket
                .operation_id
                .bytes()
                .all(|c| c.is_ascii_alphanumeric() || matches!(c, b'-' | b'_' | b'.'))
            || ticket.session_id.is_empty()
            || ticket.session_id.len() > 4096
            || ticket.session_id.chars().any(char::is_control)
            || ticket.session_key
                != format!("session-{:x}", Sha256::digest(ticket.session_id.as_bytes()))
        {
            return Err("workspace_invalid_request");
        }
        if ticket.expires_at_ms <= now_ms || ticket.expires_at_ms - now_ms > MAX_TTL_MS {
            return Err("workspace_request_expired");
        }
        ticket.root_binding.native()?;
        let selected = ticket.selected_bindings()?;
        if (ticket.capability == Capability::Read) == selected.is_empty() {
            return Err("workspace_invalid_selection");
        }
        Ok(ticket)
    }

    pub(crate) fn selected_bindings(&self) -> Result<BTreeMap<String, Binding>> {
        if self.selected.len() > 4096 {
            return Err("workspace_invalid_selection");
        }
        let mut result = BTreeMap::new();
        for target in &self.selected {
            let path = &target.relative_path;
            if path.is_empty() || path.len() > 4096 || path.split('/').count() > 32 {
                return Err("workspace_invalid_selection");
            }
            for name in path.split('/') {
                component(name).map_err(|_| "workspace_invalid_selection")?;
            }
            if result
                .insert(path.clone(), target.binding.native()?)
                .is_some()
            {
                return Err("workspace_invalid_selection");
            }
        }
        Ok(result)
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::{json, Value};
    const ID: &str = "eaba61f1737e4e42894e54bc25b76d9d";
    fn raw() -> Value {
        json!({"schema_version":1,"request_id":ID,"operation_id":"wrec_1","attempt":1,
            "session_id":"session","session_key":format!("session-{:x}",Sha256::digest(b"session")),
            "root_binding":{"volume":1,"file_id":"10000000000000000000000000000000"},
            "capability":"count","selected":[],"expires_at_ms":101})
    }
    #[test]
    fn ticket_is_strict_bounded_and_bound_to_original_operation() {
        let base = raw();
        assert!(Ticket::parse(&serde_json::to_vec(&base).unwrap(), ID, 100).is_ok());
        for (key, value) in [
            ("session_key", json!("wrong")),
            ("request_id", json!("wrong")),
            ("host_sid", json!("injected")),
            ("root", json!("injected")),
            ("permission_mask", json!(1)),
            ("attempt", json!(0)),
            ("expires_at_ms", json!(100)),
            ("expires_at_ms", json!(120101)),
            ("capability", json!("read")),
        ] {
            let mut candidate = base.clone();
            candidate[key] = value;
            assert!(
                Ticket::parse(&serde_json::to_vec(&candidate).unwrap(), ID, 100).is_err(),
                "{key}"
            );
        }
        let repeated = base
            .to_string()
            .replacen("{", "{\"capability\":\"read\",", 1);
        assert!(Ticket::parse(repeated.as_bytes(), ID, 100).is_err());
        assert!(Ticket::parse(&vec![32; MAX_TICKET + 1], ID, 100).is_err());
    }
    #[test]
    fn selected_files_require_unambiguous_relative_names_and_nonzero_id() {
        let mut target = raw();
        target["capability"] = json!("read");
        let binding = target["root_binding"].clone();
        target["selected"] = json!([{"relative_path":"outputs/a","binding":binding}]);
        let ticket = Ticket::parse(&serde_json::to_vec(&target).unwrap(), ID, 100).unwrap();
        assert_eq!(ticket.selected_bindings().unwrap().len(), 1);
        for name in ["../a", "/x", "a////b", "C:ads", "a\\x", "con", "a."] {
            target["selected"][0]["relative_path"] = json!(name);
            assert!(
                Ticket::parse(&serde_json::to_vec(&target).unwrap(), ID, 100).is_err(),
                "{name}"
            );
        }
        target["selected"][0]["relative_path"] = json!("a");
        target["selected"][0]["binding"]["file_id"] = json!("00000000000000000000000000000000");
        assert!(Ticket::parse(&serde_json::to_vec(&target).unwrap(), ID, 100).is_err());
    }
}
