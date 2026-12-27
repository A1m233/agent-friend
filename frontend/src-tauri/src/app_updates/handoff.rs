//! A worker can run a single, already verified installer only on a live host's
//! commit. A restart record carries evidence and UI state, never authorization.
#[cfg(windows)]
mod identity;
#[cfg(windows)]
mod worker;

#[cfg(windows)]
pub use worker::run_internal;
#[cfg(windows)]
pub(crate) use worker::{
    acknowledge_result, is_relaunch, prepare, prepare_startup, restore_windows, take_result,
};

pub(crate) struct Outcome {
    pub version: String,
    pub build_id: String,
    pub installed: bool,
}

#[cfg(not(windows))]
pub use unsupported::run_internal;
#[cfg(not(windows))]
pub(crate) use unsupported::{is_relaunch, prepare, prepare_startup, restore_windows, take_result};

#[cfg(not(windows))]
pub(crate) fn acknowledge_result() {}

#[cfg(not(windows))]
mod unsupported {
    pub fn run_internal() -> Option<i32> {
        None
    }

    pub(crate) fn is_relaunch() -> bool {
        false
    }

    pub(crate) fn take_result() -> Option<super::Outcome> {
        None
    }

    pub(crate) fn restore_windows(_: &tauri::AppHandle) -> bool {
        false
    }

    pub(crate) struct Prepared;

    impl Prepared {
        pub(crate) fn stage(&mut self) -> Result<(), String> {
            Err("not_supported".into())
        }

        pub(crate) fn commit(self) -> Result<(), String> {
            Err("not_supported".into())
        }
    }

    pub(crate) use prepare as prepare_startup;

    pub(crate) fn prepare(
        _: &tauri::AppHandle,
        _: &str,
        _: &str,
        _: &str,
    ) -> Result<Prepared, String> {
        Err("not_supported".into())
    }
}

#[cfg(any(windows, test))]
mod protocol {
    use crate::install_contract::{
        version_history::stable_version, ActiveInstallReceipt, BuildIdentity,
    };
    use serde::{Deserialize, Serialize};

    #[derive(Clone, Debug, Deserialize, Eq, PartialEq, Serialize)]
    #[serde(deny_unknown_fields)]
    pub(super) struct Attempt {
        pub nonce: String,
        pub version: String,
        pub build_id: String,
        pub sha256: String,
    }

    #[derive(Clone, Copy, Debug, Deserialize, Eq, PartialEq, Serialize)]
    #[serde(deny_unknown_fields)]
    pub(super) struct WindowIntent {
        pub pet: bool,
        pub chat: bool,
        pub minimized: bool,
    }

    #[derive(Clone, Debug, Deserialize, Eq, PartialEq, Serialize)]
    #[serde(deny_unknown_fields)]
    pub(super) struct Pending {
        pub attempt: Attempt,
        pub windows: Option<WindowIntent>,
    }

    impl Attempt {
        pub fn valid(&self) -> bool {
            self.nonce.len() == 32
                && self.nonce.bytes().all(|b| b.is_ascii_hexdigit())
                && self.sha256.len() == 64
                && self.sha256.bytes().all(|b| b.is_ascii_hexdigit())
                && self
                    .build_id
                    .as_bytes()
                    .first()
                    .is_some_and(u8::is_ascii_alphanumeric)
                && self.build_id.len() <= 128
                && self
                    .build_id
                    .bytes()
                    .all(|b| b.is_ascii_alphanumeric() || matches!(b, b'.' | b'-' | b'_'))
                && stable_version(&self.version).is_some()
        }

        pub fn upgrade_from(&self, current: &BuildIdentity) -> bool {
            self.valid()
                && self.build_id != current.build_id
                && matches!(
                    (stable_version(&self.version), stable_version(&current.product_version)),
                    (Some(new), Some(old)) if new > old
                )
        }

        // The installer publishes history only after committing. A receipt
        // written during staging, or a successful process exit, is insufficient.
        pub fn committed(
            &self,
            receipt: &ActiveInstallReceipt,
            history: &serde_json::Value,
        ) -> bool {
            receipt.schema_version == 1
                && receipt.profile_id == "production"
                && receipt.build_id == self.build_id
                && receipt.transaction_id == self.build_id
                && history["schemaVersion"] == 1
                && history["profileId"] == receipt.profile_id
                && history["buildId"] == self.build_id
                && history["currentVersion"] == self.version
        }
    }

    #[cfg(test)]
    mod tests {
        use super::*;
        use serde_json::json;

        fn attempt() -> Attempt {
            Attempt {
                nonce: "ab".repeat(16),
                version: "1.10.0".into(),
                build_id: "build-2".into(),
                sha256: "ef".repeat(32),
            }
        }

        #[test]
        fn requests_cannot_name_a_program_or_escape_the_worker_directory() {
            let mut request = attempt();
            assert!(request.valid());
            let mut value = serde_json::to_value(&request).unwrap();
            value["path"] = json!("other.exe");
            assert!(serde_json::from_value::<Attempt>(value).is_err());
            request.nonce.replace_range(0..3, "../");
            assert!(!request.valid());
            let record = Pending {
                attempt: attempt(),
                windows: Some(WindowIntent {
                    pet: false,
                    chat: true,
                    minimized: true,
                }),
            };
            assert_eq!(
                serde_json::from_slice::<Pending>(&serde_json::to_vec(&record).unwrap()).unwrap(),
                record
            );
        }

        #[test]
        fn only_strictly_newer_releases_can_be_committed() {
            let mut current = BuildIdentity {
                schema_version: 1,
                product_version: "1.9.0".into(),
                build_id: "build-1".into(),
                source_commit: String::new(),
                source_tree_sha256: String::new(),
                dirty: false,
                build_mode: "formal".into(),
                distribution: "ordinary".into(),
                profile_id: "production".into(),
            };
            assert!(attempt().upgrade_from(&current));
            for version in ["1.10.0", "1.10.1", "1.8.0-beta", ""] {
                current.product_version = version.into();
                assert!(!attempt().upgrade_from(&current));
            }
        }

        #[test]
        fn a_staged_or_different_transaction_never_reports_success() {
            let mut receipt: ActiveInstallReceipt = serde_json::from_value(json!({
                "schemaVersion":1,"profileId":"production","buildId":"build-2","transactionId":"build-2",
                "buildIdentitySha256":"hash","payloadRelativePath":"packages/build-2","payloadManifestSha256":"manifest",
                "activatedAt":"today"
            })).unwrap();
            let history = json!({"schemaVersion":1,"profileId":"production","currentVersion":"1.10.0","buildId":"build-2"});
            assert!(!attempt().committed(&receipt, &serde_json::Value::Null));
            assert!(attempt().committed(&receipt, &history));
            receipt.transaction_id = "build-1".into();
            assert!(!attempt().committed(&receipt, &history));
        }
    }
}
