//! Local NTFS objects reached through live, non-delete-sharing parent handles.

use super::descriptor::Descriptor;
use std::{
    ffi::{c_void, OsStr},
    fs::{File, OpenOptions},
    mem::size_of,
    os::windows::{
        ffi::OsStrExt,
        fs::OpenOptionsExt,
        io::{AsRawHandle, FromRawHandle},
    },
    path::Path,
    ptr,
    sync::Arc,
};
use windows::core::PCWSTR;
use windows::Win32::{
    Foundation::HANDLE,
    Security::{
        InitializeSecurityDescriptor, IsValidAcl, SetSecurityDescriptorControl,
        SetSecurityDescriptorDacl, ACL, PSECURITY_DESCRIPTOR, SECURITY_DESCRIPTOR,
        SECURITY_DESCRIPTOR_CONTROL,
    },
    Storage::FileSystem::{
        FileIdExtdDirectoryInfo, FileIdExtdDirectoryRestartInfo, FileIdInfo, GetDriveTypeW,
        GetFileInformationByHandle, GetFileInformationByHandleEx, GetFileType,
        BY_HANDLE_FILE_INFORMATION, FILE_FLAG_BACKUP_SEMANTICS, FILE_FLAG_OPEN_REPARSE_POINT,
        FILE_ID_INFO, FILE_TYPE_DISK,
    },
};

#[derive(Clone, Copy, Debug, PartialEq, Eq, Hash)]
pub(crate) struct Binding {
    pub(crate) volume: u64,
    pub(crate) file_id: [u8; 16],
}

#[derive(Clone, Debug, PartialEq, Eq)]
pub(crate) struct Error {
    pub(crate) code: &'static str,
    pub(crate) winerror: Option<u32>,
}

impl From<&'static str> for Error {
    fn from(code: &'static str) -> Self {
        Self {
            code,
            winerror: None,
        }
    }
}

impl Error {
    pub(crate) fn windows(code: u32) -> Self {
        Self {
            code: if code == 5 {
                "workspace_access_denied"
            } else {
                "workspace_native_io"
            },
            winerror: Some(code),
        }
    }
}

impl From<windows::core::Error> for Error {
    fn from(error: windows::core::Error) -> Self {
        Self::windows(error.code().0 as u32 & 0xffff)
    }
}

pub(crate) type Result<T> = std::result::Result<T, Error>;

#[repr(C)]
struct UnicodeString {
    length: u16,
    maximum_length: u16,
    buffer: *const u16,
}

#[repr(C)]
struct ObjectAttributes {
    length: u32,
    root: *mut c_void,
    name: *const UnicodeString,
    flags: u32,
    security_descriptor: *mut c_void,
    quality_of_service: *mut c_void,
}

#[link(name = "ntdll")]
extern "system" {
    fn NtOpenFile(
        handle: *mut *mut c_void,
        access: u32,
        attributes: *const ObjectAttributes,
        status_block: *mut [usize; 2],
        share: u32,
        options: u32,
    ) -> i32;
    fn NtQuerySecurityObject(
        handle: *mut c_void,
        information: u32,
        descriptor: *mut c_void,
        size: u32,
        needed: *mut u32,
    ) -> i32;
    fn NtSetSecurityObject(handle: *mut c_void, information: u32, descriptor: *mut c_void) -> i32;
    fn RtlNtStatusToDosError(status: i32) -> u32;
}

fn nt(status: i32) -> Result<()> {
    if status == 0xc000050bu32 as i32 {
        return Err("workspace_unsafe_object".into()); // STATUS_REPARSE_POINT_ENCOUNTERED
    }
    if status < 0 {
        return Err(Error::windows(unsafe { RtlNtStatusToDosError(status) }));
    }
    Ok(())
}

pub(crate) fn component(name: &str) -> Result<()> {
    let stem = name
        .split('.')
        .next()
        .unwrap_or("")
        .trim_end_matches(' ')
        .to_ascii_uppercase();
    if name.is_empty()
        || name.encode_utf16().count() > 255
        || name.ends_with(['.', ' '])
        || name
            .chars()
            .any(|c| c.is_control() || "\\/:*?\"<>|".contains(c))
        || matches!(
            stem.as_str(),
            "CON" | "PRN" | "AUX" | "NUL" | "CONIN$" | "CONOUT$"
        )
        || ["COM", "LPT"].iter().any(|p| {
            stem.strip_prefix(p).is_some_and(|s| {
                matches!(
                    s,
                    "1" | "2" | "3" | "4" | "5" | "6" | "7" | "8" | "9" | "¹" | "²" | "³"
                )
            })
        })
    {
        return Err("workspace_unsafe_path".into());
    }
    Ok(())
}

#[derive(Clone, Copy, PartialEq, Eq)]
pub(crate) enum Access {
    Identity,
    Inspect,
    Supply,
    List,
    Maintain,
}

impl Access {
    fn rights(self, directory: bool) -> u32 {
        // Attribute-only handles do not enforce share-delete exclusion. Use
        // traverse on directories and data-read access on files solely to pin.
        0x80 | (if directory { 0x20 } else { 1 })
            | match self {
                Self::Identity => 0,
                Self::Inspect => 0x20000,
                Self::Supply => 0x120000,
                Self::List => 1,
                Self::Maintain => 0x20000 | 0x40000,
            }
    }

    fn share(self) -> u32 {
        if matches!(self, Self::Maintain | Self::Supply) {
            1
        } else {
            3
        }
    }
}

pub(crate) struct Object {
    file: Arc<File>,
    parent: Option<(Arc<File>, String)>,
    pub(crate) binding: Binding,
    pub(crate) directory: bool,
    access: Access,
}

fn measure(file: &File, directory: bool) -> Result<Binding> {
    let handle = HANDLE(file.as_raw_handle());
    let mut info = BY_HANDLE_FILE_INFORMATION::default();
    let mut id = FILE_ID_INFO::default();
    unsafe {
        GetFileInformationByHandle(handle, &mut info)?;
        if GetFileType(handle) != FILE_TYPE_DISK
            || info.dwFileAttributes & 0x400 != 0
            || (info.dwFileAttributes & 0x10 != 0) != directory
            || (!directory && info.nNumberOfLinks != 1)
        {
            return Err("workspace_unsafe_object".into());
        }
        GetFileInformationByHandleEx(
            handle,
            FileIdInfo,
            ptr::from_mut(&mut id).cast(),
            size_of::<FILE_ID_INFO>() as u32,
        )?;
    }
    if id.FileId.Identifier == [0; 16] {
        return Err("workspace_invalid_binding".into());
    }
    Ok(Binding {
        volume: id.VolumeSerialNumber,
        file_id: id.FileId.Identifier,
    })
}

impl Object {
    fn new(file: File, directory: bool, access: Access) -> Result<Self> {
        Ok(Self {
            binding: measure(&file, directory)?,
            file: Arc::new(file),
            parent: None,
            directory,
            access,
        })
    }

    pub(crate) fn recheck(&self) -> Result<()> {
        if measure(&self.file, self.directory)? != self.binding {
            return Err("workspace_object_changed".into());
        }
        Ok(())
    }

    pub(crate) fn child(&self, name: &str, directory: bool, access: Access) -> Result<Self> {
        component(name)?;
        if !self.directory {
            return Err("workspace_unsafe_object".into());
        }
        let child = Self::open_at(&self.file, name, directory, access)?;
        if child.binding.volume != self.binding.volume {
            return Err("workspace_unsafe_object".into());
        }
        Ok(child)
    }

    fn open_at(parent: &Arc<File>, name: &str, directory: bool, access: Access) -> Result<Self> {
        let wide: Vec<u16> = OsStr::new(name).encode_wide().collect();
        let length = (wide.len() * 2) as u16;
        let text = UnicodeString {
            length,
            maximum_length: length,
            buffer: wide.as_ptr(),
        };
        let attributes = ObjectAttributes {
            length: size_of::<ObjectAttributes>() as u32,
            root: parent.as_raw_handle(),
            name: &text,
            flags: 0x1040, // OBJ_DONT_REPARSE | OBJ_CASE_INSENSITIVE
            security_descriptor: ptr::null_mut(),
            quality_of_service: ptr::null_mut(),
        };
        let mut raw = ptr::null_mut();
        let mut iosb = [0; 2];
        // Request the caller's existing object permissions. No backup intent,
        // ownership change or privilege adjustment belongs in this operation.
        nt(unsafe {
            NtOpenFile(
                &mut raw,
                access.rights(directory),
                &attributes,
                &mut iosb,
                access.share(),
                0x00200000 | if access == Access::Supply { 0x20 } else { 0 },
            )
        })?;
        if raw.is_null() {
            return Err("workspace_native_invalid_handle".into());
        }
        let mut child = Self::new(unsafe { File::from_raw_handle(raw) }, directory, access)?;
        child.parent = Some((Arc::clone(parent), name.to_owned()));
        Ok(child)
    }

    pub(crate) fn reopen(&self, access: Access) -> Result<Self> {
        let (parent, name) = self.parent.as_ref().ok_or("workspace_root_not_managed")?;
        let reopened = Self::open_at(parent, name, self.directory, access)?;
        if self.binding != reopened.binding {
            return Err("workspace_object_changed".into());
        }
        Ok(reopened)
    }

    pub(crate) fn descriptor(&self) -> Result<Descriptor> {
        // Allocate DWORD-aligned storage for the kernel's self-relative descriptor.
        let mut buffer = vec![0u32; 32 * 1024];
        let mut used = 0;
        nt(unsafe {
            NtQuerySecurityObject(
                self.file.as_raw_handle(),
                7,
                buffer.as_mut_ptr().cast(),
                (buffer.len() * 4) as u32,
                &mut used,
            )
        })?;
        if used as usize > buffer.len() * 4 {
            return Err("workspace_invalid_descriptor".into());
        }
        let raw = unsafe { std::slice::from_raw_parts(buffer.as_ptr().cast(), used as usize) };
        Ok(Descriptor::from_query(raw)?)
    }

    pub(crate) fn ticket(&self, host: &[u8]) -> Result<Vec<u8>> {
        if self.access != Access::Supply || self.directory {
            return Err("workspace_invalid_request".into());
        }
        self.recheck()?;
        self.descriptor()?.check_supplier(host)?;
        let mut bytes = Vec::new();
        use std::io::Read;
        self.file
            .as_ref()
            .take((super::protocol::MAX_TICKET + 1) as u64)
            .read_to_end(&mut bytes)
            .map_err(|e| Error::windows(e.raw_os_error().unwrap_or(31) as u32))?;
        if bytes.len() > super::protocol::MAX_TICKET {
            return Err("workspace_invalid_request".into());
        }
        self.recheck()?;
        Ok(bytes)
    }

    // Caller records a successful syscall before it verifies the new descriptor.
    pub(super) fn set_dacl(&self, expected: &Descriptor, next: &Descriptor) -> Result<()> {
        if self.access != Access::Maintain {
            return Err("workspace_maintenance_handle_required".into());
        }
        let bytes = next.acl_bytes()?;
        let mut aligned = vec![0u32; bytes.len().div_ceil(4)];
        let acl = aligned.as_mut_ptr().cast::<ACL>();
        let mut sd = SECURITY_DESCRIPTOR::default();
        let descriptor = PSECURITY_DESCRIPTOR(ptr::from_mut(&mut sd).cast());
        unsafe {
            ptr::copy_nonoverlapping(bytes.as_ptr(), acl.cast(), bytes.len());
            if !IsValidAcl(acl).as_bool() {
                return Err("workspace_invalid_acl".into());
            }
            InitializeSecurityDescriptor(descriptor, 1)?;
            SetSecurityDescriptorDacl(descriptor, true, Some(acl), expected.control & 8 != 0)?;
            SetSecurityDescriptorControl(
                descriptor,
                SECURITY_DESCRIPTOR_CONTROL(0x1500),
                SECURITY_DESCRIPTOR_CONTROL(next.update_control()),
            )?;
        }
        self.recheck()?;
        if self.descriptor()? != *expected {
            return Err("workspace_object_changed".into());
        }
        nt(unsafe { NtSetSecurityObject(self.file.as_raw_handle(), 4, descriptor.0) })
    }

    pub(crate) fn entries(
        &self,
        mut visit: impl FnMut(String, bool, Binding) -> Result<()>,
        mut check_time: impl FnMut() -> Result<()>,
    ) -> Result<()> {
        let listing = self.reopen(Access::List)?;
        let mut storage = vec![0u64; 8192];
        let mut class = FileIdExtdDirectoryRestartInfo;
        loop {
            check_time()?;
            let read = unsafe {
                GetFileInformationByHandleEx(
                    HANDLE(listing.file.as_raw_handle()),
                    class,
                    storage.as_mut_ptr().cast(),
                    (storage.len() * 8) as u32,
                )
            };
            if let Err(error) = read {
                if error.code().0 as u32 == 0x80070012 {
                    return Ok(());
                } // ERROR_NO_MORE_FILES
                return Err(error.into());
            }
            class = FileIdExtdDirectoryInfo;
            let mut raw = unsafe {
                std::slice::from_raw_parts(storage.as_ptr().cast::<u8>(), storage.len() * 8)
            };
            loop {
                let invalid = "workspace_directory_record_invalid";
                let header = raw.get(..88).ok_or(invalid)?;
                let field = |i: usize| u32::from_le_bytes(header[i..i + 4].try_into().unwrap());
                let offset = field(0) as usize;
                let size = field(60) as usize;
                let end = if offset == 0 { raw.len() } else { offset };
                let record = raw.get(..end).ok_or(invalid)?;
                if size == 0 || size % 2 != 0 || size > 510 {
                    return Err(invalid.into());
                }
                let name: Vec<u16> = record
                    .get(88..88 + size)
                    .ok_or(invalid)?
                    .chunks_exact(2)
                    .map(|v| u16::from_le_bytes([v[0], v[1]]))
                    .collect();
                let name = String::from_utf16(&name).map_err(|_| Error::from(invalid))?;
                if name != "." && name != ".." {
                    component(&name)?;
                    let file_id: [u8; 16] = header[72..88].try_into().unwrap();
                    if field(56) & 0x400 != 0 || file_id == [0; 16] {
                        return Err("workspace_unsafe_object".into());
                    }
                    visit(
                        name,
                        field(56) & 0x10 != 0,
                        Binding {
                            volume: self.binding.volume,
                            file_id,
                        },
                    )?;
                }
                if offset == 0 {
                    break;
                }
                raw = &raw[offset..];
            }
        }
    }
}

pub(crate) struct PinnedRoot {
    chain: Vec<Object>,
    pub(crate) session_key: Option<String>,
}

impl PinnedRoot {
    // The path is derived by the trusted caller. Reject device/UNC/relative
    // namespaces before opening a volume root and resolving single components.
    pub(crate) fn open(path: &Path) -> Result<Self> {
        let value = path.to_str().ok_or("workspace_unsafe_path")?;
        let bytes = value.as_bytes();
        if bytes.len() < 3 || !bytes[0].is_ascii_alphabetic() || &bytes[1..3] != b":\\" {
            return Err("workspace_not_local_path".into());
        }
        // Drive-letter syntax includes mapped network shares. Only removable,
        // fixed, or RAM disks are local writable drive classes.
        let drive = [bytes[0] as u16, b':' as u16, b'\\' as u16, 0];
        if !matches!(unsafe { GetDriveTypeW(PCWSTR(drive.as_ptr())) }, 2 | 3 | 6) {
            return Err("workspace_not_local_path".into());
        }
        let file = OpenOptions::new()
            .access_mode(Access::Identity.rights(true))
            .share_mode(3)
            .custom_flags((FILE_FLAG_BACKUP_SEMANTICS | FILE_FLAG_OPEN_REPARSE_POINT).0)
            .open(&value[..3])
            .map_err(|e| Error::windows(e.raw_os_error().unwrap_or(31) as u32))?;
        let mut chain = vec![Object::new(file, true, Access::Identity)?];
        if !value[3..].is_empty() {
            for name in value[3..].split('\\') {
                let child = chain.last().unwrap().child(name, true, Access::Identity)?;
                chain.push(child);
            }
        }
        let mut parts = value.rsplit('\\');
        let last = parts.next().unwrap_or("");
        let session_key = (parts.next() == Some("command-workspaces")
            && last.strip_prefix("session-").is_some_and(|key| {
                key.len() == 64
                    && key
                        .bytes()
                        .all(|c| c.is_ascii_digit() || (b'a'..=b'f').contains(&c))
            }))
        .then(|| last.to_owned());
        Ok(Self { chain, session_key })
    }

    pub(crate) fn root(&self) -> &Object {
        self.chain.last().expect("a volume root is always held")
    }
}
