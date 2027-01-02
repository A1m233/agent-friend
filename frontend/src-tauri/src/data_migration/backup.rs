use super::{
    archive::{self, ArchivePayload, ArchiveSource},
    crypto, dpapi, inventory,
    model::AssetGroup,
};
use crate::{paths, settings::Settings, ui_state::ChatUiPersistence};
use serde::{Deserialize, Serialize};
use std::{collections::BTreeMap, fs, path::Path};

const PACKAGE_NAME: &str = "backup.afrollback";
const KEY_NAME: &str = "key.dpapi";
const META_NAME: &str = "meta.json";

#[derive(Clone, Debug, Deserialize, Serialize)]
#[serde(rename_all = "camelCase")]
pub struct BackupMetadata {
    pub created_at: String,
    pub source: String,
    pub size: u64,
}

pub fn create_latest(
    root: &Path,
    settings: &Settings,
    ui_continuity: &ChatUiPersistence,
    runtime_secrets: &BTreeMap<String, String>,
    im_credentials: &serde_json::Value,
    source: &str,
) -> Result<BackupMetadata, String> {
    fs::create_dir_all(root).map_err(|error| format!("backup_root_create_failed: {error}"))?;
    let nonce = format!("{:016x}", rand::random::<u64>());
    let pending = root.join(format!(".pending-{nonce}"));
    let previous = root.join(format!(".previous-{nonce}"));
    let latest = root.join("latest");
    fs::create_dir(&pending).map_err(|error| format!("backup_pending_create_failed: {error}"))?;

    let result = (|| {
        let code = crypto::generate_transfer_code()?;
        let mut sources = inventory::collect_backup_assets()?;
        sources.push(json_source(
            "state/settings.json",
            AssetGroup::Settings,
            settings,
        )?);
        sources.push(json_source(
            "state/ui-continuity.json",
            AssetGroup::UiContinuity,
            ui_continuity,
        )?);
        sources.push(json_source(
            "secrets/runtime.json",
            AssetGroup::RuntimeCredentials,
            runtime_secrets,
        )?);
        sources.push(json_source(
            "secrets/im.json",
            AssetGroup::ImCredentials,
            im_credentials,
        )?);
        let package = pending.join(PACKAGE_NAME);
        crypto::encrypt_with(&package, &code, |writer| {
            archive::create_archive(writer, &sources)?;
            Ok(())
        })?;
        let protected = dpapi::protect_current_user(code.as_bytes())?;
        fs::write(pending.join(KEY_NAME), protected)
            .map_err(|error| format!("backup_key_write_failed: {error}"))?;
        verify_directory(&pending)?;
        let metadata = BackupMetadata {
            created_at: chrono::Utc::now().to_rfc3339(),
            source: source.to_string(),
            size: package
                .metadata()
                .map_err(|error| format!("backup_metadata_failed: {error}"))?
                .len(),
        };
        fs::write(
            pending.join(META_NAME),
            serde_json::to_vec_pretty(&metadata)
                .map_err(|error| format!("backup_metadata_serialize_failed: {error}"))?,
        )
        .map_err(|error| format!("backup_metadata_write_failed: {error}"))?;

        if latest
            .try_exists()
            .map_err(|e| format!("backup_read_failed: {e}"))?
        {
            fs::rename(&latest, &previous)
                .map_err(|error| format!("backup_rotation_prepare_failed: {error}"))?;
        }
        if let Err(error) = fs::rename(&pending, &latest) {
            if previous.exists() && !latest.exists() {
                let _ = fs::rename(&previous, &latest);
            }
            return Err(format!("backup_rotation_commit_failed: {error}"));
        }
        let _ = fs::remove_dir_all(&previous);
        Ok(metadata)
    })();
    if result.is_err() {
        let _ = fs::remove_dir_all(&pending);
    }
    result
}

pub fn latest_metadata() -> Result<Option<BackupMetadata>, String> {
    let path = paths::migration_backups_dir()
        .join("latest")
        .join(META_NAME);
    if !path
        .try_exists()
        .map_err(|e| format!("backup_metadata_read_failed: {e}"))?
    {
        return Ok(None);
    }
    let bytes = fs::read(path).map_err(|error| format!("backup_metadata_read_failed: {error}"))?;
    serde_json::from_slice(&bytes)
        .map(Some)
        .map_err(|error| format!("backup_metadata_invalid: {error}"))
}

pub fn extract_latest(destination: &std::path::Path) -> Result<archive::ExtractedArchive, String> {
    let latest = paths::migration_backups_dir().join("latest");
    let protected = fs::read(latest.join(KEY_NAME))
        .map_err(|error| format!("backup_key_read_failed: {error}"))?;
    let code = String::from_utf8(dpapi::unprotect_current_user(&protected)?)
        .map_err(|_| "backup_key_invalid".to_string())?;
    let mut manifest = None;
    crypto::decrypt_with(&latest.join(PACKAGE_NAME), &code, |reader| {
        manifest = Some(archive::extract_migration_archive(reader, destination)?);
        Ok(())
    })?;
    manifest.ok_or_else(|| "backup_manifest_missing".to_string())
}

/// Bind the exact verified ciphertext, DPAPI key and metadata. A newer
/// "latest" must not become the source for an unrelated interrupted commit.
pub(super) fn identity(root: &Path) -> Result<String, String> {
    let latest = root.join("latest");
    let id = super::asset_swap::digest(&latest)?.ok_or("migration_backup_mismatch")?;
    verify_directory(&latest).map_err(|_| "migration_backup_mismatch".to_string())?;
    Ok(id)
}

pub(super) fn check(root: &Path, expected: &str) -> Result<(), String> {
    if identity(root).as_deref() != Ok(expected) {
        return Err("migration_backup_mismatch".into());
    }
    Ok(())
}

pub fn delete_latest() -> Result<(), String> {
    let latest = paths::migration_backups_dir().join("latest");
    if latest
        .try_exists()
        .map_err(|e| format!("backup_read_failed: {e}"))?
    {
        fs::remove_dir_all(latest).map_err(|error| format!("backup_delete_failed: {error}"))?;
    }
    Ok(())
}

fn verify_directory(directory: &std::path::Path) -> Result<(), String> {
    let protected = fs::read(directory.join(KEY_NAME))
        .map_err(|error| format!("backup_key_verify_failed: {error}"))?;
    let code = String::from_utf8(dpapi::unprotect_current_user(&protected)?)
        .map_err(|_| "backup_key_invalid".to_string())?;
    crypto::decrypt_with(&directory.join(PACKAGE_NAME), &code, |reader| {
        archive::verify_archive(reader)?;
        Ok(())
    })
}

fn json_source(
    archive_path: &str,
    group: AssetGroup,
    value: &impl Serialize,
) -> Result<ArchiveSource, String> {
    Ok(ArchiveSource {
        source: ArchivePayload::Bytes(
            serde_json::to_vec(value)
                .map_err(|error| format!("backup_payload_serialize_failed: {error}"))?,
        ),
        archive_path: archive_path.to_string(),
        group,
    })
}

#[cfg(all(windows, test))]
mod tests {
    use super::*;

    fn write_valid_backup(root: &Path, label: &str) {
        let latest = root.join("latest");
        fs::create_dir_all(&latest).unwrap();
        let code = crypto::generate_transfer_code().unwrap();
        let payload = json_source("state/settings.json", AssetGroup::Settings, &label).unwrap();
        crypto::encrypt_with(&latest.join(PACKAGE_NAME), &code, |writer| {
            archive::create_archive(writer, &[payload])?;
            Ok(())
        })
        .unwrap();
        fs::write(
            latest.join(KEY_NAME),
            dpapi::protect_current_user(code.as_bytes()).unwrap(),
        )
        .unwrap();
        fs::write(latest.join(META_NAME), label).unwrap();
    }

    #[test]
    fn another_verified_backup_does_not_match_the_interrupted_transaction() {
        let root = std::env::temp_dir().join(format!("af-backup-{:016x}", rand::random::<u64>()));
        write_valid_backup(&root, "first");
        let original = identity(&root).unwrap();
        fs::rename(root.join("latest"), root.join("saved")).unwrap();
        write_valid_backup(&root, "second");
        assert!(identity(&root).is_ok());
        assert_eq!(
            check(&root, &original).unwrap_err(),
            "migration_backup_mismatch"
        );
        assert!(root.join("saved").join(PACKAGE_NAME).is_file());
        fs::remove_dir_all(root).unwrap();
    }
}
