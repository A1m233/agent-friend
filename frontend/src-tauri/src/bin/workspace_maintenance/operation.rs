//! The authenticated transport supplies an already validated lease and actor.
//! This layer preflights the complete target set before making a single grant.

use super::{
    descriptor::{Capability, Descriptor},
    objects::{component, Access, Binding, Error, Object, PinnedRoot, Result},
};
use std::{
    collections::{BTreeMap, HashMap, HashSet},
    time::{Duration, Instant},
};

const MAX_ENTRIES: usize = 4096;
const MAX_DEPTH: usize = 32;
const MAX_REPORT: usize = 192 * 1024;
const MAX_TIME: Duration = Duration::from_secs(15);

pub(crate) enum Selection<'a> {
    Count,
    Read(&'a BTreeMap<String, Binding>),
    Delete,
}

pub(crate) struct Authorization<'a> {
    pub(crate) session_key: &'a str,
    pub(crate) root: Binding,
    pub(crate) host_sid: &'a [u8],
    pub(crate) original_sids: &'a [Vec<u8>],
    pub(crate) selection: Selection<'a>,
    pub(crate) expires: Instant,
}

pub(crate) trait Journal {
    /// Called within the time budget, including during preflight, to observe cancellation.
    fn check(&self) -> Result<()>;
    /// Ask for approval of this exact pinned set; a rejection leaves every DACL untouched.
    fn confirm(&mut self, targets: &[(String, Binding)], expires: Instant) -> Result<()>;
    /// Persist the target before the first possible side effect.
    fn before_change(&mut self, relative: &str, binding: Binding) -> Result<()>;
    /// The kernel already accepted the change. A later readback may still fail.
    fn changed(&mut self, relative: &str, binding: Binding) -> Result<()>;
}

pub(crate) struct Outcome {
    pub(crate) phase: &'static str,
    pub(crate) inspected: usize,
    pub(crate) changed: Vec<(String, Binding)>,
    pub(crate) first_error: Option<(String, Error)>,
}

pub(crate) fn maintain(
    root: &PinnedRoot,
    auth: &Authorization<'_>,
    journal: &mut impl Journal,
) -> Outcome {
    let mut outcome = Outcome {
        phase: "preflight",
        inspected: 0,
        changed: Vec::new(),
        first_error: None,
    };
    let mut location = ".".to_owned();
    if let Err(error) = perform(root, auth, journal, &mut outcome, &mut location) {
        outcome.first_error = Some((location, error));
    }
    outcome
}

struct Node {
    relative: String,
    item: Object,
    grant: Option<(Descriptor, Descriptor)>,
}

struct Plan {
    nodes: Vec<Node>,
    seen: HashSet<Binding>,
    report_bytes: usize,
}

fn check(deadline: Instant, journal: &impl Journal) -> Result<()> {
    if Instant::now() >= deadline {
        return Err("workspace_maintenance_timeout".into());
    }
    journal.check()
}

impl Plan {
    fn add(
        &mut self,
        parent: usize,
        name: &str,
        directory: bool,
        expected: Option<Binding>,
        auth: &Authorization<'_>,
        capability: Capability,
    ) -> Result<usize> {
        let source = &self.nodes[parent];
        let relative = if parent == 0 {
            name.to_owned()
        } else {
            format!("{}/{}", source.relative, name)
        };
        if self.nodes.len() > MAX_ENTRIES
            || relative.split('/').count() > MAX_DEPTH
            || relative.len() > 4096
        {
            return Err("workspace_maintenance_limit".into());
        }
        let mut item = source.item.child(name, directory, Access::Inspect)?;
        if expected.is_some_and(|id| id != item.binding) {
            return Err("workspace_object_changed".into());
        }
        if !self.seen.insert(item.binding) {
            return Err("workspace_unsafe_object".into());
        }
        let before = item.descriptor()?;
        // Host-owned cache objects never receive a sandbox/host grant.
        let grant = if before.owner == auth.host_sid {
            None
        } else if !auth.original_sids.contains(&before.owner) {
            return Err("workspace_unknown_owner".into());
        } else if let Some(next) =
            before.plan(&before.owner, auth.host_sid, capability, directory)?
        {
            let writable = item.reopen(Access::Maintain)?;
            if writable.descriptor()? != before {
                return Err("workspace_object_changed".into());
            }
            item = writable;
            // Reserve the JSON-escaped name and the complete wire binding.
            let encoded = serde_json::to_string(&relative)
                .map_err(|_| Error::from("workspace_maintenance_report_limit"))?;
            self.report_bytes += 128 + encoded.len();
            if self.report_bytes > MAX_REPORT {
                return Err("workspace_maintenance_report_limit".into());
            }
            Some((before, next))
        } else {
            None
        };
        self.nodes.push(Node {
            relative,
            item,
            grant,
        });
        Ok(self.nodes.len() - 1)
    }
}

fn perform(
    root: &PinnedRoot,
    auth: &Authorization<'_>,
    journal: &mut impl Journal,
    outcome: &mut Outcome,
    location: &mut String,
) -> Result<()> {
    let deadline = auth.expires.min(Instant::now() + MAX_TIME);
    check(deadline, journal)?;
    if root.session_key.as_deref() != Some(auth.session_key) || root.root().binding != auth.root {
        return Err("workspace_object_changed".into());
    }
    if !super::descriptor::account_sid(auth.host_sid)
        || auth.original_sids.is_empty()
        || auth.original_sids.len() > 2
        || auth
            .original_sids
            .iter()
            .any(|sid| !super::descriptor::account_sid(sid) || auth.host_sid == sid)
    {
        return Err("workspace_invalid_host_identity".into());
    }
    let top = root.root().reopen(Access::Inspect)?;
    if top.descriptor()?.owner != auth.host_sid {
        return Err("workspace_root_owner_mismatch".into());
    }
    let mut plan = Plan {
        nodes: vec![Node {
            relative: ".".to_owned(),
            item: top,
            grant: None,
        }],
        seen: HashSet::from([auth.root]),
        report_bytes: 0,
    };
    match &auth.selection {
        Selection::Count | Selection::Delete => {
            let capability = if matches!(auth.selection, Selection::Count) {
                Capability::Count
            } else {
                Capability::Delete
            };
            let mut index = 0;
            while index < plan.nodes.len() {
                check(deadline, journal)?;
                let node = &plan.nodes[index];
                if node.item.directory {
                    let parent_path = node.relative.clone();
                    *location = parent_path.clone();
                    let mut children = Vec::new();
                    node.item.entries(
                        |name, directory, binding| {
                            check(deadline, journal)?;
                            if outcome.inspected + children.len() >= MAX_ENTRIES {
                                return Err("workspace_maintenance_limit".into());
                            }
                            children.push((name, directory, binding));
                            Ok(())
                        },
                        || check(deadline, journal),
                    )?;
                    for (name, directory, binding) in children {
                        check(deadline, journal)?;
                        *location = if index == 0 {
                            name.clone()
                        } else {
                            format!("{parent_path}/{name}")
                        };
                        outcome.inspected += 1;
                        plan.add(index, &name, directory, Some(binding), auth, capability)?;
                    }
                }
                index += 1;
            }
        }
        Selection::Read(selected) => {
            if selected.is_empty() || selected.len() > MAX_ENTRIES {
                return Err("workspace_invalid_selection".into());
            }
            let mut parents = HashMap::new();
            for (path, expected) in *selected {
                *location = path.clone();
                if path.len() > 4096 || path.split('/').count() > MAX_DEPTH {
                    return Err("workspace_maintenance_limit".into());
                }
                let mut index = 0;
                let mut prefix = String::new();
                let mut parts = path.split('/').peekable();
                while let Some(name) = parts.next() {
                    component(name)?;
                    check(deadline, journal)?;
                    if !prefix.is_empty() {
                        prefix.push('/');
                    }
                    prefix.push_str(name);
                    *location = prefix.clone();
                    let directory = parts.peek().is_some();
                    if directory {
                        if let Some(&known) = parents.get(&prefix) {
                            index = known;
                            continue;
                        }
                    }
                    outcome.inspected += 1;
                    index = plan.add(
                        index,
                        name,
                        directory,
                        (!directory).then_some(*expected),
                        auth,
                        Capability::Read,
                    )?;
                    if directory {
                        parents.insert(prefix.clone(), index);
                    }
                }
            }
        }
    }
    let targets = plan
        .nodes
        .iter()
        .filter(|node| node.grant.is_some())
        .map(|node| (node.relative.clone(), node.item.binding))
        .collect::<Vec<_>>();
    let remaining = deadline
        .checked_duration_since(Instant::now())
        .ok_or("workspace_maintenance_timeout")?;
    outcome.phase = "awaiting_confirmation";
    journal.confirm(&targets, auth.expires)?;
    apply(
        &plan.nodes,
        auth.expires.min(Instant::now() + remaining),
        journal,
        outcome,
        location,
    )
}

fn apply(
    nodes: &[Node],
    deadline: Instant,
    journal: &mut impl Journal,
    outcome: &mut Outcome,
    location: &mut String,
) -> Result<()> {
    outcome.phase = "applying";
    for node in nodes {
        let Some((before, next)) = &node.grant else {
            continue;
        };
        *location = node.relative.clone();
        check(deadline, journal)?;
        journal.before_change(location, node.item.binding)?;
        check(deadline, journal)?;
        node.item.set_dacl(before, next)?;
        outcome.changed.push((location.clone(), node.item.binding));
        journal.changed(location, node.item.binding)?;
        node.item.recheck()?;
        if node.item.descriptor()? != *next {
            return Err("workspace_grant_verification_failed".into());
        }
    }
    check(deadline, journal)?;
    outcome.phase = "complete";
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::{
        fs,
        path::PathBuf,
        sync::atomic::{AtomicU64, Ordering},
        time::SystemTime,
    };
    static SEQUENCE: AtomicU64 = AtomicU64::new(0);

    struct Fixture {
        parent: PathBuf,
        workspace: PathBuf,
        key: String,
    }
    impl Fixture {
        fn new() -> Self {
            let name = format!(
                "af-wm-core-{}-{}-{}",
                std::process::id(),
                SystemTime::now()
                    .duration_since(SystemTime::UNIX_EPOCH)
                    .unwrap()
                    .as_nanos(),
                SEQUENCE.fetch_add(1, Ordering::Relaxed)
            );
            let parent = std::env::temp_dir().join(name);
            fs::create_dir(&parent).unwrap();
            let key = format!("session-{}", "1".repeat(64));
            let workspace = parent.join("command-workspaces").join(&key);
            fs::create_dir_all(&workspace).unwrap();
            Self {
                parent,
                workspace,
                key,
            }
        }
    }
    impl Drop for Fixture {
        fn drop(&mut self) {
            fs::remove_dir_all(&self.parent).unwrap();
        }
    }
    #[derive(Default)]
    struct Receipt {
        before: usize,
        changed: usize,
        cancelled: bool,
        fail_publication: bool,
    }
    impl Journal for Receipt {
        fn confirm(&mut self, _targets: &[(String, Binding)], _expires: Instant) -> Result<()> {
            self.check()
        }
        fn check(&self) -> Result<()> {
            if self.cancelled {
                Err("workspace_cancelled".into())
            } else {
                Ok(())
            }
        }
        fn before_change(&mut self, _relative: &str, _id: Binding) -> Result<()> {
            self.before += 1;
            Ok(())
        }
        fn changed(&mut self, _relative: &str, _id: Binding) -> Result<()> {
            self.changed += 1;
            if self.fail_publication {
                Err("workspace_publication_failed".into())
            } else {
                Ok(())
            }
        }
    }

    // Synthetic identifier in a nonexistent domain. No real account is used
    // or provisioned. These tests exercise ordinary, disposable file objects.
    fn test_sid() -> Vec<u8> {
        let mut sid = vec![1, 5, 0, 0, 0, 0, 0, 5];
        for part in [21u32, 0, 0, 0, 123456] {
            sid.extend_from_slice(&part.to_le_bytes());
        }
        sid
    }

    #[test]
    fn real_object_grant_preserves_child_and_exact_descriptor() {
        let privileges = crate::identity::active_privileges().unwrap();
        let fixture = Fixture::new();
        fs::create_dir(fixture.workspace.join("tree")).unwrap();
        fs::write(fixture.workspace.join("tree/asset"), b"asset").unwrap();
        let root = PinnedRoot::open(&fixture.workspace).unwrap();
        let folder = root.root().child("tree", true, Access::Maintain).unwrap();
        let child = folder.child("asset", false, Access::Inspect).unwrap();
        let baseline = child.descriptor().unwrap();
        let before = folder.descriptor().unwrap();
        let next = before
            .plan(&before.owner, &test_sid(), Capability::Count, true)
            .unwrap()
            .unwrap();
        folder.set_dacl(&before, &next).unwrap();
        assert_eq!(crate::identity::active_privileges().unwrap(), privileges);
        folder.recheck().unwrap();
        assert_eq!(folder.descriptor().unwrap(), next);
        assert_eq!(child.descriptor().unwrap(), baseline);
        assert!(folder.set_dacl(&before, &next).is_err());
        assert!(fs::rename(
            fixture.workspace.join("tree"),
            fixture.workspace.join("replacement")
        )
        .is_err());
        drop(child);
        drop(folder);
        fs::rename(
            fixture.workspace.join("tree"),
            fixture.workspace.join("renamed"),
        )
        .unwrap();
    }

    #[test]
    fn accepted_write_before_publication_failure_is_reported_once() {
        let fixture = Fixture::new();
        let root = PinnedRoot::open(&fixture.workspace).unwrap();
        let mut nodes = Vec::new();
        let mut baselines = Vec::new();
        for name in ["first", "second"] {
            fs::write(fixture.workspace.join(name), b"unchanged contents").unwrap();
            let item = root.root().child(name, false, Access::Maintain).unwrap();
            let before = item.descriptor().unwrap();
            let after = before
                .plan(&before.owner, &test_sid(), Capability::Count, false)
                .unwrap()
                .unwrap();
            baselines.push((before.clone(), after.clone()));
            nodes.push(Node {
                relative: name.into(),
                item,
                grant: Some((before, after)),
            });
        }
        let mut journal = Receipt {
            fail_publication: true,
            ..Receipt::default()
        };
        let mut outcome = Outcome {
            phase: "preflight",
            inspected: 2,
            changed: Vec::new(),
            first_error: None,
        };
        let error = apply(
            &nodes,
            Instant::now() + MAX_TIME,
            &mut journal,
            &mut outcome,
            &mut String::new(),
        )
        .unwrap_err();
        assert_eq!(error.code, "workspace_publication_failed");
        assert_eq!(outcome.phase, "applying");
        assert_eq!(outcome.changed, [("first".into(), nodes[0].item.binding)]);
        assert_eq!((journal.before, journal.changed), (1, 1));
        assert_eq!(nodes[0].item.descriptor().unwrap(), baselines[0].1);
        assert_eq!(nodes[1].item.descriptor().unwrap(), baselines[1].0);
    }

    #[test]
    fn bound_root_host_assets_and_selected_file_replacement() {
        let fixture = Fixture::new();
        fs::write(fixture.workspace.join("asset"), b"old").unwrap();
        let root = PinnedRoot::open(&fixture.workspace).unwrap();
        let host = root
            .root()
            .reopen(Access::Inspect)
            .unwrap()
            .descriptor()
            .unwrap()
            .owner;
        let actor = test_sid();
        let original = root
            .root()
            .child("asset", false, Access::Inspect)
            .unwrap()
            .binding;
        let target = BTreeMap::from([("asset".to_owned(), original)]);
        let mut auth = Authorization {
            session_key: &fixture.key,
            root: root.root().binding,
            host_sid: &host,
            original_sids: std::slice::from_ref(&actor),
            selection: Selection::Count,
            expires: Instant::now() + MAX_TIME,
        };
        let mut journal = Receipt::default();
        for selection in [
            Selection::Count,
            Selection::Read(&target),
            Selection::Delete,
        ] {
            auth.selection = selection;
            let result = maintain(&root, &auth, &mut journal);
            assert_eq!(result.first_error, None);
            assert_eq!(result.inspected, 1);
            assert!(result.changed.is_empty());
        }
        fs::rename(
            fixture.workspace.join("asset"),
            fixture.workspace.join("old"),
        )
        .unwrap();
        fs::write(fixture.workspace.join("asset"), b"replacement").unwrap();
        auth.selection = Selection::Read(&target);
        let result = maintain(&root, &auth, &mut journal);
        assert_eq!(
            result.first_error.unwrap().1.code,
            "workspace_object_changed"
        );
        assert!(result.changed.is_empty());
        auth.root.file_id = [1; 16];
        assert_eq!(
            maintain(&root, &auth, &mut journal)
                .first_error
                .unwrap()
                .1
                .code,
            "workspace_object_changed"
        );
        assert_eq!((journal.before, journal.changed), (0, 0));
    }

    #[test]
    fn hardlink_depth_expiry_and_cancellation_stop_in_preflight() {
        let fixture = Fixture::new();
        let source = fixture.parent.join("outside");
        fs::write(&source, b"outside").unwrap();
        let link = fixture.workspace.join("link");
        fs::hard_link(&source, &link).unwrap();
        let root = PinnedRoot::open(&fixture.workspace).unwrap();
        let host = root
            .root()
            .reopen(Access::Inspect)
            .unwrap()
            .descriptor()
            .unwrap()
            .owner;
        let actor = test_sid();
        let mut auth = Authorization {
            session_key: &fixture.key,
            root: root.root().binding,
            host_sid: &host,
            original_sids: std::slice::from_ref(&actor),
            selection: Selection::Delete,
            expires: Instant::now() + MAX_TIME,
        };
        let mut journal = Receipt::default();
        let result = maintain(&root, &auth, &mut journal);
        assert_eq!(
            result.first_error.unwrap().1.code,
            "workspace_unsafe_object"
        );
        assert_eq!(result.phase, "preflight");
        fs::remove_file(&link).unwrap();
        let mut nested = fixture.workspace.clone();
        for _ in 0..=MAX_DEPTH {
            nested.push("d");
        }
        fs::create_dir_all(nested).unwrap();
        assert_eq!(
            maintain(&root, &auth, &mut journal)
                .first_error
                .unwrap()
                .1
                .code,
            "workspace_maintenance_limit"
        );
        journal.cancelled = true;
        assert_eq!(
            maintain(&root, &auth, &mut journal)
                .first_error
                .unwrap()
                .1
                .code,
            "workspace_cancelled"
        );
        auth.expires = Instant::now();
        assert_eq!(
            maintain(&root, &auth, &mut journal)
                .first_error
                .unwrap()
                .1
                .code,
            "workspace_maintenance_timeout"
        );
        assert_eq!(fs::read(&source).unwrap(), b"outside");
        assert_eq!((journal.before, journal.changed), (0, 0));
    }
    #[test]
    fn path_components_reject_device_traversal_and_streams() {
        for name in [
            "..", ".", "", "a/b", "x\\y", "c:ads", "aux.txt", "COM¹", "a.", "a ", "x\n", "a*",
        ] {
            assert!(component(name).is_err(), "{name:?}");
        }
        assert!(component("image.png").is_ok());
    }

    #[test]
    fn ordinary_ticket_is_read_through_the_same_pinned_file() {
        let fixture = Fixture::new();
        let bytes = br#"{"schema_version":1}"#;
        // TEMP may grant unrelated local principals write access. Create the
        // ticket with the same protected supplier boundary as the producer.
        {
            use std::{io::Write, mem::size_of, os::windows::io::FromRawHandle};
            use windows::{
                core::{w, PCWSTR},
                Win32::{
                    Foundation::{LocalFree, GENERIC_WRITE, HLOCAL},
                    Security::{
                        Authorization::{
                            ConvertStringSecurityDescriptorToSecurityDescriptorW, SDDL_REVISION_1,
                        },
                        PSECURITY_DESCRIPTOR, SECURITY_ATTRIBUTES,
                    },
                    Storage::FileSystem::{
                        CreateFileW, CREATE_NEW, FILE_ATTRIBUTE_NORMAL, FILE_SHARE_NONE,
                    },
                },
            };
            let path =
                crate::image_security::wide(fixture.workspace.join("ticket.json").as_os_str());
            let mut sd = PSECURITY_DESCRIPTOR::default();
            unsafe {
                ConvertStringSecurityDescriptorToSecurityDescriptorW(
                    w!("D:P(A;;FA;;;OW)(A;;FA;;;SY)(A;;FA;;;BA)"),
                    SDDL_REVISION_1,
                    &mut sd,
                    None,
                )
                .unwrap();
            }
            let attributes = SECURITY_ATTRIBUTES {
                nLength: size_of::<SECURITY_ATTRIBUTES>() as u32,
                lpSecurityDescriptor: sd.0,
                bInheritHandle: false.into(),
            };
            let handle = unsafe {
                CreateFileW(
                    PCWSTR(path.as_ptr()),
                    GENERIC_WRITE.0,
                    FILE_SHARE_NONE,
                    Some(&attributes),
                    CREATE_NEW,
                    FILE_ATTRIBUTE_NORMAL,
                    None,
                )
            };
            unsafe {
                LocalFree(Some(HLOCAL(sd.0)));
            }
            let mut file = unsafe { fs::File::from_raw_handle(handle.unwrap().0) };
            file.write_all(bytes).unwrap();
        }
        let root = PinnedRoot::open(&fixture.workspace).unwrap();
        let item = root
            .root()
            .child("ticket.json", false, Access::Supply)
            .unwrap();
        let owner = item.descriptor().unwrap().owner;
        assert!(item.ticket(&test_sid()).is_err());
        assert_eq!(item.ticket(&owner).unwrap(), bytes);
        assert!(fs::rename(
            fixture.workspace.join("ticket.json"),
            fixture.workspace.join("later")
        )
        .is_err());
    }
    #[test]
    fn reparse_point_is_never_followed() {
        let fixture = Fixture::new();
        let target = fixture.parent.join("outside");
        fs::create_dir(&target).unwrap();
        let link = fixture.workspace.join("link");
        if let Err(error) = std::os::windows::fs::symlink_dir(&target, &link) {
            if error.raw_os_error() == Some(1314) {
                return;
            } // Privilege absent on this host.
            panic!("{error}");
        }
        let root = PinnedRoot::open(&fixture.workspace).unwrap();
        assert!(root.root().child("link", true, Access::Inspect).is_err());
        let result = root
            .root()
            .entries(|_, _, _| panic!("reparse entry accepted"), || Ok(()));
        assert_eq!(result.unwrap_err().code, "workspace_unsafe_object");
    }
}
