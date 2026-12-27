//! Installation facts, independent of public release metadata and identity hashes.

use super::{ActiveInstallReceipt, BuildIdentity, ACTIVE_INSTALL_FILE};
use serde_json::{json, Value};
use std::{fs, io::Read, path::Path};

pub const ENV_NAME: &str = "AGENT_FRIEND_VERSION_HISTORY_JSON";

fn read_json(path: &Path) -> Option<Value> {
    let mut bytes = Vec::new();
    fs::File::open(path)
        .ok()?
        .take(1024 * 1024 + 1)
        .read_to_end(&mut bytes)
        .ok()?;
    if bytes.len() > 1024 * 1024 {
        return None;
    }
    serde_json::from_slice(&bytes).ok()
}

pub fn stable_version(value: &str) -> Option<(u64, u64, u64)> {
    let parts = value.split('.').collect::<Vec<_>>();
    if parts.len() != 3
        || parts.iter().any(|p| {
            p.is_empty()
                || (p.len() > 1 && p.starts_with('0'))
                || !p.bytes().all(|c| c.is_ascii_digit())
        })
    {
        return None;
    }
    Some((
        parts[0].parse().ok()?,
        parts[1].parse().ok()?,
        parts[2].parse().ok()?,
    ))
}

pub fn unknown(current: &BuildIdentity) -> Value {
    json!({"schemaVersion": 1, "buildId": current.build_id, "profileId": current.profile_id,
        "currentVersion": current.product_version, "status": "unknown", "previous": null})
}

pub fn validate(value: &Value, current: &BuildIdentity) -> bool {
    if value["schemaVersion"] != 1
        || value["buildId"] != current.build_id
        || value["profileId"] != current.profile_id
        || value["currentVersion"] != current.product_version
    {
        return false;
    }
    match value["status"].as_str() {
        Some("first_install" | "unknown" | "unsupported") => {
            value.get("previous") == Some(&Value::Null)
        }
        Some("known") => {
            let Ok(previous) = serde_json::from_value::<BuildIdentity>(value["previous"].clone())
            else {
                return false;
            };
            matches!((stable_version(&previous.product_version), stable_version(&current.product_version)), (Some(a), Some(b)) if a < b)
                && previous.profile_id == current.profile_id
                && previous.distribution == current.distribution
                && previous.schema_version == 1
                && !previous.build_id.is_empty()
        }
        _ => false,
    }
}

/// Read only this receipt's transaction, never search for a "recent" installation.
pub fn resolve(root: &Path, receipt: &ActiveInstallReceipt, current: &BuildIdentity) -> Value {
    if let Some(value) = receipt
        .version_history
        .as_ref()
        .filter(|v| validate(v, current))
    {
        return value.clone();
    }
    committed_transaction_history(root, receipt)
        .filter(|value| validate(value, current))
        .unwrap_or_else(|| unknown(current))
}

/// Preserve the distinction between a committed transaction and the synthesized
/// "unknown" fallback used by display-only callers.
pub(crate) fn committed_transaction_history(
    root: &Path,
    receipt: &ActiveInstallReceipt,
) -> Option<Value> {
    let token = &receipt.transaction_id;
    if !token.is_empty()
        && token.len() <= 128
        && token
            .bytes()
            .all(|c| c.is_ascii_alphanumeric() || matches!(c, b'-' | b'_' | b'.'))
        && token != "."
        && token != ".."
    {
        if let Some(state) = read_json(
            &root
                .join(".installer-transactions")
                .join(token)
                .join("state.json"),
        ) {
            if state["committed"] == true && state["transactionId"] == *token {
                return Some(state["versionHistory"].clone());
            }
        }
    }
    None
}

pub fn prepare(root: &Path, current: &BuildIdentity, prior_install_exists: bool) -> Value {
    let mut result = unknown(current);
    let old = (|| {
        let receipt: ActiveInstallReceipt =
            serde_json::from_value(read_json(&root.join(ACTIVE_INSTALL_FILE))?).ok()?;
        if receipt.schema_version != 1 || receipt.profile_id != current.profile_id {
            return None;
        }
        let payload = super::verify_candidate_payload(
            root,
            &receipt.payload_relative_path,
            &receipt.profile_id,
            &receipt.build_id,
        )
        .ok()?;
        if payload.identity_sha256 != receipt.build_identity_sha256
            || payload.manifest_sha256 != receipt.payload_manifest_sha256
        {
            return None;
        }
        Some((receipt, payload.identity))
    })();
    let Some((receipt, previous)) = old else {
        if !prior_install_exists {
            result["status"] = json!("first_install");
        }
        return result;
    };
    if current.distribution != previous.distribution {
        result["status"] = json!("unsupported");
        return result;
    }
    match (
        stable_version(&previous.product_version),
        stable_version(&current.product_version),
    ) {
        (Some(a), Some(b)) if a < b => {
            result["status"] = json!("known");
            result["previous"] = serde_json::to_value(previous).expect("identity is serializable");
        }
        (Some(a), Some(b)) if a == b => {
            result = resolve(root, &receipt, &previous);
            result["buildId"] = json!(current.build_id);
        }
        _ => result["status"] = json!("unsupported"),
    }
    result
}

#[cfg(test)]
mod tests {
    use super::*;
    fn identity(version: &str, build: &str) -> BuildIdentity {
        BuildIdentity {
            schema_version: 1,
            product_version: version.into(),
            build_id: build.into(),
            source_commit: "a".repeat(40),
            source_tree_sha256: "b".repeat(64),
            dirty: false,
            build_mode: "formal".into(),
            distribution: "ordinary".into(),
            profile_id: "production".into(),
        }
    }
    #[test]
    fn history_requires_matching_current_identity_and_strictly_older_version() {
        let current = identity("0.4.2", "new");
        let mut value = unknown(&current);
        value["status"] = json!("known");
        value["previous"] = serde_json::to_value(identity("0.4.1", "old")).unwrap();
        assert!(validate(&value, &current));
        assert!(!validate(&value, &identity("0.4.2", "other")));
        value["previous"]["productVersion"] = json!("0.4.2");
        assert!(!validate(&value, &current));
        assert_eq!(stable_version("0.4.2-beta.1"), None);
        assert_eq!(stable_version("0.04.2"), None);
    }
    #[test]
    fn absent_history_is_not_first_install_without_evidence() {
        let root =
            std::env::temp_dir().join(format!("af-version-history-{}", rand::random::<u64>()));
        let current = identity("0.4.2", "new");
        assert_eq!(prepare(&root, &current, true)["status"], "unknown");
        assert_eq!(prepare(&root, &current, false)["status"], "first_install");
    }

    fn fixture(
        root: &Path,
        identity: &BuildIdentity,
        history: Option<Value>,
    ) -> ActiveInstallReceipt {
        let relative = format!("packages/{}", identity.build_id);
        let payload = root.join(&relative);
        fs::create_dir_all(payload.join("runtime/python")).unwrap();
        fs::create_dir_all(payload.join("runtime/models/test")).unwrap();
        let identity_bytes = serde_json::to_vec(identity).unwrap();
        fs::write(payload.join("build-identity.json"), &identity_bytes).unwrap();
        let mut files = Vec::new();
        for (name, capability) in [
            ("runtime/python/agent-friend-runtime.exe", "runtime-python"),
            ("runtime/models/test/data", "runtime-models"),
        ] {
            fs::write(payload.join(name), b"fixture").unwrap();
            files.push(json!({"path": name, "capability": capability, "size": 7, "sha256": super::super::sha256_bytes(b"fixture")}));
        }
        let identity_hash = super::super::sha256_bytes(&identity_bytes);
        let manifest = serde_json::to_vec(&json!({"schemaVersion": 1, "profileId": identity.profile_id, "buildIdentitySha256": identity_hash, "files": files})).unwrap();
        fs::write(payload.join("payload-manifest.json"), &manifest).unwrap();
        let receipt = ActiveInstallReceipt {
            schema_version: 1,
            profile_id: identity.profile_id.clone(),
            build_identity_sha256: identity_hash,
            build_id: identity.build_id.clone(),
            payload_relative_path: relative,
            payload_manifest_sha256: super::super::sha256_bytes(&manifest),
            activated_at: "2026-11-29T00:00:00Z".into(),
            transaction_id: identity.build_id.clone(),
            version_history: history,
        };
        fs::write(
            root.join(ACTIVE_INSTALL_FILE),
            serde_json::to_vec(&receipt).unwrap(),
        )
        .unwrap();
        receipt
    }

    #[test]
    fn upgrade_from_old_receipt_and_same_version_repair_preserve_real_predecessor() {
        let root =
            std::env::temp_dir().join(format!("af-version-history-{}", rand::random::<u64>()));
        fixture(&root, &identity("0.4.0", "old"), None);
        let current = identity("0.4.2", "new");
        let history = prepare(&root, &current, true);
        assert_eq!(history["status"], "known");
        assert_eq!(history["previous"]["productVersion"], "0.4.0");
        fixture(&root, &current, Some(history));
        let repaired = prepare(&root, &identity("0.4.2", "repair"), true);
        assert_eq!(repaired["buildId"], "repair");
        assert_eq!(repaired["previous"]["productVersion"], "0.4.0");
        let upgraded = prepare(&root, &identity("0.5.0", "next"), true);
        assert_eq!(upgraded["previous"]["productVersion"], "0.4.2");
        fs::remove_dir_all(root).unwrap();
    }

    #[test]
    fn only_matching_committed_transaction_can_recover_unpublished_history() {
        let root =
            std::env::temp_dir().join(format!("af-version-history-{}", rand::random::<u64>()));
        let current = identity("0.4.2", "new");
        let receipt = fixture(&root, &current, None);
        let mut history = unknown(&current);
        history["status"] = json!("known");
        history["previous"] = serde_json::to_value(identity("0.4.1", "old")).unwrap();
        let journal = root.join(".installer-transactions/new");
        fs::create_dir_all(&journal).unwrap();
        for committed in [false, true] {
            fs::write(journal.join("state.json"), serde_json::to_vec(&json!({"transactionId":"new", "committed":committed, "versionHistory":history})).unwrap()).unwrap();
            assert_eq!(
                resolve(&root, &receipt, &current)["status"],
                if committed { "known" } else { "unknown" }
            );
        }
        assert_eq!(
            resolve(&root, &receipt, &identity("0.4.2", "other"))["status"],
            "unknown"
        );
        fs::write(journal.join("state.json"), b"broken").unwrap();
        assert_eq!(resolve(&root, &receipt, &current)["status"], "unknown");
        fs::remove_dir_all(root).unwrap();
    }
}
