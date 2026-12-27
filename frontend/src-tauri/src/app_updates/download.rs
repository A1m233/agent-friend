//! Only a signed, version-bound public release can supply an installer.
//! Preserve the original JSON bytes for offline verification after restart.
use crate::install_contract::version_history::stable_version;
use base64::{engine::general_purpose::STANDARD, Engine as _};
use minisign_verify::{PublicKey, Signature};
use serde::{Deserialize, Serialize};

mod cache;
mod partial;
mod transport;
pub use cache::{cached, forget_ready};
#[cfg(windows)]
pub use cache::{lock_installer, VerifiedInstaller};
pub use partial::{forget_partial, has_partial, partial_size};
pub use transport::prepare;

const RELEASES: &str = "https://github.com/A1m233/agent-friend/releases";
const MANIFEST_LIMIT: usize = 512 * 1024;
const SIGNATURE_LIMIT: usize = 8192;
const INSTALLER_LIMIT: u64 = 2 * 1024 * 1024 * 1024;
const INVALID: &str = "update_invalid_manifest";
const SIGNATURE: &str = "update_invalid_signature";
const PACKAGE: &str = "update_invalid_package";

#[derive(Clone, Debug, Eq, PartialEq)]
pub struct Candidate {
    pub version: String,
    pub build_id: String,
    pub sha256: String,
    pub size: u64,
    pub notes: String,
    pub url: String,
    signed: SignedManifest,
}

#[derive(Clone, Debug, Eq, PartialEq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
struct SignedManifest {
    body: String,
    signature: String,
}

#[derive(Deserialize)]
#[serde(rename_all = "camelCase", deny_unknown_fields)]
struct Manifest {
    schema_version: u32,
    product: String,
    channel: String,
    platform: String,
    version: String,
    build_id: String,
    notes: String,
    installer: Installer,
}

#[derive(Clone, Deserialize)]
#[serde(deny_unknown_fields)]
struct Installer {
    name: String,
    size: u64,
    sha256: String,
    url: String,
    signature: String,
}

fn decode_tauri(value: &str) -> Result<String, String> {
    if value.len() > SIGNATURE_LIMIT {
        return Err(SIGNATURE.into());
    }
    String::from_utf8(STANDARD.decode(value.trim()).map_err(|_| SIGNATURE)?)
        .map_err(|_| SIGNATURE.into())
}

fn parse_key(value: Option<&str>) -> Result<PublicKey, String> {
    value
        .and_then(|value| decode_tauri(value).ok())
        .and_then(|text| PublicKey::decode(&text).ok())
        .ok_or_else(|| "update_not_configured".into())
}

fn key() -> Result<PublicKey, String> {
    parse_key(option_env!("AGENT_FRIEND_UPDATE_PUBLIC_KEY"))
}

pub fn configured() -> bool {
    key().is_ok()
}

fn signature(encoded: &str) -> Result<Signature, String> {
    Signature::decode(&decode_tauri(encoded)?).map_err(|_| SIGNATURE.into())
}

impl SignedManifest {
    fn authenticate(&self, key: &PublicKey) -> Result<Manifest, String> {
        if self.body.len() > MANIFEST_LIMIT {
            return Err(INVALID.into());
        }
        key.verify(self.body.as_bytes(), &signature(&self.signature)?, false)
            .map_err(|_| SIGNATURE)?;
        let manifest: Manifest = serde_json::from_str(&self.body).map_err(|_| INVALID)?;
        manifest.validate()?;
        // Reject incompatible legacy signatures before downloading hundreds of MB.
        key.verify_stream(&signature(&manifest.installer.signature)?)
            .map_err(|_| SIGNATURE)?;
        Ok(manifest)
    }

    fn candidate(self, key: &PublicKey, current: &str) -> Result<Option<Candidate>, String> {
        let manifest = self.authenticate(key)?;
        let current = stable_version(current).ok_or(INVALID)?;
        if stable_version(&manifest.version).ok_or(INVALID)? <= current {
            return Ok(None);
        }
        Ok(Some(Candidate {
            url: format!("{RELEASES}/tag/v{}", manifest.version),
            version: manifest.version,
            build_id: manifest.build_id,
            sha256: manifest.installer.sha256,
            size: manifest.installer.size,
            notes: manifest.notes,
            signed: self,
        }))
    }
}

impl Manifest {
    fn validate(&self) -> Result<(), String> {
        let version = &self.version;
        let installer = &self.installer;
        let name = format!("agent-friend_{version}_windows_x64-setup.exe");
        if self.schema_version != 1
            || self.product != "agent-friend"
            || self.channel != "stable"
            || self.platform != "windows-x86_64"
            || stable_version(version).is_none()
            || self.build_id.is_empty()
            || self.build_id.len() > 160
            || !self
                .build_id
                .bytes()
                .all(|c| c.is_ascii_alphanumeric() || b"-_.".contains(&c))
            || self.notes.trim().is_empty()
            || self.notes.contains(['\0', '\r', '\n'])
            || self.notes.chars().count() > 500
            || installer.name != name
            || installer.url != format!("{RELEASES}/download/v{version}/{name}")
            || !(1..=INSTALLER_LIMIT).contains(&installer.size)
            || installer.sha256.len() != 64
            || !installer
                .sha256
                .bytes()
                .all(|c| c.is_ascii_digit() || (b'a'..=b'f').contains(&c))
        {
            return Err(INVALID.into());
        }
        Ok(())
    }

    fn matches(&self, version: &str, build_id: &str, sha256: &str) -> bool {
        self.version == version && self.build_id == build_id && self.installer.sha256 == sha256
    }
}

pub async fn check(current_version: &str) -> Result<Option<Candidate>, String> {
    let key = key()?;
    transport::latest().await?.candidate(&key, current_version)
}

#[cfg(test)]
mod tests;

#[cfg(test)]
pub fn fixture() -> Candidate {
    tests::candidate()
}
