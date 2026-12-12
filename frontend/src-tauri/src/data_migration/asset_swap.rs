use super::journal;
use crate::paths;
use std::{
    fs, io,
    path::{Path, PathBuf},
};

/// Every successful rename is reversible, including the gap between exporting
/// the original and installing the incoming directory. All moves are local.
#[derive(Default, Debug)]
pub(super) struct SwappedAssets {
    moves: Vec<(PathBuf, PathBuf)>,
    created_models_dir: Option<PathBuf>,
}

#[derive(Debug)]
pub(super) struct SwapFailure {
    pub reason: String,
    pub restored: bool,
}

/// A clean rollback is safe to reopen only after the next launch can see it.
pub(super) fn swap_import_assets(
    root: &Path,
    staging: &Path,
    old: &Path,
    journal: &Path,
) -> Result<SwappedAssets, SwapFailure> {
    swap_managed_assets_from(root, staging, old).map_err(|failure| {
        if failure.restored {
            if let Err(error) = journal::write(journal, "rolledBack") {
                return SwapFailure {
                    reason: format!("{}; {error}", failure.reason),
                    restored: false,
                };
            }
        }
        failure
    })
}

pub(super) fn swap_managed_assets_from(
    root: &Path,
    staging: &Path,
    old: &Path,
) -> Result<SwappedAssets, SwapFailure> {
    let mut moves = SwappedAssets::default();
    if let Err(reason) = moves.apply(root, staging, old) {
        return Err(match moves.restore() {
            Ok(()) => SwapFailure {
                reason,
                restored: true,
            },
            Err(error) => SwapFailure {
                reason: format!("{reason}; {error}"),
                restored: false,
            },
        });
    }
    Ok(moves)
}

impl SwappedAssets {
    pub(super) fn restore(self) -> Result<(), String> {
        for (original, moved) in self.moves.into_iter().rev() {
            rename_to_vacant(&moved, &original)
                .map_err(|error| format!("migration_file_rollback_failed: {error}"))?;
        }
        if let Some(created) = self.created_models_dir {
            fs::remove_dir(created)
                .map_err(|error| format!("migration_avatar_rollback_failed: {error}"))?;
        }
        Ok(())
    }

    fn move_path(&mut self, from: &Path, to: &Path) -> io::Result<()> {
        rename_to_vacant(from, to)?;
        self.moves.push((from.to_owned(), to.to_owned()));
        Ok(())
    }
    fn apply(&mut self, root: &Path, staging: &Path, old: &Path) -> Result<(), String> {
        for name in [
            "sessions",
            "attachments",
            "memory",
            "personas",
            paths::NOTIFICATION_SOUNDS_DIR,
        ] {
            self.rotate_path(&root.join(name), &staging.join(name), &old.join(name))?;
        }
        self.rotate_path(
            &root.join(".cli_history"),
            &staging.join(".cli_history"),
            &old.join(".cli_history"),
        )?;

        let active_models = root.join("avatar-models");
        let staged_models = staging.join("avatar-models");
        let old_models = old.join("avatar-models");
        let staged_models_exist = staged_models
            .try_exists()
            .map_err(|error| format!("migration_avatar_staging_read_failed: {error}"))?;
        if !active_models
            .try_exists()
            .map_err(|error| format!("migration_avatar_read_failed: {error}"))?
        {
            if !staged_models_exist {
                return Ok(());
            }
            fs::create_dir(&active_models)
                .map_err(|error| format!("migration_avatar_prepare_failed: {error}"))?;
            self.created_models_dir = Some(active_models.clone());
        }
        fs::create_dir_all(&old_models)
            .map_err(|error| format!("migration_avatar_backup_failed: {error}"))?;
        for entry in fs::read_dir(&active_models)
            .map_err(|error| format!("migration_avatar_read_failed: {error}"))?
        {
            let entry = entry.map_err(|error| format!("migration_avatar_read_failed: {error}"))?;
            if entry.file_name() != "builtin" {
                self.move_path(&entry.path(), &old_models.join(entry.file_name()))
                    .map_err(|error| format!("migration_avatar_swap_failed: {error}"))?;
            }
        }
        if staged_models_exist {
            for entry in fs::read_dir(staged_models)
                .map_err(|error| format!("migration_avatar_staging_read_failed: {error}"))?
            {
                let entry = entry
                    .map_err(|error| format!("migration_avatar_staging_read_failed: {error}"))?;
                if entry.file_name() == "builtin" {
                    return Err("migration_builtin_avatar_rejected".to_string());
                }
                self.move_path(&entry.path(), &active_models.join(entry.file_name()))
                    .map_err(|error| format!("migration_avatar_commit_failed: {error}"))?;
            }
        }
        Ok(())
    }

    fn rotate_path(&mut self, active: &Path, staged: &Path, old: &Path) -> Result<(), String> {
        if active
            .try_exists()
            .map_err(|error| format!("migration_old_rotate_failed: {error}"))?
        {
            if let Some(parent) = old.parent() {
                fs::create_dir_all(parent)
                    .map_err(|error| format!("migration_old_prepare_failed: {error}"))?;
            }
            self.move_path(active, old)
                .map_err(|error| format!("migration_old_rotate_failed: {error}"))?;
        }
        if staged
            .try_exists()
            .map_err(|error| format!("migration_active_commit_failed: {error}"))?
        {
            if let Some(parent) = active.parent() {
                fs::create_dir_all(parent)
                    .map_err(|error| format!("migration_active_prepare_failed: {error}"))?;
            }
            self.move_path(staged, active)
                .map_err(|error| format!("migration_active_commit_failed: {error}"))?;
        }
        Ok(())
    }
}

fn rename_to_vacant(from: &Path, to: &Path) -> io::Result<()> {
    match fs::symlink_metadata(to) {
        Ok(_) => Err(io::Error::new(
            io::ErrorKind::AlreadyExists,
            format!("rename destination exists: {}", to.display()),
        )),
        Err(error) if error.kind() == io::ErrorKind::NotFound => fs::rename(from, to),
        Err(error) => Err(error),
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn a_later_rotation_failure_restores_the_first_directory() {
        let temp = std::env::temp_dir().join(format!("af-swap-{}", rand::random::<u64>()));
        let root = temp.join("active");
        let staging = temp.join("staging");
        let old = temp.join("old");
        for (dir, text) in [(&root, "original"), (&staging, "incoming")] {
            for asset in ["sessions", "attachments", "memory"] {
                fs::create_dir_all(dir.join(asset)).unwrap();
                fs::write(dir.join(asset).join("item"), text).unwrap();
            }
        }
        // A nonempty destination blocks the second directory rename on every platform.
        fs::create_dir_all(old.join("attachments")).unwrap();
        fs::write(old.join("attachments").join("block"), "keep").unwrap();
        let result = swap_managed_assets_from(&root, &staging, &old);
        let state = ["sessions", "attachments", "memory"]
            .map(|asset| fs::read_to_string(root.join(asset).join("item")).unwrap());
        fs::remove_dir_all(temp).unwrap();
        assert!(result.unwrap_err().restored);
        assert_eq!(state, ["original", "original", "original"]);
    }

    #[cfg(windows)]
    #[test]
    fn locked_incoming_file_rolls_back_files_and_is_settled_at_next_start() {
        use std::os::windows::fs::OpenOptionsExt;

        let temp = std::env::temp_dir().join(format!("af-swap-lock-{}", rand::random::<u64>()));
        let root = temp.join("active");
        let operation = temp.join("work").join("op");
        let staging = operation.join("staging");
        let old = operation.join("old");
        for (dir, content) in [(&root, "original"), (&staging, "incoming")] {
            fs::create_dir_all(dir.join("sessions")).unwrap();
            fs::write(dir.join("sessions/item"), content).unwrap();
            fs::write(dir.join(".cli_history"), content).unwrap();
        }
        fs::create_dir_all(root.join("personas")).unwrap();
        fs::write(root.join("personas/local"), "keep").unwrap();
        fs::create_dir_all(staging.join("memory")).unwrap();
        fs::write(staging.join("memory/incoming"), "incoming").unwrap();
        let path = operation.join("journal.json");
        journal::write(&path, "filesSwapping").unwrap();
        let locked = fs::OpenOptions::new()
            .read(true)
            .share_mode(0)
            .open(staging.join(".cli_history"))
            .unwrap();
        let failure = swap_import_assets(&root, &staging, &old, &path).unwrap_err();
        drop(locked);
        assert!(failure.restored);
        assert!(failure.reason.contains("migration_active_commit_failed"));
        assert_eq!(
            fs::read_to_string(root.join("sessions/item")).unwrap(),
            "original"
        );
        assert_eq!(
            fs::read_to_string(root.join(".cli_history")).unwrap(),
            "original"
        );
        assert_eq!(
            fs::read_to_string(root.join("personas/local")).unwrap(),
            "keep"
        );
        assert!(!root.join("memory").exists());
        assert_eq!(
            fs::read_to_string(staging.join("memory/incoming")).unwrap(),
            "incoming"
        );
        assert_eq!(
            fs::read_to_string(staging.join(".cli_history")).unwrap(),
            "incoming"
        );

        // Leave the operation directory in place as if its cleanup failed.
        fs::write(root.join("sessions/new-turn"), "after rollback").unwrap();
        let next_start = journal::scan(&temp.join("work")).unwrap();
        assert!(next_start.pending.is_none());
        assert_eq!(next_start.settled, [operation]);
        assert_eq!(
            fs::read_to_string(root.join("sessions/new-turn")).unwrap(),
            "after rollback"
        );
        fs::remove_dir_all(temp).unwrap();
    }

    #[test]
    fn failed_undo_preserves_originals_and_allows_recovery_from_verified_staging() {
        let temp = std::env::temp_dir().join(format!("af-swap-recovery-{}", rand::random::<u64>()));
        let root = temp.join("active");
        let work = temp.join("work");
        let operation = work.join("op");
        let staging = operation.join("staging");
        let old = operation.join("old");
        let recovery = operation.join("recovery-staging");
        for (dir, content) in [
            (&root, "original"),
            (&staging, "incoming"),
            (&recovery, "original"),
        ] {
            fs::create_dir_all(dir.join("avatar-models/user")).unwrap();
            fs::write(dir.join("avatar-models/user/item"), content).unwrap();
        }
        fs::create_dir_all(root.join("avatar-models/builtin")).unwrap();
        fs::write(root.join("avatar-models/builtin/item"), "builtin").unwrap();
        let path = operation.join("journal.json");
        journal::write(&path, "filesSwapping").unwrap();
        let swapped = swap_import_assets(&root, &staging, &old, &path).unwrap();
        fs::create_dir(staging.join("avatar-models/user")).unwrap();
        assert!(swapped.restore().is_err());
        assert_eq!(
            fs::read_to_string(old.join("avatar-models/user/item")).unwrap(),
            "original"
        );
        assert!(journal::require_settled(&work).is_err());
        let pending = journal::scan(&work).unwrap().pending.unwrap();
        swap_managed_assets_from(&root, &recovery, &pending.join("recovery-discarded")).unwrap();
        journal::write(&path, "rolledBack").unwrap();
        assert!(journal::require_settled(&work).is_ok());
        assert_eq!(
            fs::read_to_string(root.join("avatar-models/user/item")).unwrap(),
            "original"
        );
        assert_eq!(
            fs::read_to_string(root.join("avatar-models/builtin/item")).unwrap(),
            "builtin"
        );
        fs::remove_dir_all(temp).unwrap();
    }
}
