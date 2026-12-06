//! Principal facts come from OS process/pipe handles and the local SAM.

use super::objects::{Error, Result};
use std::{
    ffi::OsString,
    mem::size_of,
    os::windows::{
        ffi::OsStringExt,
        io::{AsRawHandle, FromRawHandle, OwnedHandle},
    },
    path::PathBuf,
    ptr,
};
use windows::{
    core::{w, PCWSTR, PWSTR},
    Win32::{
        Foundation::{FILETIME, HANDLE, WAIT_TIMEOUT},
        NetworkManagement::NetManagement::{
            NetApiBufferFree, NetLocalGroupGetMembers, NetUserGetInfo, LOCALGROUP_MEMBERS_INFO_0,
            USER_INFO_23,
        },
        Security::{
            GetLengthSid, GetTokenInformation, IsValidSid, RevertToSelf, SecurityIdentification,
            TokenElevation, TokenImpersonation, TokenIsAppContainer, TokenIsRestricted,
            TokenPrimary, TokenSessionId, TokenStatistics, TokenUser, PSID, TOKEN_IMPERSONATE,
            TOKEN_INFORMATION_CLASS, TOKEN_QUERY, TOKEN_STATISTICS, TOKEN_TYPE, TOKEN_USER,
        },
        System::{
            Com::CoTaskMemFree,
            Pipes::{
                GetNamedPipeClientProcessId, GetNamedPipeClientSessionId,
                GetNamedPipeServerProcessId, ImpersonateNamedPipeClient,
            },
            Threading::{
                GetCurrentThread, GetProcessId, GetProcessTimes, OpenProcess, OpenProcessToken,
                OpenThreadToken, QueryFullProcessImageNameW, WaitForSingleObject,
                PROCESS_NAME_WIN32, PROCESS_QUERY_LIMITED_INFORMATION, PROCESS_SYNCHRONIZE,
            },
        },
        UI::Shell::{FOLDERID_RoamingAppData, SHGetKnownFolderPath, KF_FLAG_DONT_VERIFY},
    },
};

pub(crate) fn handle(value: &OwnedHandle) -> HANDLE {
    HANDLE(value.as_raw_handle())
}
fn own(value: HANDLE) -> Result<OwnedHandle> {
    if value.is_invalid() {
        return Err("workspace_native_invalid_handle".into());
    }
    Ok(unsafe { OwnedHandle::from_raw_handle(value.0) })
}

#[derive(Clone, Debug, Eq, PartialEq)]
pub(crate) struct Principal {
    pub(crate) sid: Vec<u8>,
    pub(crate) logon: i64,
    pub(crate) session: u32,
    pub(crate) elevated: bool,
    pub(crate) restricted: bool,
    pub(crate) app_container: bool,
}

impl Principal {
    pub(crate) fn ordinary(&self) -> bool {
        super::descriptor::account_sid(&self.sid)
            && !self.elevated
            && !self.restricted
            && !self.app_container
            && self.session != 0
    }
}

struct TokenBuffer {
    data: Vec<usize>,
    used: usize,
}

#[cfg(test)]
pub(crate) fn active_privileges() -> Result<Vec<(u32, i32)>> {
    use windows::Win32::{
        Foundation::LUID,
        Security::{TokenPrivileges, LUID_AND_ATTRIBUTES, SE_PRIVILEGE_ENABLED},
        System::Threading::GetCurrentProcess,
    };
    let mut raw = HANDLE::default();
    unsafe {
        OpenProcessToken(GetCurrentProcess(), TOKEN_QUERY, &mut raw)?;
    }
    let token = own(raw)?;
    let raw = TokenBuffer::get(handle(&token), TokenPrivileges)?;
    let count = raw.value::<u32>()? as usize;
    let base = size_of::<u32>();
    let stride = size_of::<LUID_AND_ATTRIBUTES>();
    if count > (raw.used - base) / stride {
        return Err("workspace_caller_identity_unverified".into());
    }
    let mut enabled = Vec::new();
    for i in 0..count {
        let item = unsafe {
            raw.data
                .as_ptr()
                .cast::<u8>()
                .add(base + i * stride)
                .cast::<LUID_AND_ATTRIBUTES>()
                .read_unaligned()
        };
        if item.Attributes.contains(SE_PRIVILEGE_ENABLED) {
            let LUID { LowPart, HighPart } = item.Luid;
            enabled.push((LowPart, HighPart));
        }
    }
    enabled.sort_unstable();
    Ok(enabled)
}
impl TokenBuffer {
    fn get(token: HANDLE, kind: TOKEN_INFORMATION_CLASS) -> Result<Self> {
        let mut used = 0u32;
        let _ = unsafe { GetTokenInformation(token, kind, None, 0, &mut used) };
        if used == 0 || used > 8192 {
            return Err("workspace_caller_identity_unverified".into());
        }
        let mut data = vec![0usize; (used as usize).div_ceil(size_of::<usize>())];
        let size = used;
        unsafe {
            GetTokenInformation(token, kind, Some(data.as_mut_ptr().cast()), size, &mut used)?;
        }
        if used > size {
            return Err("workspace_caller_identity_unverified".into());
        }
        Ok(Self {
            data,
            used: used as usize,
        })
    }
    fn value<T: Copy>(&self) -> Result<T> {
        if self.used < size_of::<T>() {
            return Err("workspace_caller_identity_unverified".into());
        }
        Ok(unsafe { self.data.as_ptr().cast::<T>().read_unaligned() })
    }
    fn sid(&self, sid: PSID) -> Result<Vec<u8>> {
        let start = self.data.as_ptr() as usize;
        let at = (sid.0 as usize)
            .checked_sub(start)
            .filter(|at| *at <= self.used)
            .ok_or("workspace_caller_identity_unverified")?;
        let bytes =
            unsafe { std::slice::from_raw_parts(self.data.as_ptr().cast::<u8>(), self.used) };
        let tail = &bytes[at..];
        if tail.len() < 8 || tail[0] != 1 || tail[1] > 15 {
            return Err("workspace_caller_identity_unverified".into());
        }
        Ok(tail
            .get(..8 + tail[1] as usize * 4)
            .ok_or("workspace_caller_identity_unverified")?
            .to_vec())
    }
}

fn principal(token: HANDLE, kind: TOKEN_TYPE) -> Result<Principal> {
    let user = TokenBuffer::get(token, TokenUser)?;
    let sid = user.sid(user.value::<TOKEN_USER>()?.User.Sid)?;
    let stat = TokenBuffer::get(token, TokenStatistics)?.value::<TOKEN_STATISTICS>()?;
    if stat.TokenType != kind
        || (kind == TokenImpersonation && stat.ImpersonationLevel.0 < SecurityIdentification.0)
    {
        return Err("workspace_caller_identity_unverified".into());
    }
    let field = |k| TokenBuffer::get(token, k)?.value::<u32>();
    Ok(Principal {
        sid,
        logon: ((stat.AuthenticationId.HighPart as i64) << 32)
            | i64::from(stat.AuthenticationId.LowPart),
        session: field(TokenSessionId)?,
        elevated: field(TokenElevation)? != 0,
        restricted: field(TokenIsRestricted)? != 0,
        app_container: field(TokenIsAppContainer)? != 0,
    })
}

pub(crate) struct Process {
    pub(crate) handle: OwnedHandle,
    pub(crate) pid: u32,
    pub(crate) creation: u64,
    pub(crate) image: PathBuf,
    pub(crate) principal: Principal,
}

impl Process {
    pub(crate) fn open(pid: u32) -> Result<Self> {
        let process = own(unsafe {
            OpenProcess(
                PROCESS_QUERY_LIMITED_INFORMATION | PROCESS_SYNCHRONIZE,
                false,
                pid,
            )?
        })?;
        Self::from_handle(process)
    }
    pub(crate) fn from_handle(process: OwnedHandle) -> Result<Self> {
        let h = handle(&process);
        if unsafe { WaitForSingleObject(h, 0) } != WAIT_TIMEOUT {
            return Err("workspace_peer_closed".into());
        }
        let pid = unsafe { GetProcessId(h) };
        if pid == 0 {
            return Err("workspace_caller_identity_unverified".into());
        }
        let (mut c, mut e, mut k, mut u) = (
            FILETIME::default(),
            FILETIME::default(),
            FILETIME::default(),
            FILETIME::default(),
        );
        unsafe {
            GetProcessTimes(h, &mut c, &mut e, &mut k, &mut u)?;
        }
        let creation = (u64::from(c.dwHighDateTime) << 32) | u64::from(c.dwLowDateTime);
        let mut wide = vec![0u16; 32768];
        let mut size = wide.len() as u32;
        unsafe {
            QueryFullProcessImageNameW(h, PROCESS_NAME_WIN32, PWSTR(wide.as_mut_ptr()), &mut size)?;
        }
        let filename = wide
            .get(..size as usize)
            .ok_or("workspace_caller_identity_unverified")?;
        let mut raw = HANDLE::default();
        unsafe {
            OpenProcessToken(h, TOKEN_QUERY, &mut raw)?;
        }
        let token = own(raw)?;
        Ok(Self {
            handle: process,
            pid,
            creation,
            image: PathBuf::from(OsString::from_wide(filename)),
            principal: principal(handle(&token), TokenPrimary)?,
        })
    }
    pub(crate) fn live(&self) -> bool {
        unsafe { WaitForSingleObject(handle(&self.handle), 0) == WAIT_TIMEOUT }
    }
    pub(crate) fn data_parent(&self) -> Result<PathBuf> {
        if !self.principal.ordinary() {
            return Err("workspace_host_identity_required".into());
        }
        let mut raw = HANDLE::default();
        unsafe {
            OpenProcessToken(
                handle(&self.handle),
                TOKEN_QUERY | TOKEN_IMPERSONATE,
                &mut raw,
            )?;
        }
        let token = own(raw)?;
        let name = unsafe {
            SHGetKnownFolderPath(
                &FOLDERID_RoamingAppData,
                KF_FLAG_DONT_VERIFY,
                Some(handle(&token)),
            )?
        };
        let text = unsafe { name.to_string() };
        unsafe {
            CoTaskMemFree(Some(name.0.cast()));
        }
        Ok(PathBuf::from(text.map_err(|_| {
            Error::from("workspace_profile_unverified")
        })?))
    }
}

// An impersonation failure never leaves a privileged server acting under a
// different thread token. The guard covers all fallible calls.
struct Revert;
impl Drop for Revert {
    fn drop(&mut self) {
        if unsafe { RevertToSelf() }.is_err() {
            std::process::abort();
        }
    }
}

pub(crate) fn authenticated_client(
    pipe: HANDLE,
    mut progress: impl FnMut(super::worker_exit::Stage),
) -> Result<Process> {
    use super::worker_exit::Stage;
    progress(Stage::PipeClientId);
    let (mut pid, mut session) = (0, 0);
    unsafe {
        GetNamedPipeClientProcessId(pipe, &mut pid)?;
        GetNamedPipeClientSessionId(pipe, &mut session)?;
    }
    progress(Stage::PipePrimaryToken);
    let client = Process::open(pid)?;
    let evidence = {
        progress(Stage::PipeImpersonation);
        unsafe {
            ImpersonateNamedPipeClient(pipe)?;
        }
        let _revert = Revert;
        progress(Stage::PipeThreadToken);
        let mut raw = HANDLE::default();
        unsafe {
            OpenThreadToken(GetCurrentThread(), TOKEN_QUERY, true, &mut raw)?;
        }
        let token = own(raw)?;
        progress(Stage::PipeTokenEvidence);
        principal(handle(&token), TokenImpersonation)?
    };
    progress(Stage::PipeIdentityMatch);
    if evidence != client.principal
        || !evidence.ordinary()
        || session != evidence.session
        || !client.live()
    {
        return Err("workspace_caller_identity_unverified".into());
    }
    Ok(client)
}

pub(crate) fn match_server(pipe: HANDLE, launched: &Process) -> Result<()> {
    let mut pid = 0;
    unsafe {
        GetNamedPipeServerProcessId(pipe, &mut pid)?;
    }
    if !launched.live() || pid != launched.pid {
        return Err("workspace_server_identity_unverified".into());
    }
    let actual = Process::open(pid)?;
    if actual.creation != launched.creation
        || actual.principal != launched.principal
        || actual.image != launched.image
    {
        return Err("workspace_server_identity_unverified".into());
    }
    Ok(())
}

pub(crate) fn parent_of(child: &Process) -> Result<Process> {
    use windows::Win32::System::Diagnostics::ToolHelp::{
        CreateToolhelp32Snapshot, Process32FirstW, Process32NextW, PROCESSENTRY32W,
        TH32CS_SNAPPROCESS,
    };
    let snapshot = own(unsafe { CreateToolhelp32Snapshot(TH32CS_SNAPPROCESS, 0)? })?;
    let mut entry = PROCESSENTRY32W {
        dwSize: size_of::<PROCESSENTRY32W>() as u32,
        ..Default::default()
    };
    unsafe {
        Process32FirstW(handle(&snapshot), &mut entry)?;
    }
    loop {
        if entry.th32ProcessID == child.pid {
            let parent = Process::open(entry.th32ParentProcessID)?;
            if parent.creation >= child.creation || !parent.live() || !child.live() {
                return Err("workspace_caller_identity_unverified".into());
            }
            return Ok(parent);
        }
        unsafe { Process32NextW(handle(&snapshot), &mut entry) }
            .map_err(|_| Error::from("workspace_caller_identity_unverified"))?;
    }
}

pub(crate) struct VerifiedLaunch {
    pub(crate) host: Process,
    pub(crate) data: PathBuf,
    pub(crate) image: PathBuf,
    presenter: Option<(crate::presentation::Presentation, Process)>,
    _host: crate::image_security::VerifiedHost,
    _broker: crate::image_security::VerifiedHost,
    _binding: crate::image_security::Pins,
    _certified_images: (std::fs::File, std::fs::File),
}

fn contains_embedded_helper(host: &mut std::fs::File, helper: &mut std::fs::File) -> Result<()> {
    use std::io::{Read, Seek};
    fn read(file: &mut std::fs::File, max: usize) -> Result<Vec<u8>> {
        if file
            .metadata()
            .map_err(|_| "workspace_image_untrusted")?
            .len()
            > max as u64
        {
            return Err("workspace_image_untrusted".into());
        }
        file.rewind().map_err(|_| "workspace_image_untrusted")?;
        let mut bytes = Vec::new();
        file.take(max as u64 + 1)
            .read_to_end(&mut bytes)
            .map_err(|_| "workspace_image_untrusted")?;
        if bytes.len() > max {
            return Err("workspace_image_untrusted".into());
        }
        Ok(bytes)
    }
    let needle = read(helper, 32 * 1024 * 1024)?;
    let haystack = read(host, 256 * 1024 * 1024)?;
    if needle.len() < 256 || !needle.starts_with(b"MZ") || !haystack.starts_with(b"MZ") {
        return Err("workspace_image_untrusted".into());
    }
    // The approved binary is embedded verbatim in the registered host. A
    // neighbouring manifest or an IPC-supplied digest cannot substitute for it.
    for (offset, _) in haystack.iter().enumerate().filter(|(_, c)| **c == b'M') {
        if haystack[offset..].starts_with(&needle) {
            return Ok(());
        }
    }
    Err("workspace_image_untrusted".into())
}

impl VerifiedLaunch {
    pub(crate) fn owner(&self) -> Result<Option<windows::Win32::Foundation::HWND>> {
        self.presenter
            .as_ref()
            .map(|(p, gui)| p.resolve(handle(&gui.handle)))
            .transpose()
            .map_err(|_| "workspace_peer_closed".into())
    }

    pub(crate) fn attest(
        broker: &Process,
        launch: &super::protocol::Launch,
        mut progress: impl FnMut(super::worker_exit::Stage),
    ) -> Result<Self> {
        use super::worker_exit::Stage;
        progress(Stage::Parent);
        launch.validate(&launch.request_id)?;
        let host = parent_of(broker)?;
        if !broker.principal.ordinary()
            || broker.principal != host.principal
            || host.pid != launch.host_pid
            || host.creation != launch.host_creation
        {
            return Err("workspace_caller_identity_unverified".into());
        }
        progress(Stage::Profile);
        let profile = option_env!("AGENT_FRIEND_INSTALL_PROFILE_JSON")
            .ok_or("workspace_build_unqualified")?;
        let raw_build =
            option_env!("AGENT_FRIEND_BUILD_IDENTITY_JSON").ok_or("workspace_build_unqualified")?;
        let manifest: serde_json::Value =
            serde_json::from_str(profile).map_err(|_| "workspace_build_unqualified")?;
        let build: serde_json::Value =
            serde_json::from_str(raw_build).map_err(|_| "workspace_build_unqualified")?;
        let namespace = match manifest["profileId"].as_str() {
            Some("production") => "agent-friend",
            Some("installer-smoke") => "agent-friend-installer-smoke",
            _ => return Err("workspace_build_unqualified".into()),
        };
        let is_broker = broker.pid == std::process::id();
        if (is_broker
            && launch.presentation.is_none()
            && namespace != "agent-friend-installer-smoke")
            || (!is_broker && launch.presentation.is_some())
            || manifest["dataNamespace"] != namespace
            || build["profileId"] != manifest["profileId"]
            || !matches!(build["buildId"].as_str(),Some(value) if !value.is_empty())
        {
            return Err("workspace_build_unqualified".into());
        }
        progress(Stage::HostIdentity);
        let sid = crate::image_security::host_user(handle(&host.handle))?;
        progress(Stage::HostRegistry);
        let installed = crate::image_security::registered_host_image(&sid, profile)?;
        let mut binding = crate::image_security::Pins::default();
        // Both ends identify the ordinary presenter via the coordinator's real
        // parent and its registered image. Only the broker needs a window for UAC.
        let gui = parent_of(&host)?;
        if gui.principal != host.principal {
            return Err("workspace_caller_identity_unverified".into());
        }
        crate::image_security::pin_executable(&mut binding, handle(&gui.handle), &sid, &installed)?;
        let presenter = if let Some(p) = launch.presentation {
            p.resolve(handle(&gui.handle))
                .map_err(|_| "workspace_peer_closed")?;
            Some((p, gui))
        } else {
            None
        };
        progress(Stage::HostImage);
        let desktop = crate::image_security::verify_host(handle(&host.handle), &sid, &installed)?;
        if desktop.sha256 != launch.host_sha256 {
            return Err("workspace_image_untrusted".into());
        }
        progress(Stage::KnownFolder);
        let data = host.data_parent()?.join(namespace);
        let image = data
            .join("workspace-state")
            .join("admin-code")
            .join(&launch.request_id)
            .join("agent-friend-workspace-maintenance.exe");
        progress(Stage::BrokerImage);
        let process = crate::image_security::verify_host(handle(&broker.handle), &sid, &image)?;
        if process.sha256 != launch.helper_sha256 {
            return Err("workspace_image_untrusted".into());
        }
        progress(Stage::EmbeddedImage);
        let mut host_file = binding.image(&installed, &sid)?;
        let mut helper_file = binding.image(&image, &sid)?;
        contains_embedded_helper(&mut host_file, &mut helper_file)?;
        Ok(Self {
            host,
            data,
            image,
            presenter,
            _host: desktop,
            _broker: process,
            _binding: binding,
            _certified_images: (host_file, helper_file),
        })
    }
}

pub(crate) struct LaunchedWorker {
    handle: OwnedHandle,
    pub(crate) pid: u32,
    pub(crate) creation: u64,
}
impl LaunchedWorker {
    pub(crate) fn closed(&self) -> bool {
        unsafe {
            WaitForSingleObject(handle(&self.handle), 0)
                == windows::Win32::Foundation::WAIT_OBJECT_0
        }
    }
    pub(crate) fn matches_server(&self, pipe: HANDLE) -> Result<()> {
        let mut pid = 0;
        unsafe {
            GetNamedPipeServerProcessId(pipe, &mut pid)?;
        }
        if self.closed()
            || self.pid == 0
            || pid != self.pid
            || unsafe { GetProcessId(handle(&self.handle)) } != pid
            || crate::image_security::created_at(handle(&self.handle))? != self.creation
        {
            return Err("workspace_server_identity_unverified".into());
        }
        Ok(())
    }
    pub(crate) fn exit_status(&self) -> Result<u32> {
        if !self.closed() {
            return Err("workspace_resource_unverified".into());
        }
        let mut code = 0;
        unsafe {
            windows::Win32::System::Threading::GetExitCodeProcess(handle(&self.handle), &mut code)?;
        }
        Ok(code)
    }
}

impl VerifiedLaunch {
    /// Reachable only after validating the live registered host, its modules,
    /// the image embedded in that host and its pinned materialization.
    pub(crate) fn request_worker(&self, id: &str) -> Result<LaunchedWorker> {
        use windows::Win32::{
            System::SystemInformation::GetSystemDirectoryW,
            UI::Shell::{
                ShellExecuteExW, SEE_MASK_FLAG_NO_UI, SEE_MASK_NOASYNC, SEE_MASK_NOCLOSEPROCESS,
                SEE_MASK_NO_CONSOLE, SHELLEXECUTEINFOW,
            },
        };
        if !super::protocol::request_id_valid(id) || !self.host.live() {
            return Err("workspace_caller_identity_unverified".into());
        }
        let executable = crate::image_security::wide(self.image.as_os_str());
        let args: Vec<u16> = format!("--worker {id}").encode_utf16().chain([0]).collect();
        let mut system = vec![0u16; 32768];
        let n = unsafe { GetSystemDirectoryW(Some(&mut system)) } as usize;
        if n == 0 || n >= system.len() {
            return Err("workspace_system_directory_unavailable".into());
        }
        let mut info = SHELLEXECUTEINFOW {
            hwnd: self.owner()?.unwrap_or_default(),
            cbSize: size_of::<SHELLEXECUTEINFOW>() as u32,
            fMask: SEE_MASK_NOCLOSEPROCESS
                | SEE_MASK_NOASYNC
                | SEE_MASK_FLAG_NO_UI
                | SEE_MASK_NO_CONSOLE,
            lpVerb: w!("runas"),
            lpFile: PCWSTR(executable.as_ptr()),
            lpParameters: PCWSTR(args.as_ptr()),
            lpDirectory: PCWSTR(system.as_ptr()),
            nShow: 0,
            ..Default::default()
        };
        if let Err(error) = unsafe { ShellExecuteExW(&mut info) } {
            let winerror = error.code().0 as u32 & 0xffff;
            if !info.hProcess.is_invalid() {
                let _resource = own(info.hProcess)?;
                return Err("workspace_resource_unverified".into());
            }
            return Err(Error {
                code: if winerror == 1223 {
                    "workspace_elevation_cancelled"
                } else if matches!(winerror, 2 | 3 | 5 | 193) {
                    "workspace_elevation_not_started"
                } else {
                    "workspace_elevation_failed"
                },
                winerror: Some(winerror),
            });
        }
        let h = own(info.hProcess)?;
        let pid = unsafe { GetProcessId(handle(&h)) };
        let creation = crate::image_security::created_at(handle(&h))?;
        if pid == 0 || creation == 0 {
            return Err("workspace_resource_unverified".into());
        }
        Ok(LaunchedWorker {
            handle: h,
            pid,
            creation,
        })
    }
}

struct LocalBuffer(*mut u8);
impl Drop for LocalBuffer {
    fn drop(&mut self) {
        if !self.0.is_null() {
            unsafe {
                NetApiBufferFree(Some(self.0.cast()));
            }
        }
    }
}
fn sam_sid(sid: PSID) -> Result<Vec<u8>> {
    if sid.0.is_null() || !unsafe { IsValidSid(sid) }.as_bool() {
        return Err("workspace_unknown_owner".into());
    }
    let size = unsafe { GetLengthSid(sid) } as usize;
    if !(8..=68).contains(&size) {
        return Err("workspace_unknown_owner".into());
    }
    Ok(unsafe { std::slice::from_raw_parts(sid.0.cast::<u8>(), size) }.to_vec())
}

/// Only the two fixed local accounts of the pinned backend, and only while
/// they remain direct members of the expected local group.
pub(crate) fn sandbox_owners() -> Result<Vec<Vec<u8>>> {
    let mut group = LocalBuffer(ptr::null_mut());
    let (mut count, mut total) = (0, 0);
    let status = unsafe {
        NetLocalGroupGetMembers(
            PCWSTR::null(),
            w!("CodexSandboxUsers"),
            0,
            &mut group.0,
            64 * 1024,
            &mut count,
            &mut total,
            None,
        )
    };
    if status != 0 || count != total || count > 64 || count == 0 || group.0.is_null() {
        return Err("workspace_sandbox_identity_unavailable".into());
    }
    let members = unsafe {
        std::slice::from_raw_parts(group.0.cast::<LOCALGROUP_MEMBERS_INFO_0>(), count as usize)
    };
    let mut known = Vec::new();
    for name in [w!("CodexSandboxOffline"), w!("CodexSandboxOnline")] {
        let mut user = LocalBuffer(ptr::null_mut());
        let status = unsafe { NetUserGetInfo(PCWSTR::null(), name, 23, &mut user.0) };
        if status == 2221 {
            continue;
        } // NERR_UserNotFound
        if status != 0 || user.0.is_null() {
            return Err("workspace_sandbox_identity_unavailable".into());
        }
        let sid = sam_sid(unsafe { (*user.0.cast::<USER_INFO_23>()).usri23_user_sid })?;
        if super::descriptor::account_sid(&sid)
            && members
                .iter()
                .any(|m| sam_sid(m.lgrmi0_sid).is_ok_and(|v| v == sid))
        {
            known.push(sid);
        }
    }
    if known.is_empty() {
        return Err("workspace_sandbox_identity_unavailable".into());
    }
    Ok(known)
}
