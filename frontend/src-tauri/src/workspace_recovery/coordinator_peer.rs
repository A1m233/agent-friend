//! The GUI may request an operation. Its token and registered executable
//! identify the presenter. Only the separately qualified coordinator admits it.

use super::image_security::{self as security, Check, Pins};
use std::{
    fs::File,
    mem::size_of,
    os::windows::io::{FromRawHandle, OwnedHandle},
    path::{Path, PathBuf},
};
use windows::Win32::{
    Foundation::{HANDLE, WAIT_TIMEOUT},
    Security::{
        GetTokenInformation, TokenIsAppContainer, TokenIsRestricted, TokenPrimary, TokenSessionId,
        TokenStatistics, TOKEN_INFORMATION_CLASS, TOKEN_QUERY, TOKEN_STATISTICS,
    },
    System::{
        Diagnostics::ToolHelp::{
            CreateToolhelp32Snapshot, Process32FirstW, Process32NextW, PROCESSENTRY32W,
            TH32CS_SNAPPROCESS,
        },
        Threading::{
            GetCurrentProcess, GetProcessId, OpenProcess, OpenProcessToken, WaitForSingleObject,
            PROCESS_QUERY_LIMITED_INFORMATION, PROCESS_SYNCHRONIZE,
        },
    },
};

const UNTRUSTED: &str = "workspace_admin_untrusted_request_peer";

#[derive(PartialEq)]
struct OrdinaryUser {
    sid: String,
    logon: (i32, u32),
    session: u32,
}

fn token_field<T: Default>(token: HANDLE, which: TOKEN_INFORMATION_CLASS) -> Check<T> {
    let mut field = T::default();
    let mut returned = 0;
    unsafe {
        GetTokenInformation(
            token,
            which,
            Some(std::ptr::addr_of_mut!(field).cast()),
            size_of::<T>() as u32,
            &mut returned,
        )
    }
    .map_err(|_| UNTRUSTED)?;
    if returned as usize != size_of::<T>() {
        return Err(UNTRUSTED);
    }
    Ok(field)
}

impl OrdinaryUser {
    fn from_process(process: HANDLE) -> Check<Self> {
        let sid = security::host_user(process)?;
        let mut raw = HANDLE::default();
        unsafe { OpenProcessToken(process, TOKEN_QUERY, &mut raw) }.map_err(|_| UNTRUSTED)?;
        let held = unsafe { OwnedHandle::from_raw_handle(raw.0) };
        let token = security::handle(&held);
        let stats: TOKEN_STATISTICS = token_field(token, TokenStatistics)?;
        let session: u32 = token_field(token, TokenSessionId)?;
        if stats.TokenType != TokenPrimary
            || session == 0
            || token_field::<u32>(token, TokenIsAppContainer)? != 0
            || token_field::<u32>(token, TokenIsRestricted)? != 0
        {
            return Err(UNTRUSTED);
        }
        Ok(Self {
            sid,
            session,
            logon: (
                stats.AuthenticationId.HighPart,
                stats.AuthenticationId.LowPart,
            ),
        })
    }
}

pub(super) struct RegisteredImage {
    _directories: Pins,
    _files: (File, File),
}

impl RegisteredImage {
    fn pin(process: HANDLE, sid: &str, expected: &Path) -> Check<Self> {
        let mut pins = Pins::default();
        let files = security::pin_executable(&mut pins, process, sid, expected)?;
        Ok(Self {
            _directories: pins,
            _files: files,
        })
    }
}

pub(super) struct Endpoint {
    user: OrdinaryUser,
    _image: RegisteredImage,
    pub installed: PathBuf,
    pub creation: u64,
}

impl Endpoint {
    pub fn current() -> Check<Self> {
        let current = unsafe { GetCurrentProcess() };
        let user = OrdinaryUser::from_process(current)?;
        let profile = option_env!("AGENT_FRIEND_INSTALL_PROFILE_JSON")
            .ok_or("workspace_admin_host_unqualified")?;
        let installed = security::registered_host_image(&user.sid, profile)?;
        let image = RegisteredImage::pin(current, &user.sid, &installed)?;
        Ok(Self {
            user,
            installed,
            _image: image,
            creation: security::created_at(current)?,
        })
    }

    pub fn sid(&self) -> &str {
        &self.user.sid
    }

    // The server endpoint is owned by the actual GUI and the client endpoint
    // by the process returned by spawn(). Require the same parentage from the OS.
    fn verify(&self, process: HANDLE, parent: u32, child: u32) -> Check<RegisteredImage> {
        if unsafe { WaitForSingleObject(process, 0) } != WAIT_TIMEOUT
            || self.user != OrdinaryUser::from_process(process)?
            || parent_pid(child)? != parent
        {
            return Err(UNTRUSTED);
        }
        RegisteredImage::pin(process, self.sid(), &self.installed)
    }

    pub fn check_child(&self, child: HANDLE) -> Check<RegisteredImage> {
        if security::created_at(child)? <= self.creation {
            return Err(UNTRUSTED);
        }
        self.verify(child, std::process::id(), unsafe { GetProcessId(child) })
    }

    pub fn check_parent(&self, server_pid: u32) -> Check<Presenter> {
        let raw = unsafe {
            OpenProcess(
                PROCESS_QUERY_LIMITED_INFORMATION | PROCESS_SYNCHRONIZE,
                false,
                server_pid,
            )
        }
        .map_err(|_| UNTRUSTED)?;
        let process = unsafe { OwnedHandle::from_raw_handle(raw.0) };
        let handle = security::handle(&process);
        let creation = security::created_at(handle)?;
        if creation >= self.creation || unsafe { GetProcessId(handle) } != server_pid {
            return Err(UNTRUSTED);
        }
        let image = self.verify(handle, server_pid, std::process::id())?;
        Ok(Presenter {
            process,
            creation,
            _image: image,
        })
    }
}

pub(super) struct Presenter {
    process: OwnedHandle,
    pub creation: u64,
    _image: RegisteredImage,
}
impl Presenter {
    pub fn handle(&self) -> HANDLE {
        security::handle(&self.process)
    }
    pub fn live(&self) -> bool {
        unsafe { WaitForSingleObject(security::handle(&self.process), 0) == WAIT_TIMEOUT }
    }
    pub fn check(&self) -> Check<()> {
        if self.live() {
            Ok(())
        } else {
            Err("workspace_admin_requester_closed")
        }
    }
}

fn parent_pid(child: u32) -> Check<u32> {
    let raw = unsafe { CreateToolhelp32Snapshot(TH32CS_SNAPPROCESS, 0) }.map_err(|_| UNTRUSTED)?;
    let snapshot = unsafe { OwnedHandle::from_raw_handle(raw.0) };
    let mut entry = PROCESSENTRY32W {
        dwSize: size_of::<PROCESSENTRY32W>() as u32,
        ..Default::default()
    };
    unsafe { Process32FirstW(security::handle(&snapshot), &mut entry) }.map_err(|_| UNTRUSTED)?;
    loop {
        if entry.th32ProcessID == child {
            return Ok(entry.th32ParentProcessID);
        }
        unsafe { Process32NextW(security::handle(&snapshot), &mut entry) }
            .map_err(|_| UNTRUSTED)?;
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::{
        io::Read,
        os::windows::process::CommandExt,
        process::{Command, Stdio},
    };

    #[test]
    fn hold_test_peer() {
        if std::env::var_os("AF_WORKSPACE_TEST_PEER_STDIN").is_some() {
            let _ = std::io::stdin().read(&mut [0u8]);
        }
    }

    #[test]
    fn retained_peer_matches_parent_and_stops_being_live_after_exit() {
        let current = unsafe { GetCurrentProcess() };
        let mut child = Command::new(std::env::current_exe().unwrap())
            .args([
                "--exact",
                "workspace_recovery::coordinator_peer::tests::hold_test_peer",
            ])
            .env("AF_WORKSPACE_TEST_PEER_STDIN", "1")
            .creation_flags(0x0800_0000)
            .stdin(Stdio::piped())
            .stdout(Stdio::null())
            .stderr(Stdio::null())
            .spawn()
            .unwrap();
        let handle = security::handle(&child);
        assert_eq!(parent_pid(child.id()), Ok(std::process::id()));
        assert!(security::created_at(handle).unwrap() > security::created_at(current).unwrap());
        assert!(
            OrdinaryUser::from_process(handle).unwrap()
                == OrdinaryUser::from_process(current).unwrap()
        );
        assert_eq!(unsafe { WaitForSingleObject(handle, 0) }, WAIT_TIMEOUT);
        drop(child.stdin.take());
        assert!(child.wait().unwrap().success());
        assert_ne!(unsafe { WaitForSingleObject(handle, 0) }, WAIT_TIMEOUT);
    }
}
