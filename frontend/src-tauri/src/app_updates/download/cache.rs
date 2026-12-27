use super::{
    key, signature, Candidate, Installer, SignedManifest, INVALID, MANIFEST_LIMIT, PACKAGE,
    SIGNATURE, SIGNATURE_LIMIT,
};
use minisign_verify::PublicKey;
use sha2::{Digest, Sha256};
use std::fs::{self, File, OpenOptions};
use std::io::{self, Read, Write};
use std::path::{Path, PathBuf};

pub(super) const CACHE: &str = "update_cache_error";
pub(super) const SPACE: &str = "update_insufficient_space";
const READY: &str = "ready.json";
// The wrapper contains the signed JSON as an escaped JSON string.
const READY_LIMIT: u64 = (2 * MANIFEST_LIMIT + SIGNATURE_LIMIT + 64) as u64;

pub(super) fn io_error(error: io::Error) -> String {
    if matches!(error.raw_os_error(), Some(39 | 112)) && cfg!(windows) {
        SPACE.into()
    } else {
        CACHE.into()
    }
}

fn ordinary(metadata: &fs::Metadata) -> bool {
    #[cfg(windows)]
    {
        use std::os::windows::fs::MetadataExt;
        use windows::Win32::Storage::FileSystem::FILE_ATTRIBUTE_REPARSE_POINT;
        metadata.file_attributes() & FILE_ATTRIBUTE_REPARSE_POINT.0 == 0
    }
    #[cfg(not(windows))]
    {
        !metadata.file_type().is_symlink()
    }
}

/// On Windows, keep each ancestor from being renamed out from under an
/// otherwise verified pathname between verification and CreateProcess.
pub(super) fn pin_cache(dir: &Path, create: bool) -> Result<Vec<File>, String> {
    if !dir.is_absolute()
        || dir
            .components()
            .any(|c| c == std::path::Component::ParentDir)
    {
        return Err(CACHE.into());
    }
    #[cfg(windows)]
    let mut pins = vec![];
    #[cfg(not(windows))]
    let pins = vec![];
    let mut parts = dir.ancestors().collect::<Vec<_>>();
    parts.reverse();
    for part in parts.into_iter().skip(1) {
        if create && !part.try_exists().map_err(io_error)? {
            fs::create_dir(part).map_err(io_error)?;
        }
        #[cfg(windows)]
        let metadata = {
            use std::os::windows::fs::OpenOptionsExt;
            use windows::Win32::Storage::FileSystem::{
                FILE_FLAG_BACKUP_SEMANTICS, FILE_FLAG_OPEN_REPARSE_POINT, FILE_READ_ATTRIBUTES,
                FILE_SHARE_READ, FILE_SHARE_WRITE, FILE_TRAVERSE,
            };
            let pin = OpenOptions::new()
                .access_mode((FILE_READ_ATTRIBUTES | FILE_TRAVERSE).0)
                .share_mode((FILE_SHARE_READ | FILE_SHARE_WRITE).0)
                .custom_flags((FILE_FLAG_BACKUP_SEMANTICS | FILE_FLAG_OPEN_REPARSE_POINT).0)
                .open(part)
                .map_err(io_error)?;
            let metadata = pin.metadata().map_err(io_error)?;
            pins.push(pin);
            metadata
        };
        #[cfg(not(windows))]
        let metadata = fs::symlink_metadata(part).map_err(io_error)?;
        if !ordinary(&metadata) || !metadata.is_dir() {
            return Err(CACHE.into());
        }
    }
    Ok(pins)
}

/// Check the actual handle before any write. A link elsewhere on the same
/// volume could otherwise turn resuming an update into modifying another file.
#[cfg(windows)]
pub(super) fn identity(file: &File) -> Result<(u64, u64), String> {
    use std::os::windows::io::AsRawHandle;
    use windows::Win32::{
        Foundation::HANDLE,
        Storage::FileSystem::{
            GetFileInformationByHandle, GetFileType, BY_HANDLE_FILE_INFORMATION, FILE_TYPE_DISK,
        },
    };
    let handle = HANDLE(file.as_raw_handle());
    let mut info = BY_HANDLE_FILE_INFORMATION::default();
    // SAFETY: file owns this handle throughout both synchronous queries.
    unsafe {
        GetFileInformationByHandle(handle, &mut info).map_err(|_| CACHE)?;
        if GetFileType(handle) != FILE_TYPE_DISK || info.nNumberOfLinks != 1 {
            return Err(CACHE.into());
        }
    }
    Ok((
        u64::from(info.dwVolumeSerialNumber),
        (u64::from(info.nFileIndexHigh) << 32) | u64::from(info.nFileIndexLow),
    ))
}

#[cfg(unix)]
pub(super) fn identity(file: &File) -> Result<(u64, u64), String> {
    use std::os::unix::fs::MetadataExt;
    let metadata = file.metadata().map_err(io_error)?;
    if metadata.nlink() != 1 {
        return Err(CACHE.into());
    }
    Ok((metadata.dev(), metadata.ino()))
}

pub(super) fn open_regular(path: &Path, write: bool, create_new: bool) -> Result<File, String> {
    let mut options = OpenOptions::new();
    options.read(true).write(write).create_new(create_new);
    #[cfg(windows)]
    {
        use std::os::windows::fs::OpenOptionsExt;
        use windows::Win32::Storage::FileSystem::{FILE_FLAG_OPEN_REPARSE_POINT, FILE_SHARE_READ};
        options
            .share_mode(if write { 0 } else { FILE_SHARE_READ.0 })
            .custom_flags(FILE_FLAG_OPEN_REPARSE_POINT.0);
    }
    #[cfg(unix)]
    {
        use std::os::unix::fs::OpenOptionsExt;
        options.custom_flags(libc::O_NOFOLLOW | libc::O_NONBLOCK);
    }
    let file = options.open(path).map_err(io_error)?;
    let metadata = file.metadata().map_err(io_error)?;
    if !metadata.is_file() || !ordinary(&metadata) {
        return Err(CACHE.into());
    }
    identity(&file)?;
    Ok(file)
}

pub(super) fn open_read(path: &Path) -> Result<File, String> {
    open_regular(path, false, false)
}

fn read_manifest(dir: &Path) -> Result<SignedManifest, String> {
    let file = open_read(&dir.join(READY))?;
    let mut buffer = Vec::new();
    file.take(READY_LIMIT + 1)
        .read_to_end(&mut buffer)
        .map_err(io_error)?;
    if buffer.len() as u64 > READY_LIMIT {
        return Err(INVALID.into());
    }
    serde_json::from_slice(&buffer).map_err(|_| INVALID.into())
}

/// Only a readiness hint. The handoff always locks and authenticates the actual file.
pub fn cached(dir: &Path, current_version: &str) -> Result<Option<Candidate>, String> {
    if !dir.join(READY).try_exists().map_err(io_error)? {
        return Ok(None);
    }
    let _pins = pin_cache(dir, false)?;
    let manifest = read_manifest(dir)?;
    let key = key()?;
    let Some(candidate) = manifest.candidate(&key, current_version)? else {
        return Ok(None);
    };
    let file = open_read(&candidate.path(dir))?;
    if file.metadata().map_err(io_error)?.len() != candidate.size {
        return Err(PACKAGE.into());
    }
    Ok(Some(candidate))
}

/// A superseded release must no longer be a startup candidate, even if the
/// replacement cannot be downloaded. Reclaim only a payload we authenticated.
pub fn forget_ready(dir: &Path) -> Result<(), String> {
    if !dir.try_exists().map_err(io_error)? {
        return Ok(());
    }
    let _pins = pin_cache(dir, false)?;
    let marker = dir.join(READY);
    match fs::symlink_metadata(&marker) {
        Err(e) if e.kind() == io::ErrorKind::NotFound => return Ok(()),
        Err(e) => return Err(io_error(e)),
        Ok(meta) if !ordinary(&meta) || !meta.is_file() => return Err(CACHE.into()),
        Ok(_) => {}
    }
    let old = key().and_then(|key| read_manifest(dir)?.authenticate(&key));
    fs::remove_file(marker).map_err(io_error)?;
    if let Ok(old) = old {
        let _ = fs::remove_file(dir.join(format!("{}.exe", old.installer.sha256)));
    }
    Ok(())
}

pub(super) struct Temporary(pub(super) PathBuf);

impl Temporary {
    pub(super) fn create(dir: &Path) -> Result<(Self, File), String> {
        let path = dir.join(format!("{:032x}.part", rand::random::<u128>()));
        let file = OpenOptions::new()
            .write(true)
            .create_new(true)
            .open(&path)
            .map_err(io_error)?;
        Ok((Self(path), file))
    }

    pub(super) fn promote(self, destination: &Path) -> Result<(), String> {
        fs::rename(&self.0, destination).map_err(io_error)
    }
}

impl Drop for Temporary {
    fn drop(&mut self) {
        let _ = fs::remove_file(&self.0);
    }
}

impl Candidate {
    pub(super) fn path(&self, dir: &Path) -> PathBuf {
        dir.join(format!("{}.exe", self.sha256))
    }

    pub(super) fn commit(&self, dir: &Path, key: &PublicKey) -> Result<(), String> {
        // Delete only the exact, formerly signed payload after publishing the new one.
        let previous = read_manifest(dir)
            .ok()
            .and_then(|value| value.authenticate(key).ok());
        let (temp, mut file) = Temporary::create(dir)?;
        let bytes = serde_json::to_vec(&self.signed).map_err(|_| INVALID)?;
        file.write_all(&bytes).map_err(io_error)?;
        file.sync_all().map_err(io_error)?;
        drop(file);
        temp.promote(&dir.join(READY))?;
        if let Some(old) = previous {
            if old.installer.sha256 != self.sha256 {
                let _ = fs::remove_file(dir.join(format!("{}.exe", old.installer.sha256)));
            }
        }
        Ok(())
    }
}

/// Read once, feeding both independent checks. Never execute a path validated
/// on a different handle or unlock the installer during process handoff.
pub(super) fn verify_file(
    path: &Path,
    installer: &Installer,
    key: &PublicKey,
) -> Result<File, String> {
    let mut file = open_read(path)?;
    if file.metadata().map_err(io_error)?.len() != installer.size {
        return Err(PACKAGE.into());
    }
    let sig = signature(&installer.signature)?;
    let mut verifier = key.verify_stream(&sig).map_err(|_| SIGNATURE)?;
    let mut digest = Sha256::new();
    let mut buffer = vec![0_u8; 256 * 1024];
    let mut count = 0_u64;
    loop {
        let n = file.read(&mut buffer).map_err(io_error)?;
        if n == 0 {
            break;
        }
        count += n as u64;
        if count > installer.size {
            return Err(PACKAGE.into());
        }
        digest.update(&buffer[..n]);
        verifier.update(&buffer[..n]);
    }
    if count != installer.size || format!("{:x}", digest.finalize()) != installer.sha256 {
        return Err(PACKAGE.into());
    }
    verifier.finalize().map_err(|_| SIGNATURE)?;
    Ok(file)
}

#[cfg(any(windows, test))]
pub struct VerifiedInstaller {
    path: PathBuf,
    _file: File,
    _directories: Vec<File>,
}

#[cfg(any(windows, test))]
impl VerifiedInstaller {
    pub fn path(&self) -> &Path {
        &self.path
    }
}

#[cfg(windows)]
pub fn lock_installer(
    dir: &Path,
    version: &str,
    build_id: &str,
    sha256: &str,
) -> Result<VerifiedInstaller, String> {
    lock_with_key(dir, version, build_id, sha256, &key()?)
}

#[cfg(any(windows, test))]
pub(super) fn lock_with_key(
    dir: &Path,
    version: &str,
    build_id: &str,
    sha256: &str,
    key: &PublicKey,
) -> Result<VerifiedInstaller, String> {
    let directories = pin_cache(dir, false)?;
    let manifest = read_manifest(dir)?.authenticate(key)?;
    if !manifest.matches(version, build_id, sha256) {
        return Err(INVALID.into());
    }
    let path = dir.join(format!("{}.exe", manifest.installer.sha256));
    let file = verify_file(&path, &manifest.installer, key)?;
    Ok(VerifiedInstaller {
        path,
        _file: file,
        _directories: directories,
    })
}
