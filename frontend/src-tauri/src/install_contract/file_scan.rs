use super::{
    measurement::{capability_label, elapsed_ms, timed},
    safe_relative_path, PayloadFile, VerificationMetrics,
};
use sha2::{Digest, Sha256};
use std::{
    collections::HashSet,
    fs, io,
    io::Read,
    path::{Path, PathBuf},
    sync::atomic::{AtomicUsize, Ordering},
    thread,
    time::Instant,
};

const MAX_WORKERS: usize = 4;
const PARALLEL_THRESHOLD: usize = 32;

#[derive(Clone, Copy)]
pub(super) enum Scan<'a> {
    Serial(&'a dyn Fn() -> Result<(), String>),
    Startup(&'a (dyn Fn() -> Result<(), String> + Sync)),
}

impl Scan<'_> {
    pub(super) fn check(self) -> Result<(), String> {
        match self {
            Self::Serial(check) => check(),
            Self::Startup(check) => check(),
        }
    }
}

struct Entry<'a> {
    item: &'a PayloadFile,
    path: PathBuf,
}

pub(super) fn is_redirect(metadata: &fs::Metadata) -> bool {
    #[cfg(windows)]
    {
        use std::os::windows::fs::MetadataExt;
        metadata.file_attributes() & 0x400 != 0 // FILE_ATTRIBUTE_REPARSE_POINT
    }
    #[cfg(not(windows))]
    {
        metadata.file_type().is_symlink()
    }
}

// Check each distinct parent once. Only the actual manifest entries are opened for hashing.
fn checked_entries<'a>(
    root: &Path,
    files: &'a [PayloadFile],
    scan: Scan<'_>,
) -> Result<Vec<Entry<'a>>, String> {
    let mut directories = HashSet::new();
    let mut seen = HashSet::with_capacity(files.len());
    let mut entries = Vec::with_capacity(files.len());
    for item in files {
        scan.check()?;
        let relative = safe_relative_path(&item.path)?;
        let folded = relative.to_string_lossy().replace('\\', "/").to_lowercase();
        if !seen.insert(folded) {
            return Err(format!("install_integrity_duplicate_path: {}", item.path));
        }
        let mut parent = root.to_owned();
        if let Some(parts) = relative.parent() {
            for part in parts.iter() {
                parent.push(part);
                if !directories.contains(&parent) {
                    let metadata = fs::symlink_metadata(&parent).map_err(|error| {
                        format!(
                            "install_integrity_payload_file_missing: {}: {error}",
                            item.path
                        )
                    })?;
                    if is_redirect(&metadata) || !metadata.is_dir() {
                        return Err(format!("install_integrity_unsafe_path: {}", item.path));
                    }
                    directories.insert(parent.clone());
                }
            }
        }
        entries.push(Entry {
            item,
            path: root.join(relative),
        });
    }
    Ok(entries)
}

fn open_manifest_file(path: &Path) -> io::Result<fs::File> {
    let mut options = fs::OpenOptions::new();
    options.read(true);
    #[cfg(windows)]
    {
        use std::os::windows::fs::OpenOptionsExt;
        // Inspect the final component itself; query metadata and hash bytes on this handle.
        options.custom_flags(0x0020_0000); // FILE_FLAG_OPEN_REPARSE_POINT
    }
    #[cfg(unix)]
    {
        use std::os::unix::fs::OpenOptionsExt;
        options.custom_flags(libc::O_NOFOLLOW | libc::O_NONBLOCK);
    }
    options.open(path)
}

pub(super) fn read_control_file(path: &Path) -> io::Result<Vec<u8>> {
    let mut file = open_manifest_file(path)?;
    let metadata = file.metadata()?;
    if !metadata.is_file() || is_redirect(&metadata) {
        return Err(io::Error::new(
            io::ErrorKind::InvalidData,
            "invalid control file",
        ));
    }
    let mut bytes = Vec::new();
    file.read_to_end(&mut bytes)?;
    Ok(bytes)
}

fn verify_file(
    entry: &Entry<'_>,
    buffer: &mut [u8],
    metrics: &mut VerificationMetrics,
    check: &dyn Fn() -> Result<(), String>,
) -> Result<(), String> {
    let name = &entry.item.path;
    metrics.open_attempts += 1;
    let mut file =
        timed(&mut metrics.open_ms, || open_manifest_file(&entry.path)).map_err(|error| {
            if error.kind() == io::ErrorKind::NotFound {
                format!("install_integrity_payload_file_missing: {name}: {error}")
            } else {
                format!("install_integrity_file_unreadable: {name}: {error}")
            }
        })?;
    let answer = (|| {
        let metadata = timed(&mut metrics.metadata_ms, || file.metadata())
            .map_err(|error| format!("install_integrity_file_unreadable: {name}: {error}"))?;
        metrics.metadata_checked += 1;
        if is_redirect(&metadata) || !metadata.is_file() || metadata.len() != entry.item.size {
            return Err(format!("install_integrity_payload_hash_mismatch: {name}"));
        }
        let mut digest = Sha256::new();
        let mut read_bytes = 0_u64;
        loop {
            check()?;
            let count = timed(&mut metrics.read_ms, || file.read(buffer))
                .map_err(|error| format!("install_integrity_file_unreadable: {name}: {error}"))?;
            if count == 0 {
                break;
            }
            metrics.bytes_read += count as u64;
            read_bytes += count as u64;
            if read_bytes > entry.item.size {
                return Err(format!("install_integrity_payload_hash_mismatch: {name}"));
            }
            timed(&mut metrics.hash_ms, || digest.update(&buffer[..count]));
        }
        let actual = timed(&mut metrics.hash_ms, || format!("{:x}", digest.finalize()));
        if read_bytes != entry.item.size || actual != entry.item.sha256 {
            return Err(format!("install_integrity_payload_hash_mismatch: {name}"));
        }
        metrics.files_verified += 1;
        Ok(())
    })();
    timed(&mut metrics.close_ms, || drop(file));
    answer
}

fn verify_counted(
    entry: &Entry<'_>,
    buffer: &mut [u8],
    metrics: &mut VerificationMetrics,
    check: &dyn Fn() -> Result<(), String>,
) -> Result<(), String> {
    let bytes_before = metrics.bytes_read;
    let timed_before = metrics.file_operation_ms();
    let start = Instant::now();
    let answer = verify_file(entry, buffer, metrics, check);
    metrics.other_file_work_ms +=
        (elapsed_ms(start) - (metrics.file_operation_ms() - timed_before)).max(0.0);
    let counts = metrics
        .by_capability
        .entry(capability_label(&entry.item.capability))
        .or_default();
    counts.open_attempts += 1;
    counts.bytes_read += metrics.bytes_read - bytes_before;
    counts.files_verified += usize::from(answer.is_ok());
    answer
}

fn verify_parallel(
    entries: &[Entry<'_>],
    check: &(dyn Fn() -> Result<(), String> + Sync),
    workers: usize,
    metrics: &mut VerificationMetrics,
) -> Result<(), String> {
    let next = AtomicUsize::new(0);
    let first_failure = AtomicUsize::new(entries.len());
    let run = || {
        let mut local = VerificationMetrics::default();
        let mut buffer = vec![0_u8; 64 * 1024];
        loop {
            let index = next.fetch_add(1, Ordering::Relaxed);
            if index >= first_failure.load(Ordering::Relaxed) {
                return (local, None);
            }
            let check_active = || {
                if index > first_failure.load(Ordering::Relaxed) {
                    return Err("install_integrity_scan_stopped".into());
                }
                check()
            };
            if let Err(error) = check_active().and_then(|()| {
                verify_counted(&entries[index], &mut buffer, &mut local, &check_active)
            }) {
                first_failure.fetch_min(index, Ordering::Relaxed);
                return (local, Some((index, error)));
            }
        }
    };

    thread::scope(|scope| {
        // One lane is the caller. If the OS cannot create a worker, the remaining lanes finish.
        let mut handles = Vec::new();
        for _ in 1..workers {
            match thread::Builder::new().spawn_scoped(scope, run) {
                Ok(handle) => handles.push(handle),
                Err(_) => break,
            }
        }
        metrics.worker_count = handles.len() + 1;
        let (local, mut error) = run();
        metrics.merge_worker(local);
        for handle in handles {
            let (local, failure) = handle
                .join()
                .map_err(|_| "install_integrity_verifier_failed".to_string())?;
            metrics.merge_worker(local);
            if let Some(failure) = failure {
                if error.as_ref().map_or(true, |old| failure.0 < old.0) {
                    error = Some(failure);
                }
            }
        }
        error.map_or_else(|| check(), |(_, error)| Err(error))
    })
}

pub(super) fn verify_files(
    root: &Path,
    files: &[PayloadFile],
    metrics: &mut VerificationMetrics,
    scan: Scan<'_>,
) -> Result<(), String> {
    metrics.manifest_files = files.len();
    for file in files {
        metrics
            .by_capability
            .entry(capability_label(&file.capability))
            .or_default()
            .manifest_files += 1;
    }
    let entries = timed(&mut metrics.path_ms, || checked_entries(root, files, scan))?;
    let start = Instant::now();
    let answer = (|| {
        if let Scan::Startup(check) = scan {
            if entries.len() >= PARALLEL_THRESHOLD {
                let workers = thread::available_parallelism()
                    .map_or(1, |n| n.get())
                    .min(MAX_WORKERS);
                if workers > 1 {
                    return verify_parallel(&entries, check, workers, metrics);
                }
            }
        }
        metrics.worker_count = usize::from(!entries.is_empty());
        let mut buffer = vec![0_u8; 64 * 1024];
        for entry in &entries {
            scan.check()?;
            verify_counted(entry, &mut buffer, metrics, &|| scan.check())?;
        }
        scan.check()
    })();
    metrics.file_scan_wall_ms = elapsed_ms(start);
    answer
}
