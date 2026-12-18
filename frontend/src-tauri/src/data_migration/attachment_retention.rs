//! Preserve destination-only claims during an explicit data replacement.
//! The caller owns maintenance and has stopped the inventory service. Only the
//! isolated staging tree can be changed here, never the source or the package.

use super::archive::copy_with_hash;
use serde_json::Value;
use std::collections::BTreeSet;
use std::fs::{self, File, OpenOptions};
use std::io::{self, Write};
use std::path::Path;
use std::time::{SystemTime, UNIX_EPOCH};

const INVALID: &str = "migration_attachment_ownership_unconfirmed";

pub(super) fn preserve(root: &Path, staging: &Path, inventory: &Value) -> Result<(), String> {
    let local = root.join("attachments");
    let target = staging.join("attachments");
    let owners = inventory["localAttachmentIds"].as_array().ok_or(INVALID)?;
    let mut ids = BTreeSet::new();
    for owner in owners {
        ids.insert(asset_id(owner)?.to_owned());
    }
    // An imported archive cannot provide a destination draft or a lock record.
    present(&local, true)?;
    present(&target, true)?;
    for path in [target.join("drafts"), target.join(".publication")] {
        if present(&path, true)? {
            return Err(INVALID.into());
        }
    }
    let source_drafts = local.join("drafts");
    if present(&source_drafts, true)? {
        retain_drafts(&source_drafts, &target.join("drafts"), &mut ids)?;
    }
    for id in ids {
        retain_asset(&local, &target, &id)?;
    }
    Ok(())
}

fn asset_id(value: &Value) -> Result<&str, String> {
    value
        .as_str()
        .filter(|id| {
            id.len() == 64
                && id
                    .bytes()
                    .all(|b| b.is_ascii_digit() || (b'a'..=b'f').contains(&b))
        })
        .ok_or_else(|| INVALID.into())
}

fn io_error(error: io::Error) -> String {
    format!("migration_attachment_retention_failed: {error}")
}

// Reject links and junctions at each directory level before reading or creating
// children. Only a missing component is a valid empty inventory.
fn present(path: &Path, directory: bool) -> Result<bool, String> {
    let meta = match fs::symlink_metadata(path) {
        Ok(meta) => meta,
        Err(error) if error.kind() == io::ErrorKind::NotFound => return Ok(false),
        Err(error) => return Err(io_error(error)),
    };
    #[cfg(windows)]
    {
        use std::os::windows::fs::MetadataExt;
        if meta.file_attributes() & 0x400 != 0 {
            return Err(INVALID.into());
        }
    }
    if (directory && !meta.is_dir()) || (!directory && !meta.is_file()) {
        return Err(INVALID.into());
    }
    Ok(true)
}

fn json_record(path: &Path) -> Result<Value, String> {
    if !present(path, false)? || path.metadata().map_err(io_error)?.len() > 1024 * 1024 {
        return Err(INVALID.into());
    }
    serde_json::from_slice(&fs::read(path).map_err(io_error)?).map_err(|_| INVALID.into())
}

fn create(path: &Path) -> Result<File, String> {
    fs::create_dir_all(path.parent().ok_or(INVALID)?).map_err(io_error)?;
    OpenOptions::new()
        .write(true)
        .create_new(true)
        .open(path)
        .map_err(io_error)
}

fn write_record(path: &Path, record: &Value) -> Result<(), String> {
    let mut file = create(path)?;
    file.write_all(&serde_json::to_vec(record).map_err(|_| INVALID)?)
        .map_err(io_error)?;
    file.sync_all().map_err(io_error)
}

fn retain_drafts(source: &Path, target: &Path, ids: &mut BTreeSet<String>) -> Result<(), String> {
    let now = SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map_err(|_| INVALID)?
        .as_secs_f64();
    for entry in fs::read_dir(source).map_err(io_error)? {
        let entry = entry.map_err(io_error)?;
        let path = entry.path();
        if path.extension().and_then(|s| s.to_str()) != Some("json") {
            continue;
        }
        let record = json_record(&path)?;
        let key = record["draft_id"].as_str().ok_or(INVALID)?;
        if !(16..=80).contains(&key.len())
            || !key
                .bytes()
                .all(|b| b.is_ascii_alphanumeric() || b == b'-' || b == b'_')
            || path.file_stem().and_then(|s| s.to_str()) != Some(key)
        {
            return Err(INVALID.into());
        }
        if record["expires_at"].as_f64().ok_or(INVALID)? <= now {
            continue;
        }
        let id = asset_id(&record["attachment"]["asset_id"])?;
        if record["attachment"]["sha256"] != id {
            return Err(INVALID.into());
        }
        ids.insert(id.to_owned());
        write_record(&target.join(entry.file_name()), &record)?;
    }
    Ok(())
}

fn retain_asset(local: &Path, target: &Path, id: &str) -> Result<(), String> {
    for base in [local, target] {
        for dir in [
            base.join("metadata"),
            base.join("blobs"),
            base.join("blobs").join(&id[..2]),
        ] {
            present(&dir, true)?;
        }
    }
    let meta = Path::new("metadata").join(format!("{id}.json"));
    let blob = Path::new("blobs").join(&id[..2]).join(id);
    let exists = present(&target.join(&meta), false)?;
    if exists != present(&target.join(&blob), false)? {
        return Err(INVALID.into());
    }
    // Deduplicate only after verifying the bytes, including when an incoming
    // attachment has the same digest as one of the destination's references.
    let source = if exists { target } else { local };
    let record = json_record(&source.join(&meta))?;
    if record["asset_id"] != id
        || record["sha256"] != id
        || !matches!(record["kind"].as_str(), Some("document" | "image"))
        || !record["display_name"].is_string()
        || !record["media_type"].is_string()
        || !present(&source.join(&blob), false)?
    {
        return Err(INVALID.into());
    }
    let mut input = File::open(source.join(&blob)).map_err(io_error)?;
    let (size, digest) = if exists {
        copy_with_hash(&mut input, &mut io::sink())?
    } else {
        let mut output = create(&target.join(&blob))?;
        let verified = copy_with_hash(&mut input, &mut output)?;
        output.sync_all().map_err(io_error)?;
        verified
    };
    if digest != id || record["size_bytes"].as_u64() != Some(size) {
        return Err(INVALID.into());
    }
    if !exists {
        write_record(&target.join(meta), &record)?;
    }
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;
    use sha2::{Digest, Sha256};
    use std::path::PathBuf;

    struct Fixture(PathBuf);

    impl Fixture {
        fn new() -> Self {
            let dir = std::env::temp_dir()
                .join(format!("af-attachment-retention-{}", rand::random::<u64>()));
            fs::create_dir(&dir).unwrap();
            Self(dir)
        }
    }

    impl Drop for Fixture {
        fn drop(&mut self) {
            let _ = fs::remove_dir_all(&self.0);
        }
    }

    fn file(root: &Path, id: &str) -> PathBuf {
        root.join("attachments/blobs").join(&id[..2]).join(id)
    }

    fn asset(root: &Path, bytes: &[u8]) -> String {
        let id = format!("{:x}", Sha256::digest(bytes));
        let path = file(root, &id);
        create(&path).unwrap().write_all(bytes).unwrap();
        write_record(
            &root.join(format!("attachments/metadata/{id}.json")),
            &json!({"asset_id": id, "sha256": id, "size_bytes": bytes.len(),
                "display_name":"sample", "media_type":"text/plain", "kind":"document"}),
        )
        .unwrap();
        id
    }

    #[test]
    fn keeps_local_ledger_and_draft_assets_without_changing_the_source() {
        let Fixture(ref root) = Fixture::new();
        let staging = root.join("staging");
        let task = asset(root, b"local task");
        let draft = asset(root, b"private draft");
        let orphan = asset(root, b"obsolete");
        let existing = asset(&staging, b"shared");
        let drafts = "attachments/drafts";
        for (key, id, expires) in [
            ("draft_active_123456", &draft, 4_102_444_800_u64),
            ("draft_expired_12345", &orphan, 1),
        ] {
            write_record(
                &root.join(drafts).join(format!("{key}.json")),
                &json!({"draft_id":key, "expires_at":expires,
                    "attachment":{"asset_id":id, "sha256":id}}),
            )
            .unwrap();
        }
        preserve(
            root,
            &staging,
            &json!({"localAttachmentIds":[task, existing]}),
        )
        .unwrap();
        assert_eq!(fs::read(file(root, &task)).unwrap(), b"local task");
        assert_eq!(fs::read(file(&staging, &task)).unwrap(), b"local task");
        assert_eq!(fs::read(file(&staging, &draft)).unwrap(), b"private draft");
        assert_eq!(fs::read(file(&staging, &existing)).unwrap(), b"shared");
        assert!(!file(&staging, &orphan).exists());
        assert_eq!(fs::read_dir(staging.join(drafts)).unwrap().count(), 1);
        assert_eq!(fs::read_dir(root.join(drafts)).unwrap().count(), 2);
    }

    #[test]
    fn rejects_unconfirmed_inventory_and_incidental_staging_collisions() {
        let Fixture(ref root) = Fixture::new();
        let staging = root.join("staging");
        let id = asset(root, b"source");
        for inventory in [
            json!({}),
            json!({"localAttachmentIds":null}),
            json!({"localAttachmentIds":["../unsafe"]}),
            json!({"localAttachmentIds":["0".repeat(64)]}),
        ] {
            assert!(preserve(root, &staging, &inventory).is_err());
        }
        asset(&staging, b"source");
        fs::write(file(&staging, &id), b"forged").unwrap();
        assert!(preserve(root, &staging, &json!({"localAttachmentIds":[id]})).is_err());
        assert_eq!(fs::read(file(root, &id)).unwrap(), b"source");
    }
}
