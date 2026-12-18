//! Admission for user data writes. The short mutex is never held across an await.
//! Take admission before any credential, settings or service-operation lock.
use crate::{data_migration::journal, paths};
use fs4::fs_std::FileExt;
use sha2::{Digest, Sha256};
use std::fs::{self, File, OpenOptions};
use std::io::{ErrorKind, Write};
use std::path::{Path, PathBuf};
use std::sync::Mutex;

#[derive(Default)]
struct Gate {
    blocked: bool,
    maintaining: bool,
    writers: usize,
    owner: Option<String>,
}

impl Gate {
    const fn new() -> Self {
        Self {
            blocked: false,
            maintaining: false,
            writers: 0,
            owner: None,
        }
    }

    fn admit(&mut self) -> Result<(), String> {
        self.check_open()?;
        self.writers += 1;
        Ok(())
    }

    fn check_open(&self) -> Result<(), String> {
        if self.blocked || self.maintaining {
            return Err("data_maintenance_in_progress".into());
        }
        Ok(())
    }

    fn enter(&mut self, recovery: bool) -> Result<(), String> {
        if !recovery {
            self.check_open()?;
        }
        // Never wait for a caller that might itself be awaiting the supervisor.
        if self.maintaining || self.writers != 0 {
            return Err("data_maintenance_busy".into());
        }
        self.maintaining = true;
        Ok(())
    }
}

static GATE: Mutex<Gate> = Mutex::new(Gate::new());

fn gate() -> Result<std::sync::MutexGuard<'static, Gate>, String> {
    GATE.lock()
        .map_err(|_| "data_maintenance_unavailable".into())
}

pub fn block() {
    if let Ok(mut state) = gate() {
        state.blocked = true;
    }
}

pub fn open() -> Result<(), String> {
    let mut state = gate()?;
    if state.maintaining {
        return Err("data_maintenance_in_progress".into());
    }
    state.blocked = false;
    Ok(())
}

pub fn check_open() -> Result<(), String> {
    gate()?.check_open()
}

#[must_use]
pub struct Permit(());

pub fn admit() -> Result<Permit, String> {
    gate()?.admit()?;
    Ok(Permit(()))
}

impl Drop for Permit {
    fn drop(&mut self) {
        if let Ok(mut state) = gate() {
            state.writers -= 1;
        }
    }
}

#[must_use]
pub struct Maintenance(());

pub fn begin() -> Result<Maintenance, String> {
    gate()?.enter(false)?;
    Ok(Maintenance(()))
}

pub fn begin_recovery() -> Result<Maintenance, String> {
    gate()?.enter(true)?;
    Ok(Maintenance(()))
}

impl Drop for Maintenance {
    fn drop(&mut self) {
        let settled = journal::require_settled(&paths::migration_work_dir()).is_ok();
        if let Ok(mut state) = gate() {
            state.blocked |= !settled || state.owner.is_some();
            state.maintaining = false;
        }
    }
}

fn claim(path: &Path) -> Result<File, String> {
    journal::reject_link(path)?;
    let file = OpenOptions::new()
        .read(true)
        .write(true)
        .create(true)
        .truncate(false)
        .open(path)
        .map_err(|e| format!("maintenance_lock_open_failed: {e}"))?;
    if !FileExt::try_lock_exclusive(&file).map_err(|e| format!("maintenance_lock_failed: {e}"))? {
        return Err("maintenance_data_in_use".into());
    }
    Ok(file)
}

struct Reservation {
    _file: File,
    marker: PathBuf,
}

impl Reservation {
    fn acquire(root: &Path, token: &str) -> Result<Self, String> {
        let dir = root.join(".maintenance");
        journal::reject_link(&dir)?;
        fs::create_dir_all(&dir).map_err(|e| format!("maintenance_dir_failed: {e}"))?;
        let file = claim(&dir.join("data.lock"))?;
        // A surviving management process also owns bridge.lock. Do not
        // reactivate a marker left behind by a previous desktop on crash.
        let _bridge = claim(&dir.join("bridge.lock"))?;
        let marker = dir.join("owner.sha256");
        journal::reject_link(&marker)?;
        // Replace a stale directory entry without truncating any linked content.
        if let Err(error) = fs::remove_file(&marker) {
            if error.kind() != ErrorKind::NotFound {
                return Err(format!("maintenance_marker_failed: {error}"));
            }
        }
        OpenOptions::new()
            .write(true)
            .create_new(true)
            .open(&marker)
            .and_then(|mut file| write!(file, "{:x}", Sha256::digest(token.as_bytes())))
            .map_err(|e| format!("maintenance_marker_failed: {e}"))?;
        Ok(Self {
            _file: file,
            marker,
        })
    }
}

impl Drop for Reservation {
    fn drop(&mut self) {
        if let Err(error) = fs::remove_file(&self.marker) {
            log::warn!("maintenance marker cleanup failed: {error}");
        }
    }
}

#[must_use]
pub struct Exclusive {
    _reservation: Reservation,
}

pub fn exclusive() -> Result<Exclusive, String> {
    let mut state = gate()?;
    if !state.maintaining || state.owner.is_some() {
        return Err("maintenance_reservation_required".into());
    }
    let token = format!(
        "{:032x}{:032x}",
        rand::random::<u128>(),
        rand::random::<u128>()
    );
    let reservation = Reservation::acquire(&paths::user_data_dir(), &token)?;
    state.owner = Some(token);
    Ok(Exclusive {
        _reservation: reservation,
    })
}

pub fn owner_token() -> Option<String> {
    gate().ok()?.owner.clone()
}

impl Drop for Exclusive {
    fn drop(&mut self) {
        if let Ok(mut state) = gate() {
            state.owner = None;
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn bootstrap_and_recovery_admit_only_the_owner() {
        let mut state = Gate {
            blocked: true,
            ..Gate::new()
        };
        assert!(state.admit().is_err());
        assert!(state.enter(false).is_err());
        state.enter(true).unwrap();
        assert!(state.admit().is_err());
        assert!(state.enter(true).is_err());
        let mut active = Gate::new();
        active.admit().unwrap();
        assert!(active.enter(false).is_err());
        active.writers -= 1;
        active.enter(false).unwrap();
        assert!(active.admit().is_err());
    }

    #[test]
    fn bridge_recognizes_the_live_native_lease_and_rejects_stale_credentials() {
        let root = std::env::temp_dir().join(format!("af-lease-{:032x}", rand::random::<u128>()));
        let python = Path::new(env!("CARGO_MANIFEST_DIR"))
            .join("../..")
            .join(if cfg!(windows) {
                ".venv/Scripts/python.exe"
            } else {
                ".venv/bin/python"
            });
        let check = |locked: bool| {
            let output = std::process::Command::new(&python)
                .args(["-I", "-B", "-c"])
                .arg(
                    r#"
import os,sys
from pathlib import Path
from runtime_config.maintenance import OWNER_ENV,DataAccessError,bridge_access,data_access
root = Path(sys.argv[1])
locked = sys.argv[2] == 'true'
try:
    with data_access(root):
        assert not locked
except DataAccessError as exc:
    assert locked and str(exc) == 'data_maintenance_in_progress', exc
for token in ('obsolete', 'fixture'):
    os.environ[OWNER_ENV] = token
    authorized = locked and token == 'fixture'
    try:
        with bridge_access(root, migration_only=True) as verify:
            assert authorized and verify and verify()
    except DataAccessError as exc:
        assert not authorized and str(exc) == 'maintenance_owner_invalid', exc
"#,
                )
                .arg(&root)
                .arg(locked.to_string())
                .output()
                .expect("workspace Python is required for the cross-process admission test");
            assert!(
                output.status.success(),
                "{}",
                String::from_utf8_lossy(&output.stderr)
            );
        };
        let lease = Reservation::acquire(&root, "fixture").unwrap();
        check(true);
        drop(lease);
        check(false);
        fs::remove_dir_all(root).unwrap();
    }

    #[test]
    fn maintenance_respects_independent_writers_and_surviving_manager() {
        let root = std::env::temp_dir().join(format!("af-root-{:032x}", rand::random::<u128>()));
        let dir = root.join(".maintenance");
        fs::create_dir_all(&dir).unwrap();
        let shared = OpenOptions::new()
            .read(true)
            .write(true)
            .create_new(true)
            .open(dir.join("data.lock"))
            .unwrap();
        FileExt::lock_shared(&shared).unwrap();
        assert!(Reservation::acquire(&root, "one").is_err());
        drop(shared);
        let bridge = claim(&dir.join("bridge.lock")).unwrap();
        assert!(Reservation::acquire(&root, "two").is_err());
        drop(bridge);
        let lease = Reservation::acquire(&root, "three").unwrap();
        assert!(claim(&dir.join("bridge.lock")).is_ok());
        assert!(claim(&dir.join("data.lock")).is_err());
        assert_eq!(
            fs::read_to_string(&lease.marker).unwrap(),
            format!("{:x}", Sha256::digest(b"three"))
        );
        drop(lease);
        assert!(!dir.join("owner.sha256").exists());
        assert!(claim(&dir.join("data.lock")).is_ok());
        fs::remove_dir_all(root).unwrap();
    }
}
