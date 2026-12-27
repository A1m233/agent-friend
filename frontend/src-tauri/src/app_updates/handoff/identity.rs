//! Bind both ends of the private pipe to the original, registered install.
//! Never use process arguments, the current directory, or a persisted path as
//! the source of the program to copy or restart.
use super::protocol::Attempt;
use crate::{
    install_contract::{self, ActiveInstallReceipt, BuildIdentity},
    workspace_recovery::image_security::{self as security, Pins},
};
use std::{
    fs::File,
    os::windows::io::{FromRawHandle, OwnedHandle},
    path::{Path, PathBuf},
};
use windows::Win32::{
    Foundation::{HANDLE, WAIT_TIMEOUT},
    System::{
        Diagnostics::ToolHelp::{
            CreateToolhelp32Snapshot, Process32FirstW, Process32NextW, PROCESSENTRY32W,
            TH32CS_SNAPPROCESS,
        },
        Threading::{
            GetCurrentProcess, OpenProcess, WaitForSingleObject, PROCESS_QUERY_LIMITED_INFORMATION,
            PROCESS_SYNCHRONIZE,
        },
    },
};

const INVALID: &str = "update_identity_unverified";

pub(super) fn current() -> HANDLE {
    unsafe { GetCurrentProcess() }
}

pub(super) fn parent() -> Result<OwnedHandle, String> {
    let snapshot =
        unsafe { CreateToolhelp32Snapshot(TH32CS_SNAPPROCESS, 0) }.map_err(|_| INVALID)?;
    let snapshot = unsafe { OwnedHandle::from_raw_handle(snapshot.0) };
    let mut entry = PROCESSENTRY32W {
        dwSize: std::mem::size_of::<PROCESSENTRY32W>() as u32,
        ..Default::default()
    };
    unsafe { Process32FirstW(security::handle(&snapshot), &mut entry) }.map_err(|_| INVALID)?;
    while entry.th32ProcessID != std::process::id() {
        unsafe { Process32NextW(security::handle(&snapshot), &mut entry) }.map_err(|_| INVALID)?;
    }
    let process = unsafe {
        OpenProcess(
            PROCESS_QUERY_LIMITED_INFORMATION | PROCESS_SYNCHRONIZE,
            false,
            entry.th32ParentProcessID,
        )
    }
    .map_err(|_| INVALID)?;
    let parent = unsafe { OwnedHandle::from_raw_handle(process.0) };
    if security::created_at(process)? >= security::created_at(current())?
        || unsafe { WaitForSingleObject(process, 0) } != WAIT_TIMEOUT
    {
        return Err(INVALID.into());
    }
    Ok(parent)
}

pub(super) fn production() -> Option<(BuildIdentity, String)> {
    if !cfg!(target_arch = "x86_64") {
        return None;
    }
    install_contract::embedded_identity()
        .ok()?
        .filter(|(build, _)| crate::app_updates::state::public_release(build))
}

pub(super) fn launched_by(worker: &Path) -> Result<(), String> {
    let parent = parent()?;
    let sid = security::host_user(current())?;
    if sid != security::host_user(security::handle(&parent))? {
        return Err(INVALID.into());
    }
    security::pin_executable(
        &mut Pins::default(),
        security::handle(&parent),
        &sid,
        worker,
    )?;
    Ok(())
}

pub(super) struct Host {
    pub sid: String,
    pub exe: PathBuf,
    pub build: BuildIdentity,
    receipt: ActiveInstallReceipt,
}

impl Host {
    fn registered(sid: &str) -> Result<PathBuf, String> {
        Ok(security::registered_host_image(
            sid,
            option_env!("AGENT_FRIEND_INSTALL_PROFILE_JSON").ok_or(INVALID)?,
        )?)
    }

    pub(super) fn bind(pins: &mut Pins, process: HANDLE) -> Result<(Self, File), String> {
        let (build, hash) = production().ok_or(INVALID)?;
        let sid = security::host_user(process)?;
        if sid != security::host_user(current())? {
            return Err(INVALID.into());
        }
        let exe = Self::registered(&sid)?;
        let (file, _) = security::pin_executable(pins, process, &sid, &exe)?;
        let receipt = install_contract::read_active_receipt(exe.parent().ok_or(INVALID)?)?;
        if receipt.schema_version != 1
            || receipt.profile_id != build.profile_id
            || receipt.build_id != build.build_id
            || receipt.build_identity_sha256 != hash
        {
            return Err(INVALID.into());
        }
        Ok((
            Self {
                sid,
                exe,
                build,
                receipt,
            },
            file,
        ))
    }

    fn root(&self) -> &Path {
        self.exe.parent().expect("verified install root")
    }

    pub(super) fn unchanged(&self) -> Result<(), String> {
        if Self::registered(&self.sid)? != self.exe {
            return Err(INVALID.into());
        }
        install_contract::check_active_receipt(self.root(), &self.receipt)
    }

    fn committed(&self, target: &Attempt, receipt: &ActiveInstallReceipt) -> bool {
        receipt
            .version_history
            .as_ref()
            .is_some_and(|value| target.committed(receipt, value))
            || install_contract::version_history::committed_transaction_history(
                self.root(),
                receipt,
            )
            .is_some_and(|value| target.committed(receipt, &value))
    }

    pub(super) fn running_target(&self, target: &Attempt) -> bool {
        self.build.product_version == target.version
            && self.build.build_id == target.build_id
            && self.committed(target, &self.receipt)
    }

    // Pin until CreateProcess has opened the registered image. On a failed
    // transaction require the exact previous image and a usable old payload.
    pub(super) fn restart_image(
        &self,
        pins: &mut Pins,
        target: &Attempt,
        original_digest: &str,
    ) -> Result<File, String> {
        if Self::registered(&self.sid)? != self.exe {
            return Err(INVALID.into());
        }
        let mut image = pins.image(&self.exe, &self.sid)?;
        let receipt = install_contract::read_active_receipt(self.root())?;
        if self.committed(target, &receipt) {
            // The build identity is embedded into the executable itself.
            if security::digest(&mut image)? == original_digest {
                return Err(INVALID.into());
            }
        } else {
            self.unchanged()?;
            if security::digest(&mut image)? != original_digest
                || install_contract::discover_active_payload(Some(self.root()))?.is_none()
            {
                return Err(INVALID.into());
            }
        }
        Ok(image)
    }
}
