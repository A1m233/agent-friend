//! Private confirmation projection. The ordinary desktop is the source of
//! user intent. Scope and concrete object identities come from the pinned
//! ticket and the independently verified worker plan.
use super::{
    image_security::Check,
    protocol::{hex, identifier, relative, request_id, Binding, Target, Ticket},
};
use serde::{Deserialize, Serialize};
use sha2::{Digest, Sha256};
use std::collections::{HashMap, HashSet};

pub(super) const INVALID: &str = "workspace_admin_invalid_confirmation";
pub(super) const MAX_PROJECTION: usize = 128 * 1024;
const MAX_TARGETS: usize = 4096;
const MAX_PATH_BYTES: usize = 192 * 1024;

#[derive(Clone, Copy, Debug, PartialEq, Serialize, Deserialize)]
#[serde(rename_all = "lowercase")]
pub(super) enum Capability {
    Count,
    Read,
    Delete,
}

#[derive(Clone, Deserialize)]
pub(super) struct Scope {
    session_id: String,
    session_key: String,
    root_binding: Binding,
    pub(super) capability: Capability,
    selected: Vec<Target>,
}

#[derive(Clone, Copy, Debug, Serialize, Deserialize, PartialEq)]
#[serde(rename_all = "lowercase")]
pub(super) enum Decision {
    Approved,
    Denied,
}

#[derive(Clone, Copy, Debug, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub(super) enum Interruption {
    Unavailable,
    Expired,
    RequesterClosed,
}

impl Interruption {
    pub fn from_code(code: &str) -> Self {
        match code {
            "workspace_admin_requester_closed" | "workspace_admin_peer_closed" => {
                Self::RequesterClosed
            }
            "workspace_confirmation_expired" | "workspace_admin_timeout" => Self::Expired,
            _ => Self::Unavailable,
        }
    }
    pub fn code(self) -> &'static str {
        match self {
            Self::Unavailable => "workspace_confirmation_unavailable",
            Self::Expired => "workspace_confirmation_expired",
            Self::RequesterClosed => "workspace_admin_requester_closed",
        }
    }
}

pub(super) trait UserConfirmation {
    fn live(&self) -> bool;
    fn choose(&self, plan: &Plan, expires: std::time::Instant) -> Check<Decision>;
}

#[derive(Clone, Debug, PartialEq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub(super) struct DecisionKey {
    pub request_id: String,
    pub operation_id: String,
    pub attempt: u32,
    pub plan_sha256: String,
}

#[derive(Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub(super) struct Plan {
    pub key: DecisionKey,
    pub expires_at_ms: u64,
    session_key: String,
    root_binding: Binding,
    capability: Capability,
    selected: Vec<String>,
    count: usize,
}

fn binding_bytes(id: &Binding) -> Check<[u8; 16]> {
    if !hex(&id.file_id, 32) {
        return Err(INVALID);
    }
    let mut result = [0; 16];
    for (i, byte) in result.iter_mut().enumerate() {
        *byte = u8::from_str_radix(&id.file_id[2 * i..2 * i + 2], 16).map_err(|_| INVALID)?;
    }
    if result == [0; 16] {
        return Err(INVALID);
    }
    Ok(result)
}

#[derive(Default)]
pub(super) struct Items {
    entries: Vec<Target>,
    paths: HashSet<String>,
    bindings: HashSet<Binding>,
    path_bytes: usize,
    digest: Sha256,
}

impl Items {
    pub fn add(&mut self, index: usize, item: Target) -> Check<()> {
        let path = &item.relative_path;
        let id = binding_bytes(&item.binding)?;
        if index != self.entries.len()
            || index >= MAX_TARGETS
            || !relative(path)
            || path.split('/').count() > 32
            || self.path_bytes + path.len() > MAX_PATH_BYTES
            || !self.paths.insert(path.clone())
            || !self.bindings.insert(item.binding.clone())
        {
            return Err(INVALID);
        }
        self.path_bytes += path.len();
        self.digest.update((path.len() as u32).to_le_bytes());
        self.digest.update(path.as_bytes());
        self.digest.update(item.binding.volume.to_le_bytes());
        self.digest.update(id);
        self.entries.push(item);
        Ok(())
    }

    pub fn bind(
        self,
        ticket: &Ticket,
        count: Option<usize>,
        digest: Option<&str>,
    ) -> Check<(Plan, HashSet<Target>)> {
        let hash = format!("{:x}", self.digest.finalize());
        if count != Some(self.entries.len()) || digest != Some(hash.as_str()) {
            return Err(INVALID);
        }
        let s = &ticket.scope;
        if s.session_id.is_empty()
            || s.session_id.len() > 4096
            || s.session_id.chars().any(char::is_control)
            || s.session_key != format!("session-{:x}", Sha256::digest(s.session_id.as_bytes()))
            || s.selected.len() > MAX_TARGETS
            || (s.capability == Capability::Read) == s.selected.is_empty()
        {
            return Err(INVALID);
        }
        binding_bytes(&s.root_binding)?;
        let mut selected = HashMap::new();
        let mut parents = HashSet::new();
        for t in &s.selected {
            if !relative(&t.relative_path)
                || t.relative_path == "."
                || t.relative_path.split('/').count() > 32
                || selected
                    .insert(t.relative_path.as_str(), &t.binding)
                    .is_some()
            {
                return Err(INVALID);
            }
            binding_bytes(&t.binding)?;
            for (i, _) in t.relative_path.match_indices('/') {
                parents.insert(&t.relative_path[..i]);
            }
        }
        for t in &self.entries {
            if t.relative_path == "." {
                if t.binding != s.root_binding {
                    return Err(INVALID);
                }
            } else if s.capability == Capability::Read
                && match selected.get(t.relative_path.as_str()) {
                    Some(id) => **id != t.binding,
                    None => !parents.contains(t.relative_path.as_str()),
                }
            {
                return Err(INVALID);
            }
        }
        let plan = Plan {
            key: DecisionKey {
                request_id: ticket.request_id.clone(),
                operation_id: ticket.operation_id.clone(),
                attempt: ticket.attempt,
                plan_sha256: hash,
            },
            expires_at_ms: ticket.expires_at_ms,
            session_key: s.session_key.clone(),
            root_binding: s.root_binding.clone(),
            capability: s.capability,
            count: self.entries.len(),
            selected: s.selected.iter().map(|t| t.relative_path.clone()).collect(),
        };
        plan.check_received(&ticket.request_id)?;
        // Only the verified coordinator retains the identities/names discovered
        // during privileged traversal. The user sees names already selected
        // by the originating read ticket.
        Ok((plan, self.entries.into_iter().collect()))
    }
}

impl Plan {
    pub fn check_received(&self, request: &str) -> Check<()> {
        if self.key.request_id != request
            || !request_id(request)
            || !identifier(&self.key.operation_id)
            || self.key.attempt == 0
            || !hex(&self.key.plan_sha256, 64)
            || self.count > MAX_TARGETS
            || !self
                .session_key
                .strip_prefix("session-")
                .is_some_and(|v| hex(v, 64))
            || self.selected.len() > MAX_TARGETS
            || (self.capability == Capability::Read) == self.selected.is_empty()
            || self
                .selected
                .iter()
                .any(|p| !relative(p) || p == "." || p.split('/').count() > 32)
        {
            return Err(INVALID);
        }
        binding_bytes(&self.root_binding)?;
        Ok(())
    }

    pub fn text(&self) -> String {
        let root = crate::paths::user_data_dir()
            .join("command-workspaces")
            .join(&self.session_key);
        let purpose = match self.capability {
            Capability::Count => "核算目录容量（枚举目录、读取文件属性）",
            Capability::Read => "读取已选文件",
            Capability::Delete => "为已批准的会话清理补足删除权限",
        };
        let mut text = String::from("工作区：");
        push_path(&mut text, &root.to_string_lossy());
        text.push_str(&format!("用途：{}\r\n", purpose));
        if !self.selected.is_empty() {
            text.push_str("\r\n已选文件：\r\n");
            for item in &self.selected {
                push_path(&mut text, item);
            }
        }
        text.push_str(&format!(
            "\r\n需要为当前普通 AF 用户补充权限的对象共 {} 个。",
            self.count
        ));
        text
    }
}

fn push_path(text: &mut String, path: &str) {
    // Escape formatting controls so a filename cannot rearrange the prompt.
    for c in path.chars() {
        if c.is_control()
            || matches!(c,'\u{061c}'|'\u{200e}'|'\u{200f}'|'\u{202a}'..='\u{202e}'|'\u{2066}'..='\u{2069}'|'\u{2028}'|'\u{2029}')
        {
            text.extend(c.escape_unicode());
        } else {
            text.push(c);
        }
    }
    text.push_str("\r\n");
}

#[cfg(test)]
pub(super) fn test_scope() -> Scope {
    Scope {
        session_id: "session".into(),
        session_key: format!("session-{:x}", Sha256::digest(b"session")),
        root_binding: Binding {
            volume: 1,
            file_id: "1".repeat(32),
        },
        capability: Capability::Count,
        selected: Vec::new(),
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    fn target(name: &str, key: &str) -> Target {
        Target {
            relative_path: name.into(),
            binding: Binding {
                volume: 1,
                file_id: key.repeat(32),
            },
        }
    }
    fn ticket(scope: Scope) -> Ticket {
        Ticket {
            schema_version: 1,
            request_id: "a".repeat(32),
            operation_id: "op".into(),
            attempt: 1,
            expires_at_ms: 12345,
            scope,
        }
    }
    fn items_one(t: Target) -> (Items, String) {
        let mut items = Items::default();
        items.add(0, t).unwrap();
        let hash = format!("{:x}", items.digest.clone().finalize());
        (items, hash)
    }
    #[test]
    fn high_side_count_and_delete_names_never_enter_gui_projection() {
        for capability in [Capability::Count, Capability::Delete] {
            let mut scope = test_scope();
            scope.capability = capability;
            let (items, hash) = items_one(target("privileged-name", "b"));
            let (prompt, members) = items.bind(&ticket(scope), Some(1), Some(&hash)).unwrap();
            assert_eq!(members.len(), 1);
            assert!(!serde_json::to_string(&prompt)
                .unwrap()
                .contains("privileged-name"));
            assert!(!prompt.text().contains("privileged-name"));
        }
    }
    #[test]
    fn read_scope_binds_selected_file_ids_and_only_their_ancestors() {
        let mut s = test_scope();
        s.capability = Capability::Read;
        s.selected = vec![target("选择/图像", "b")];
        for path in [target("未选择", "c"), target("选择/图像", "d")] {
            let (items, hash) = items_one(path);
            assert!(items
                .bind(&ticket(s.clone()), Some(1), Some(&hash))
                .is_err());
        }
        let (items, hash) = items_one(target("选择", "c"));
        let (p, _) = items.bind(&ticket(s), Some(1), Some(&hash)).unwrap();
        assert!(p.text().contains("选择/图像"));
    }
    #[test]
    fn item_order_identity_and_digest_are_checked_before_display() {
        let t = target("one", "b");
        let mut items = Items::default();
        assert!(items.add(1, t.clone()).is_err());
        items.add(0, t.clone()).unwrap();
        assert!(items.add(1, t.clone()).is_err());
        let (items, _) = items_one(t);
        assert!(items
            .bind(&ticket(test_scope()), Some(1), Some(&"f".repeat(64)))
            .is_err());
    }
}
