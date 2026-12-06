//! Shared by the normal desktop and its single-purpose maintenance broker.
//! These checks preserve the installation's trust against other local users.
//! The verified installation/build is the source of the original bytes.
use sha2::{Digest, Sha256};
use std::{
    collections::HashMap,
    ffi::{OsStr, OsString},
    fs::{File, OpenOptions},
    io::{Read, Seek},
    mem::size_of,
    os::windows::{
        ffi::{OsStrExt, OsStringExt},
        fs::{MetadataExt, OpenOptionsExt},
        io::{AsRawHandle, FromRawHandle, OwnedHandle},
    },
    path::{Component, Path, PathBuf, Prefix},
    ptr,
};
use windows::{
    core::{PCWSTR, PWSTR},
    Wdk::{
        Foundation::OBJECT_ATTRIBUTES,
        Storage::FileSystem::{
            NtOpenFile, FILE_DIRECTORY_FILE, FILE_NON_DIRECTORY_FILE, FILE_OPEN_REPARSE_POINT,
            FILE_SYNCHRONOUS_IO_NONALERT,
        },
    },
    Win32::{
        Foundation::{
            GetLastError, LocalFree, ERROR_NO_MORE_FILES, FILETIME, HANDLE, HLOCAL,
            OBJ_CASE_INSENSITIVE, OBJ_DONT_REPARSE, UNICODE_STRING,
        },
        Security::{
            Authorization::{ConvertSidToStringSidW, GetSecurityInfo, SE_FILE_OBJECT},
            GetAce, GetTokenInformation, IsTokenRestricted, TokenElevation, TokenUser,
            ACCESS_ALLOWED_ACE, ACE_HEADER, ACL, DACL_SECURITY_INFORMATION,
            OWNER_SECURITY_INFORMATION, PSECURITY_DESCRIPTOR, PSID, TOKEN_ELEVATION, TOKEN_QUERY,
            TOKEN_USER,
        },
        Storage::FileSystem::{
            FileIdInfo, GetDriveTypeW, GetFileInformationByHandleEx, GetFinalPathNameByHandleW,
            GetVolumeInformationByHandleW, FILE_ATTRIBUTE_REPARSE_POINT,
            FILE_FLAG_BACKUP_SEMANTICS, FILE_FLAG_OPEN_REPARSE_POINT, FILE_ID_INFO,
            FILE_READ_ATTRIBUTES, FILE_READ_DATA, FILE_SHARE_READ, FILE_SHARE_WRITE, FILE_TRAVERSE,
            READ_CONTROL, SYNCHRONIZE, VOLUME_NAME_GUID,
        },
        System::{
            Diagnostics::ToolHelp::{
                CreateToolhelp32Snapshot, Module32FirstW, Module32NextW, MODULEENTRY32W,
                TH32CS_SNAPMODULE, TH32CS_SNAPMODULE32,
            },
            Threading::{
                GetProcessId, GetProcessTimes, OpenProcessToken, QueryFullProcessImageNameW,
                PROCESS_NAME_WIN32,
            },
            IO::IO_STATUS_BLOCK,
        },
    },
};

pub(crate) type Check<T> = Result<T, &'static str>;
const UNTRUSTED: &str = "workspace_admin_untrusted_image";
const UNSAFE: &str = "workspace_admin_unsafe_path";
const IDENTITY: &str = "workspace_admin_untrusted_host";
const TRUSTED_INSTALLER: &str = "S-1-5-80-956008885-3418522649-1831038044-1853292631-2271478464";

pub(crate) fn wide(s: &OsStr) -> Vec<u16> {
    s.encode_wide().chain(Some(0)).collect()
}

pub(crate) fn handle(f: &impl AsRawHandle) -> HANDLE {
    HANDLE(f.as_raw_handle())
}

pub(crate) fn created_at(process: HANDLE) -> Check<u64> {
    let (mut created, mut exit, mut kernel, mut user) = Default::default();
    unsafe { GetProcessTimes(process, &mut created, &mut exit, &mut kernel, &mut user) }
        .map_err(|_| IDENTITY)?;
    let FILETIME {
        dwLowDateTime,
        dwHighDateTime,
    } = created;
    Ok((u64::from(dwHighDateTime) << 32) | u64::from(dwLowDateTime))
}

pub(crate) struct LocalMemory(pub(crate) *mut std::ffi::c_void);
impl Drop for LocalMemory {
    fn drop(&mut self) {
        unsafe {
            let _ = LocalFree(Some(HLOCAL(self.0)));
        }
    }
}

fn sid_text(sid: PSID) -> Check<String> {
    let mut text = PWSTR::null();
    unsafe { ConvertSidToStringSidW(sid, &mut text) }.map_err(|_| IDENTITY)?;
    let _memory = LocalMemory(text.0.cast());
    unsafe { text.to_string() }.map_err(|_| IDENTITY)
}

pub(crate) fn host_user(process: HANDLE) -> Check<String> {
    let mut token = HANDLE::default();
    unsafe { OpenProcessToken(process, TOKEN_QUERY, &mut token) }.map_err(|_| IDENTITY)?;
    let token = unsafe { OwnedHandle::from_raw_handle(token.0) };
    let mut elevation = TOKEN_ELEVATION::default();
    let mut needed = 0;
    unsafe {
        GetTokenInformation(
            handle(&token),
            TokenElevation,
            Some(ptr::addr_of_mut!(elevation).cast()),
            size_of::<TOKEN_ELEVATION>() as u32,
            &mut needed,
        )
    }
    .map_err(|_| IDENTITY)?;
    if elevation.TokenIsElevated != 0 || unsafe { IsTokenRestricted(handle(&token)) }.is_ok() {
        return Err(IDENTITY);
    }
    unsafe {
        let _ = GetTokenInformation(handle(&token), TokenUser, None, 0, &mut needed);
    }
    if needed < size_of::<TOKEN_USER>() as u32 || needed > 65536 {
        return Err(IDENTITY);
    }
    let mut aligned = vec![0usize; (needed as usize).div_ceil(size_of::<usize>())];
    unsafe {
        GetTokenInformation(
            handle(&token),
            TokenUser,
            Some(aligned.as_mut_ptr().cast()),
            needed,
            &mut needed,
        )
        .map_err(|_| IDENTITY)?;
        sid_text((*aligned.as_ptr().cast::<TOKEN_USER>()).User.Sid)
    }
}

pub(crate) fn registered_host_image(sid: &str, profile_json: &str) -> Check<PathBuf> {
    use winreg::{enums::HKEY_USERS, RegKey};
    let profile: serde_json::Value = serde_json::from_str(profile_json).map_err(|_| IDENTITY)?;
    let name = profile["registryProductName"].as_str().ok_or(IDENTITY)?;
    let binary = profile["mainBinaryName"].as_str().ok_or(IDENTITY)?;
    if !matches!(name, "agent-friend" | "agent-friend-installer-smoke") || name != binary {
        return Err(IDENTITY);
    }
    let users = RegKey::predef(HKEY_USERS);
    let product = users
        .open_subkey(format!(r"{sid}\Software\agentfriend\{name}"))
        .map_err(|_| IDENTITY)?;
    let uninstall = users
        .open_subkey(format!(
            r"{sid}\Software\Microsoft\Windows\CurrentVersion\Uninstall\{name}"
        ))
        .map_err(|_| IDENTITY)?;
    let first: String = product.get_value("").map_err(|_| IDENTITY)?;
    let second: String = uninstall
        .get_value("InstallLocation")
        .map_err(|_| IDENTITY)?;
    fn install_location(value: &str) -> Check<&str> {
        let value = value
            .strip_prefix('"')
            .and_then(|s| s.strip_suffix('"'))
            .unwrap_or(value);
        if value.is_empty() || value.contains('"') {
            return Err(IDENTITY);
        }
        Ok(value)
    }
    let first = install_location(&first)?;
    let second = install_location(&second)?;
    if !first.eq_ignore_ascii_case(&second) {
        return Err(IDENTITY);
    }
    Ok(local_path(Path::new(first))?.join(format!("{binary}.exe")))
}

fn trusted(sid: &str, host_sid: &str) -> bool {
    sid == host_sid || matches!(sid, "S-1-5-18" | "S-1-5-32-544" | TRUSTED_INSTALLER)
}

fn check_acl(file: &File, host_sid: &str, leaf: bool, private: bool) -> Check<()> {
    let (mut owner, mut descriptor) = (PSID::default(), PSECURITY_DESCRIPTOR::default());
    let mut acl: *mut ACL = ptr::null_mut();
    unsafe {
        GetSecurityInfo(
            handle(file),
            SE_FILE_OBJECT,
            OWNER_SECURITY_INFORMATION | DACL_SECURITY_INFORMATION,
            Some(&mut owner),
            None,
            Some(&mut acl),
            None,
            Some(&mut descriptor),
        )
        .ok()
    }
    .map_err(|_| UNSAFE)?;
    let _descriptor = LocalMemory(descriptor.0);
    if acl.is_null() || !trusted(&sid_text(owner)?, host_sid) {
        return Err(UNSAFE);
    }
    // An actual read/traverse handle denies rename/delete; its pinned child
    // keeps an ancestor nonempty (NTFS forbids installing a reparse point).
    // Rewriting ACL/ownership or deleting children is never admissible. The
    // private staging and loader directories also exclude all ordinary writes.
    let prohibited = if leaf { 0x500d_0156 } else { 0x500c_0040 };
    for index in 0..unsafe { (*acl).AceCount } {
        let mut ace = ptr::null_mut();
        unsafe { GetAce(acl, index.into(), &mut ace) }.map_err(|_| UNSAFE)?;
        let header = unsafe { &*ace.cast::<ACE_HEADER>() };
        if (!private && header.AceFlags & 8 != 0) || header.AceType == 1 {
            continue;
        }
        if header.AceType != 0 || usize::from(header.AceSize) < size_of::<ACCESS_ALLOWED_ACE>() {
            return Err(UNSAFE);
        }
        let ace = unsafe { &*ace.cast::<ACCESS_ALLOWED_ACE>() };
        if private || ace.Mask & prohibited != 0 {
            let sid = PSID(ptr::addr_of!(ace.SidStart).cast_mut().cast());
            if !trusted(&sid_text(sid)?, host_sid) {
                return Err(UNSAFE);
            }
        }
    }
    Ok(())
}

pub(crate) fn check_private_file(file: &File, sid: &str) -> Check<()> {
    Pins::ordinary(file, false)?;
    check_acl(file, sid, true, true)
}

fn local_path(path: &Path) -> Check<PathBuf> {
    let mut pieces = path.components();
    let Some(Component::Prefix(prefix)) = pieces.next() else {
        return Err(UNSAFE);
    };
    let drive = match prefix.kind() {
        Prefix::Disk(drive) | Prefix::VerbatimDisk(drive) => drive,
        _ => return Err(UNSAFE),
    };
    if pieces.next() != Some(Component::RootDir) {
        return Err(UNSAFE);
    }
    let root = PathBuf::from(format!("{}:\\", char::from(drive)));
    if unsafe { GetDriveTypeW(PCWSTR(wide(root.as_os_str()).as_ptr())) } != 3 {
        return Err(UNSAFE);
    }
    let mut result = root;
    for piece in pieces {
        let Component::Normal(name) = piece else {
            return Err(UNSAFE);
        };
        if name.encode_wide().any(|c| c == 0 || c == 58) {
            return Err(UNSAFE);
        }
        result.push(name);
    }
    Ok(result)
}

#[derive(Default)]
pub(crate) struct Pins {
    directories: HashMap<PathBuf, (File, bool)>,
}
impl Pins {
    fn sharing(strict: bool) -> u32 {
        if strict {
            FILE_SHARE_READ.0
        } else {
            (FILE_SHARE_READ | FILE_SHARE_WRITE).0
        }
    }
    fn root(path: &Path, strict: bool) -> Check<File> {
        let file = OpenOptions::new()
            .access_mode((READ_CONTROL | FILE_READ_ATTRIBUTES | FILE_TRAVERSE).0)
            .share_mode(Self::sharing(strict))
            .custom_flags(FILE_FLAG_OPEN_REPARSE_POINT.0 | FILE_FLAG_BACKUP_SEMANTICS.0)
            .open(path)
            .map_err(|_| UNSAFE)?;
        Self::ordinary(&file, true)?;
        let mut fs = [0; 32];
        unsafe {
            GetVolumeInformationByHandleW(handle(&file), None, None, None, None, Some(&mut fs))
        }
        .map_err(|_| UNSAFE)?;
        let mut name = [0; 64];
        let length =
            unsafe { GetFinalPathNameByHandleW(handle(&file), &mut name, VOLUME_NAME_GUID) }
                as usize;
        if length == 0 || length >= name.len() {
            return Err(UNSAFE);
        }
        let volume = String::from_utf16(&name[..length]).map_err(|_| UNSAFE)?;
        // Reject DOS device aliases that start in a subdirectory on the volume.
        if fs[..5] != [78, 84, 70, 83, 0]
            || !volume.starts_with(r"\\?\Volume{")
            || !volume.ends_with("}\\")
            || volume.len() != 49
        {
            return Err(UNSAFE);
        }
        Ok(file)
    }

    fn ordinary(file: &File, directory: bool) -> Check<()> {
        let md = file.metadata().map_err(|_| UNSAFE)?;
        if md.is_dir() != directory || md.file_attributes() & FILE_ATTRIBUTE_REPARSE_POINT.0 != 0 {
            return Err(UNSAFE);
        }
        Ok(())
    }

    fn child(parent: &File, name: &OsStr, directory: bool, strict: bool) -> Check<File> {
        let mut text: Vec<_> = name.encode_wide().collect();
        if text.is_empty() || text.len() > 255 || text.iter().any(|u| [0, 47, 58, 92].contains(u)) {
            return Err(UNSAFE);
        }
        let len = (text.len() * 2) as u16;
        let unicode = UNICODE_STRING {
            Length: len,
            MaximumLength: len,
            Buffer: PWSTR(text.as_mut_ptr()),
        };
        let attrs = OBJECT_ATTRIBUTES {
            Length: size_of::<OBJECT_ATTRIBUTES>() as u32,
            RootDirectory: handle(parent),
            ObjectName: &unicode,
            Attributes: OBJ_CASE_INSENSITIVE | OBJ_DONT_REPARSE,
            ..Default::default()
        };
        let mut raw = HANDLE::default();
        let mut iosb = IO_STATUS_BLOCK::default();
        let access = if directory {
            FILE_TRAVERSE
        } else {
            FILE_READ_DATA
        };
        let kind = if directory {
            FILE_DIRECTORY_FILE
        } else {
            FILE_NON_DIRECTORY_FILE
        };
        let status = unsafe {
            NtOpenFile(
                &mut raw,
                (READ_CONTROL | FILE_READ_ATTRIBUTES | SYNCHRONIZE | access).0,
                &attrs,
                &mut iosb,
                Self::sharing(strict || !directory),
                (FILE_OPEN_REPARSE_POINT | FILE_SYNCHRONOUS_IO_NONALERT | kind).0,
            )
        };
        if status.0 < 0 || raw.is_invalid() {
            return Err(UNSAFE);
        }
        let file = unsafe { File::from_raw_handle(raw.0) };
        Self::ordinary(&file, directory)?;
        Self::ordinary(parent, true)?;
        Ok(file)
    }

    pub(crate) fn directory(&mut self, path: &Path, sid: &str, strict: bool) -> Check<()> {
        let path = local_path(path)?;
        for part in path.ancestors().collect::<Vec<_>>().into_iter().rev() {
            let strict_here = strict && part == path;
            if !self
                .directories
                .get(part)
                .is_some_and(|(_, existing_strict)| *existing_strict || !strict_here)
            {
                let file = match (part.parent(), part.file_name()) {
                    (Some(parent), Some(name)) => Self::child(
                        &self.directories.get(parent).ok_or(UNSAFE)?.0,
                        name,
                        true,
                        strict_here,
                    )?,
                    (None, None) => Self::root(part, strict_here)?,
                    _ => return Err(UNSAFE),
                };
                // A loader directory may already be pinned as another image's
                // ancestor. Acquire its stronger sharing mode on the same object
                // before releasing the previous handle.
                if let Some((older, _)) = self.directories.get(part) {
                    if file_id(older)? != file_id(&file)? {
                        return Err(UNSAFE);
                    }
                }
                check_acl(&file, sid, strict_here, false)?;
                self.directories
                    .insert(part.to_owned(), (file, strict_here));
            }
        }
        Ok(())
    }

    pub(crate) fn image(&mut self, path: &Path, sid: &str) -> Check<File> {
        let path = local_path(path)?;
        let parent = path.parent().ok_or(UNSAFE)?;
        self.directory(parent, sid, true)?;
        let file = Self::child(
            &self.directories[parent].0,
            path.file_name().ok_or(UNSAFE)?,
            false,
            true,
        )?;
        check_acl(&file, sid, true, false)?;
        Ok(file)
    }

    pub(crate) fn private_directory(&mut self, path: &Path, sid: &str) -> Check<()> {
        self.directory(path, sid, true)?;
        check_acl(&self.directories[&local_path(path)?].0, sid, true, true)
    }

    pub(crate) fn workspace_state(&mut self, path: &Path, sid: &str) -> Check<()> {
        // Bridge atomically replaces its progress index while this pin is live.
        // Share writes on the parent, still deny delete and verify the private ACL.
        self.directory(path, sid, false)?;
        check_acl(&self.directories[&local_path(path)?].0, sid, true, true)
    }

    pub(crate) fn release_directory(&mut self, path: &Path) -> Check<()> {
        self.directories.remove(&local_path(path)?).ok_or(UNSAFE)?;
        Ok(())
    }
}

pub(crate) fn digest(file: &mut File) -> Check<String> {
    file.rewind().map_err(|_| UNTRUSTED)?;
    let mut sha = Sha256::new();
    let mut buf = [0u8; 32 * 1024];
    loop {
        let n = file.read(&mut buf).map_err(|_| UNTRUSTED)?;
        if n == 0 {
            break;
        }
        sha.update(&buf[..n]);
    }
    Ok(format!("{:x}", sha.finalize()))
}

fn file_id(file: &File) -> Check<(u64, [u8; 16])> {
    let mut id = FILE_ID_INFO::default();
    unsafe {
        GetFileInformationByHandleEx(
            handle(file),
            FileIdInfo,
            ptr::addr_of_mut!(id).cast(),
            size_of::<FILE_ID_INFO>() as u32,
        )
    }
    .map_err(|_| UNTRUSTED)?;
    if id.FileId.Identifier == [0; 16] {
        return Err(UNTRUSTED);
    }
    Ok((id.VolumeSerialNumber, id.FileId.Identifier))
}

pub(crate) struct VerifiedHost {
    pub(crate) sha256: String,
    _directories: Pins,
    _images: Vec<File>,
}

pub(crate) fn verify_host(process: HANDLE, sid: &str, expected: &Path) -> Check<VerifiedHost> {
    if host_user(process)? != sid {
        return Err(IDENTITY);
    }
    verify_image(process, sid, expected)
}

/// Match the process executable to the registered installation. Callers that
/// perform maintenance must additionally verify all mapped images below.
pub(crate) fn pin_executable(
    pins: &mut Pins,
    process: HANDLE,
    sid: &str,
    expected: &Path,
) -> Check<(File, File)> {
    let mut buffer = vec![0u16; 32768];
    let mut len = buffer.len() as u32;
    unsafe {
        QueryFullProcessImageNameW(
            process,
            PROCESS_NAME_WIN32,
            PWSTR(buffer.as_mut_ptr()),
            &mut len,
        )
    }
    .map_err(|_| IDENTITY)?;
    let actual = PathBuf::from(OsString::from_wide(&buffer[..len as usize]));
    let host = pins.image(&actual, sid)?;
    let selected = pins.image(expected, sid)?;
    if file_id(&host)? != file_id(&selected)? {
        return Err(IDENTITY);
    }
    Ok((host, selected))
}

pub(crate) fn verify_image(process: HANDLE, sid: &str, expected: &Path) -> Check<VerifiedHost> {
    let mut pins = Pins::default();
    let (mut host, selected) = pin_executable(&mut pins, process, sid, expected)?;
    let sha256 = digest(&mut host)?;
    let mut images = vec![host, selected];
    let pid = unsafe { GetProcessId(process) };
    let snapshot =
        unsafe { CreateToolhelp32Snapshot(TH32CS_SNAPMODULE | TH32CS_SNAPMODULE32, pid) }
            .map_err(|_| UNTRUSTED)?;
    let snapshot = unsafe { OwnedHandle::from_raw_handle(snapshot.0) };
    let mut module = MODULEENTRY32W {
        dwSize: size_of::<MODULEENTRY32W>() as u32,
        ..Default::default()
    };
    unsafe { Module32FirstW(handle(&snapshot), &mut module) }.map_err(|_| UNTRUSTED)?;
    loop {
        let len = module
            .szExePath
            .iter()
            .position(|c| *c == 0)
            .ok_or(UNTRUSTED)?;
        if images.len() > 2048 || len == 0 {
            return Err(UNTRUSTED);
        }
        let path = PathBuf::from(OsString::from_wide(&module.szExePath[..len]));
        images.push(pins.image(&path, sid)?);
        if unsafe { Module32NextW(handle(&snapshot), &mut module) }.is_err() {
            if unsafe { GetLastError() } != ERROR_NO_MORE_FILES {
                return Err(UNTRUSTED);
            }
            break;
        }
    }
    Ok(VerifiedHost {
        sha256,
        _directories: pins,
        _images: images,
    })
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::fs;

    struct Fixture(PathBuf);
    impl Fixture {
        fn new() -> Self {
            let path = std::env::temp_dir().join(format!(
                "af-maintenance-pins-{:032x}",
                rand::random::<u128>()
            ));
            fs::create_dir(&path).unwrap();
            fs::create_dir(path.join("child")).unwrap();
            fs::write(path.join("child").join("fixed"), b"bound").unwrap();
            Self(path)
        }
        fn handle(&self) -> File {
            OpenOptions::new()
                .access_mode((FILE_TRAVERSE | FILE_READ_ATTRIBUTES | READ_CONTROL).0)
                .share_mode(Pins::sharing(false))
                .custom_flags(FILE_FLAG_BACKUP_SEMANTICS.0 | FILE_FLAG_OPEN_REPARSE_POINT.0)
                .open(&self.0)
                .unwrap()
        }
    }
    impl Drop for Fixture {
        fn drop(&mut self) {
            let _ = fs::remove_dir(self.0.join("junction"));
            let _ = fs::remove_dir(self.0.join("empty-control"));
            let _ = fs::remove_dir(self.0.join("junction-target"));
            let _ = fs::remove_file(self.0.join("child").join("fixed"));
            let _ = fs::remove_file(self.0.join("child").join("moved"));
            let _ = fs::remove_dir(self.0.join("child"));
            let _ = fs::remove_dir(self.0.join("moved_dir"));
            let _ = fs::remove_dir(&self.0);
        }
    }
    #[test]
    fn parent_and_image_pins_preserve_opened_identity() {
        let fixture = Fixture::new();
        let root = fixture.handle();
        let child = Pins::child(&root, OsStr::new("child"), true, false).unwrap();
        let image = Pins::child(&child, OsStr::new("fixed"), false, true).unwrap();
        let path = fixture.0.join("child").join("fixed");
        assert_eq!(
            file_id(&image).unwrap(),
            file_id(&File::open(&path).unwrap()).unwrap()
        );
        assert!(fs::rename(&path, path.with_file_name("moved")).is_err());
        assert!(fs::rename(fixture.0.join("child"), fixture.0.join("moved_dir")).is_err());
        assert!(OpenOptions::new().write(true).open(&path).is_err());
        let sibling = path.with_file_name("unrelated");
        fs::write(&sibling, b"other operation").unwrap();
        let renamed = path.with_file_name("unrelated-renamed");
        fs::rename(&sibling, &renamed).unwrap();
        fs::remove_file(renamed).unwrap();
        drop(image);
        drop(child);
        drop(root);
        fs::rename(&path, path.with_file_name("moved")).unwrap();
    }
    #[test]
    fn pins_refuse_preexisting_delete_or_write_handles() {
        let fixture = Fixture::new();
        let root = fixture.handle();
        let path = fixture.0.join("child");
        let deletion = OpenOptions::new()
            .access_mode(0x10000)
            .share_mode(7)
            .custom_flags(FILE_FLAG_BACKUP_SEMANTICS.0)
            .open(&path)
            .unwrap();
        assert!(Pins::child(&root, OsStr::new("child"), true, false).is_err());
        drop(deletion);
        let directory_writer = OpenOptions::new()
            .access_mode(2)
            .share_mode(7)
            .custom_flags(FILE_FLAG_BACKUP_SEMANTICS.0)
            .open(&path)
            .unwrap();
        assert!(Pins::child(&root, OsStr::new("child"), true, true).is_err());
        let child = Pins::child(&root, OsStr::new("child"), true, false).unwrap();
        drop(directory_writer);
        let writer = OpenOptions::new()
            .write(true)
            .share_mode(7)
            .open(path.join("fixed"))
            .unwrap();
        assert!(Pins::child(&child, OsStr::new("fixed"), false, true).is_err());
        drop(writer);
        assert!(Pins::child(&child, OsStr::new("fixed"), false, true).is_ok());
    }
    #[test]
    fn request_stage_refuses_directory_junction() {
        let fixture = Fixture::new();
        let link = fixture.0.join("junction");
        let destination = fixture.0.join("junction-target");
        fs::create_dir(&destination).unwrap();
        // Junctions can be created by an ordinary NTFS user. The fixture paths
        // are data in the environment and never interpolated into shell source.
        let result=std::process::Command::new("powershell.exe")
            .args(["-NoProfile","-NonInteractive","-Command",
                "New-Item -ItemType Junction -Path $env:AF_PIN_FIXTURE_LINK -Target $env:AF_PIN_FIXTURE_TARGET -ErrorAction Stop | Out-Null"])
            .env("AF_PIN_FIXTURE_LINK",&link).env("AF_PIN_FIXTURE_TARGET",&destination)
            .output().unwrap();
        assert!(
            result.status.success(),
            "{}",
            String::from_utf8_lossy(&result.stderr)
        );
        assert!(Pins::child(&fixture.handle(), OsStr::new("junction"), true, false).is_err());
        // Check a Windows-created local junction against an empty control and
        // the pinned, nonempty ancestor using an already open attributes handle.
        use windows::Win32::{Foundation::ERROR_DIR_NOT_EMPTY, System::IO::DeviceIoControl};
        const GET_REPARSE_POINT: u32 = 0x0009_00a8;
        const SET_REPARSE_POINT: u32 = 0x0009_00a4;
        let attr_handle = |p: &Path, rights: u32| {
            OpenOptions::new()
                .access_mode(rights)
                .share_mode(7)
                .custom_flags(FILE_FLAG_BACKUP_SEMANTICS.0 | FILE_FLAG_OPEN_REPARSE_POINT.0)
                .open(p)
                .unwrap()
        };
        let template = attr_handle(&link, 0x80);
        let mut data = [0u8; 16384];
        let mut size = 0;
        unsafe {
            DeviceIoControl(
                handle(&template),
                GET_REPARSE_POINT,
                None,
                0,
                Some(data.as_mut_ptr().cast()),
                data.len() as u32,
                Some(&mut size),
                None,
            )
        }
        .unwrap();
        let set = |f: &File| unsafe {
            DeviceIoControl(
                handle(f),
                SET_REPARSE_POINT,
                Some(data.as_ptr().cast()),
                size,
                None,
                0,
                Some(&mut 0),
                None,
            )
        };
        let empty = fixture.0.join("empty-control");
        fs::create_dir(&empty).unwrap();
        set(&attr_handle(&empty, 0x100)).unwrap();
        assert!(
            fs::symlink_metadata(&empty).unwrap().file_attributes()
                & FILE_ATTRIBUTE_REPARSE_POINT.0
                != 0
        );
        let existing_writer = attr_handle(&fixture.0.join("child"), 0x100);
        let root = fixture.handle();
        let ancestor = Pins::child(&root, OsStr::new("child"), true, false).unwrap();
        let original = Pins::child(&ancestor, OsStr::new("fixed"), false, true).unwrap();
        assert_eq!(
            set(&existing_writer).unwrap_err().code(),
            ERROR_DIR_NOT_EMPTY.to_hresult()
        );
        assert_eq!(
            file_id(&original).unwrap(),
            file_id(&File::open(fixture.0.join("child").join("fixed")).unwrap()).unwrap()
        );
    }
}
