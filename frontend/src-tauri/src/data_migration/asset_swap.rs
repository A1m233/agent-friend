//! The three locations collectively identify the last completed rename.
//! Moves always target a vacant path, including while undoing an interrupted undo.
use super::archive::{source_hash, ArchivePayload};
use crate::paths;
use serde::{Deserialize, Serialize};
use sha2::{Digest, Sha256};
use std::{collections::BTreeMap, fs, io, path::Path};

const FIXED: &[&str] = &[
    "sessions",
    "attachments",
    "memory",
    "personas",
    paths::NOTIFICATION_SOUNDS_DIR,
    ".cli_history",
];
const CHANGED: &str = "migration_state_changed";
pub(super) type Contents = BTreeMap<String, String>;

fn regular(path: &Path) -> Result<Option<fs::Metadata>, String> {
    let meta = match fs::symlink_metadata(path) {
        Ok(m) => m,
        Err(e) if e.kind() == io::ErrorKind::NotFound => return Ok(None),
        Err(e) => return Err(format!("migration_asset_read_failed: {e}")),
    };
    #[cfg(windows)]
    {
        use std::os::windows::fs::MetadataExt;
        if meta.file_attributes() & 0x400 != 0 {
            return Err("migration_asset_link_rejected".into());
        }
    }
    if !meta.is_dir() && !meta.is_file() {
        return Err("migration_asset_link_rejected".into());
    }
    Ok(Some(meta))
}

fn children(path: &Path) -> Result<Vec<String>, String> {
    let Some(_) = regular(path)? else {
        return Ok(Vec::new());
    };
    let mut entries = fs::read_dir(path)
        .map_err(|e| format!("migration_asset_read_failed: {e}"))?
        .map(|entry| {
            entry
                .map_err(|e| format!("migration_asset_read_failed: {e}"))?
                .file_name()
                .into_string()
                .map_err(|_| "migration_invalid_asset_name".to_string())
        })
        .collect::<Result<Vec<_>, _>>()?;
    entries.sort();
    Ok(entries)
}

pub(super) fn digest(path: &Path) -> Result<Option<String>, String> {
    let Some(meta) = regular(path)? else {
        return Ok(None);
    };
    if meta.is_file() {
        let (_, sum) = source_hash(&ArchivePayload::File(path.to_owned()))?;
        return Ok(Some(format!(
            "{:x}",
            Sha256::digest(format!("file-v1:{sum}").as_bytes())
        )));
    }
    let mut hash = Sha256::new();
    hash.update(b"directory-v1");
    for name in children(path)? {
        hash.update((name.len() as u64).to_le_bytes());
        hash.update(name.as_bytes());
        hash.update(digest(&path.join(name))?.ok_or(CHANGED)?.as_bytes());
    }
    Ok(Some(format!("{:x}", hash.finalize())))
}

// Read only the switched roots. The bundled avatar tree stays in place.
pub(super) fn contents(root: &Path) -> Result<Contents, String> {
    regular(root)?;
    let mut map = Contents::new();
    for name in FIXED {
        if let Some(id) = digest(&root.join(name))? {
            map.insert(name.to_string(), id);
        }
    }
    for child in children(&root.join("avatar-models"))? {
        if child.eq_ignore_ascii_case("builtin") {
            continue;
        }
        let path = format!("avatar-models/{child}");
        map.insert(path.clone(), digest(&root.join(&path))?.ok_or(CHANGED)?);
    }
    Ok(map)
}

#[derive(Debug, Clone, PartialEq, Eq, Deserialize, Serialize)]
pub(super) struct Step {
    name: String,
    incoming: bool,
    digest: String,
}

impl Step {
    fn valid_name(&self) -> bool {
        FIXED.contains(&self.name.as_str())
            || self
                .name
                .strip_prefix("avatar-models/")
                .is_some_and(|name| {
                    !name.is_empty()
                        && ![".", ".."].contains(&name)
                        && !name.eq_ignore_ascii_case("builtin")
                        && !name.contains(['\\', '/', ':', '\0'])
                        && !name.ends_with([' ', '.'])
                })
    }
}

pub(super) fn valid_steps(steps: &[Step]) -> bool {
    let mut previous = None;
    for step in steps {
        let key = (step.incoming, step.name.as_str());
        if previous.is_some_and(|prev| prev >= key)
            || !step.valid_name()
            || step.digest.len() != 64
            || !step
                .digest
                .bytes()
                .all(|ch| ch.is_ascii_hexdigit() && !ch.is_ascii_uppercase())
        {
            return false;
        }
        previous = Some(key);
    }
    true
}

pub(super) fn plan(root: &Path, staging: &Path) -> Result<Vec<Step>, String> {
    if children(&staging.join("avatar-models"))?
        .iter()
        .any(|s| s.eq_ignore_ascii_case("builtin"))
    {
        return Err("migration_builtin_avatar_rejected".into());
    }
    let mut moves = Vec::new();
    for (incoming, dir) in [(false, root), (true, staging)] {
        for (name, digest) in contents(dir)? {
            moves.push(Step {
                name,
                incoming,
                digest,
            });
        }
    }
    if !valid_steps(&moves) {
        return Err(CHANGED.into());
    }
    Ok(moves)
}

pub(super) struct Locations<'a> {
    pub active: &'a Path,
    pub staging: &'a Path,
    pub old: &'a Path,
}

impl Locations<'_> {
    pub fn check(&self, steps: &[Step], cursor: usize) -> Result<bool, String> {
        if cursor > steps.len() {
            return Err(CHANGED.into());
        }
        let mut active = Contents::new();
        let mut old = Contents::new();
        let mut staging = Contents::new();
        for (index, step) in steps.iter().enumerate() {
            let map = match (step.incoming, index < cursor) {
                (true, false) => &mut staging,
                (false, true) => &mut old,
                _ => &mut active,
            };
            if map.insert(step.name.clone(), step.digest.clone()).is_some() {
                return Err(CHANGED.into());
            }
        }
        Ok(old == contents(self.old)?
            && staging == contents(self.staging)?
            && active == contents(self.active)?)
    }

    pub fn locate(
        &self,
        steps: &[Step],
        cursor: usize,
        moving: bool,
        undo: bool,
    ) -> Result<usize, String> {
        if self.check(steps, cursor)? {
            return Ok(cursor);
        }
        if moving {
            let other = if undo {
                cursor.checked_sub(1)
            } else {
                cursor.checked_add(1)
            }
            .ok_or(CHANGED)?;
            if self.check(steps, other)? {
                return Ok(other);
            }
        }
        Err(CHANGED.into())
    }

    pub fn perform(&self, step: &Step, undo: bool) -> Result<(), String> {
        let (from, to) = if step.incoming {
            (self.staging, self.active)
        } else {
            (self.active, self.old)
        };
        let (from, to) = if undo { (to, from) } else { (from, to) };
        // Untrusted journal strings must never choose a path outside managed assets.
        if !step.valid_name() {
            return Err("migration_invalid_asset_name".into());
        }
        let source = from.join(&step.name);
        let target = to.join(&step.name);
        let parent = target.parent().ok_or(CHANGED)?;
        fs::create_dir_all(parent).map_err(|e| format!("migration_target_prepare_failed: {e}"))?;
        regular(parent)?;
        if regular(&target)?.is_some() {
            return Err(CHANGED.into());
        }
        fs::rename(&source, &target).map_err(|e| format!("migration_file_move_failed: {e}"))
    }
}

// Index maintenance can update the memory database and derived indices. Only
// adopt the resulting tree after verifying that the owned service stopped.
pub(super) fn refreshed(steps: &mut Vec<Step>, active: &Path) -> Result<(), String> {
    let found = contents(active)?;
    let mutable = |name: &str| matches!(name, "memory" | "sessions" | "personas");
    let expected = steps
        .iter()
        .filter(|s| s.incoming && !mutable(&s.name))
        .map(|s| (&s.name, &s.digest));
    if !expected.eq(found.iter().filter(|(k, _)| !mutable(k))) {
        return Err(CHANGED.into());
    }
    steps.retain(|step| !step.incoming);
    steps.extend(found.into_iter().map(|(name, digest)| Step {
        name,
        digest,
        incoming: true,
    }));
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;

    fn fixture() -> std::path::PathBuf {
        let root = std::env::temp_dir().join(format!("af-transaction-{}", rand::random::<u64>()));
        for (tree, value) in [("active", "original"), ("staging", "incoming")] {
            for slot in ["avatar-models/user", "sessions", "attachments"] {
                let dir = root.join(tree).join(slot);
                fs::create_dir_all(&dir).unwrap();
                fs::write(dir.join("item"), value).unwrap();
            }
        }
        fs::create_dir_all(root.join("active/avatar-models/builtin")).unwrap();
        fs::write(root.join("active/avatar-models/builtin/item"), "shipped").unwrap();
        fs::write(root.join("active/.cli_history"), "history").unwrap();
        root
    }

    #[test]
    fn every_rename_can_be_recognized_and_reversed_after_a_second_interruption() {
        let root = fixture();
        let paths = Locations {
            active: &root.join("active"),
            staging: &root.join("staging"),
            old: &root.join("old"),
        };
        let moves = plan(paths.active, paths.staging).unwrap();
        for (i, step) in moves.iter().enumerate() {
            assert_eq!(paths.locate(&moves, i, true, false).unwrap(), i);
            paths.perform(step, false).unwrap();
            assert_eq!(paths.locate(&moves, i, true, false).unwrap(), i + 1);
        }
        for (i, step) in moves.iter().enumerate().rev() {
            assert_eq!(paths.locate(&moves, i + 1, true, true).unwrap(), i + 1);
            paths.perform(step, true).unwrap();
            assert_eq!(paths.locate(&moves, i + 1, true, true).unwrap(), i);
        }
        assert_eq!(
            fs::read_to_string(paths.active.join("sessions/item")).unwrap(),
            "original"
        );
        assert_eq!(
            fs::read_to_string(paths.active.join("avatar-models/builtin/item")).unwrap(),
            "shipped"
        );
        fs::remove_dir_all(root).unwrap();
    }

    #[test]
    fn failed_undo_preserves_originals_and_manual_writes_without_overwrite() {
        let root = fixture();
        let paths = Locations {
            active: &root.join("active"),
            staging: &root.join("staging"),
            old: &root.join("old"),
        };
        let moves = plan(paths.active, paths.staging).unwrap();
        let i = moves
            .iter()
            .position(|m| m.name == "sessions" && !m.incoming)
            .unwrap();
        for step in &moves[..=i] {
            paths.perform(step, false).unwrap();
        }
        let newly_created = paths.active.join("sessions");
        fs::create_dir_all(&newly_created).unwrap();
        fs::write(newly_created.join("new"), "after").unwrap();
        assert!(paths.locate(&moves, i + 1, true, true).is_err());
        assert!(paths.perform(&moves[i], true).is_err());
        assert_eq!(
            fs::read_to_string(newly_created.join("new")).unwrap(),
            "after"
        );
        assert_eq!(
            fs::read_to_string(paths.old.join("sessions/item")).unwrap(),
            "original"
        );
        fs::remove_dir_all(root).unwrap();
    }

    #[test]
    fn unknown_write_under_incoming_tree_blocks_undo() {
        let root = fixture();
        let paths = Locations {
            active: &root.join("active"),
            staging: &root.join("staging"),
            old: &root.join("old"),
        };
        let moves = plan(paths.active, paths.staging).unwrap();
        for step in &moves {
            paths.perform(step, false).unwrap();
        }
        fs::write(paths.active.join("sessions/item"), "unaccounted").unwrap();
        assert!(paths.locate(&moves, moves.len(), true, true).is_err());
        assert_eq!(
            fs::read_to_string(paths.active.join("sessions/item")).unwrap(),
            "unaccounted"
        );
        fs::remove_dir_all(root).unwrap();
    }

    #[cfg(windows)]
    #[test]
    fn locked_incoming_file_allows_undo_after_release() {
        use std::os::windows::fs::OpenOptionsExt;
        let root = fixture();
        let paths = Locations {
            active: &root.join("active"),
            staging: &root.join("staging"),
            old: &root.join("old"),
        };
        let path = paths.staging.join(".cli_history");
        fs::write(&path, "new").unwrap();
        let moves = plan(paths.active, paths.staging).unwrap();
        let i = moves
            .iter()
            .position(|m| m.name == ".cli_history" && m.incoming)
            .unwrap();
        for step in &moves[..i] {
            paths.perform(step, false).unwrap();
        }
        let locked = fs::OpenOptions::new()
            .read(true)
            .share_mode(0)
            .open(&path)
            .unwrap();
        assert!(paths.perform(&moves[i], false).is_err());
        drop(locked);
        assert_eq!(paths.locate(&moves, i, true, false).unwrap(), i);
        for step in moves[..i].iter().rev() {
            paths.perform(step, true).unwrap();
        }
        assert!(paths.check(&moves, 0).unwrap());
        fs::write(paths.active.join("sessions/new-turn"), "after rollback").unwrap();
        assert_eq!(
            fs::read_to_string(paths.active.join("sessions/new-turn")).unwrap(),
            "after rollback"
        );
        fs::remove_dir_all(root).unwrap();
    }
}
