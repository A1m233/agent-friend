//! Only the authoritative management files travel with session journals.
//! Python owns database validation. Here we check the transfer set while the
//! manager is stopped, without opening SQLite or loading historical JSON.
use std::{fs, io::Read, path::Path};

const OWNERS: [&str; 2] = ["metadata.json", "session-revisions.json"];
const JOURNALS: [&str; 3] = ["-journal", "-wal", "-shm"];
const INCOMPLETE: &str = "migration_session_management_incomplete";

pub(super) fn transferable(relative: &Path) -> bool {
    let Some(name) = relative.iter().next().and_then(|part| part.to_str()) else {
        return false;
    };
    // Windows aliases must not bypass the policy on imported archives.
    if relative.has_root() || name.ends_with([' ', '.']) {
        return false;
    }
    let name = name.to_ascii_lowercase();
    if name == ".navigation"
        || name.ends_with(".tmp-journal")
        || name.ends_with(".tmp")
        || name.ends_with(".part")
        || name.ends_with(".lock")
    {
        return false;
    }
    !OWNERS.iter().any(|&owner| {
        name.strip_prefix(owner).is_some_and(|suffix| {
            suffix == ".v1.bak"
                || suffix
                    .strip_prefix(".sqlite3")
                    .is_some_and(|tail| JOURNALS.contains(&tail))
        })
    })
}

pub(super) fn check_pairs(sessions: &Path) -> Result<(), String> {
    for owner in OWNERS {
        let exists = |suffix: &str| {
            sessions
                .join(format!("{owner}{suffix}"))
                .try_exists()
                .map_err(|_| INCOMPLETE)
        };
        for journal in JOURNALS {
            // Dropping a hot rollback journal could publish uncommitted data.
            if exists(&format!(".sqlite3{journal}"))? {
                return Err(INCOMPLETE.into());
            }
        }
        let database = exists(".sqlite3")?;
        if !database && exists(".v1.bak")? {
            return Err(INCOMPLETE.into());
        }
        if !exists("")? {
            if database {
                return Err(INCOMPLETE.into());
            }
            continue;
        }
        // V2 markers contain two fixed-size identities. A large legacy file
        // is validated by its original reader on import, never parsed here.
        const MARKER_LIMIT: usize = 1024;
        let mut bytes = Vec::new();
        fs::File::open(sessions.join(owner))
            .and_then(|file| file.take(MARKER_LIMIT as u64 + 1).read_to_end(&mut bytes))
            .map_err(|_| INCOMPLETE)?;
        let marker = if bytes.len() > MARKER_LIMIT {
            false
        } else {
            let value: serde_json::Value =
                serde_json::from_slice(&bytes).map_err(|_| INCOMPLETE)?;
            value["version"] == 2
        };
        if marker != database || (database && !sessions.join(format!("{owner}.sqlite3")).is_file())
        {
            return Err(INCOMPLETE.into());
        }
    }
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn legacy_and_published_owners_are_distinct_from_partial_migrations() {
        let root = std::env::temp_dir().join(format!("af-owner-{}", rand::random::<u64>()));
        fs::create_dir_all(&root).unwrap();
        check_pairs(&root).unwrap();
        for name in OWNERS {
            let owner = root.join(name);
            let db = root.join(format!("{name}.sqlite3"));
            let backup = root.join(format!("{name}.v1.bak"));
            fs::write(&owner, br#"{"version":1,"sessions":{}}"#).unwrap();
            check_pairs(&root).unwrap();
            fs::write(&db, b"pending").unwrap();
            assert!(check_pairs(&root).is_err());
            fs::remove_file(&owner).unwrap();
            assert!(check_pairs(&root).is_err());
            fs::write(&owner, br#"{"version":2,"sessions":null}"#).unwrap();
            fs::write(&backup, b"old settings").unwrap();
            check_pairs(&root).unwrap();
            for suffix in JOURNALS {
                let path = root.join(format!("{name}.sqlite3{suffix}"));
                fs::write(&path, b"possible uncommitted changes").unwrap();
                assert!(check_pairs(&root).is_err());
                fs::remove_file(path).unwrap();
            }
            fs::remove_file(&db).unwrap();
            assert!(check_pairs(&root).is_err());
            fs::remove_file(&owner).unwrap();
            assert!(check_pairs(&root).is_err());
            fs::remove_file(&backup).unwrap();
        }
        fs::remove_dir_all(root).unwrap();
    }

    #[test]
    fn transferred_session_paths_cannot_restore_stale_authority_or_a_derived_directory() {
        for rejected in [
            ".navigation/index.sqlite3",
            ".NAVIGATION/index.sqlite3-wal",
            ".navigation./index.sqlite3",
            "METADATA.json.v1.bak",
            "session-revisions.json.v1.bak",
            "metadata.json.sqlite3-journal",
            "session-revisions.json.sqlite3-wal",
            "migration.tmp-journal",
        ] {
            assert!(!transferable(Path::new(rejected)), "{rejected}");
        }
        for allowed in [
            "sample.jsonl",
            ".business/index.sqlite3",
            "metadata.json.sqlite3",
            "session-revisions.json",
            "other.v1.bak",
        ] {
            assert!(transferable(Path::new(allowed)), "{allowed}");
        }
    }
}
