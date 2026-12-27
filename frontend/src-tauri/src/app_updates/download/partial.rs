//! A single incomplete payload per installation. Only an authenticated
//! candidate can resume it. Neither file is an installation or network intent.
use super::{
    cache::{identity, io_error, open_read, open_regular, pin_cache},
    Candidate, INVALID,
};
use sha2::{Digest, Sha256};
use std::{
    fs::{self, File},
    io::{self, Read, Write},
    path::{Path, PathBuf},
};

const PAYLOAD: &str = "installer.part";
const BINDING: &str = "installer.part.id";

pub(super) fn path(dir: &Path) -> PathBuf {
    dir.join(PAYLOAD)
}

/// Only a hint to retry a failed manifest lookup after relaunch. Neither
/// the target nor the progress is trusted until the signed release is known.
pub fn has_partial(dir: &Path) -> bool {
    dir.exists()
        && pin_cache(dir, false).is_ok_and(|_pins| {
            exists(&path(dir)).unwrap_or(false) && exists(&dir.join(BINDING)).unwrap_or(false)
        })
}

// Include the exact signed bytes and file identity, never the redirect URL.
// This is a consistency check only. The completed file must still pass both
// the independent installer signature verification and SHA-256 comparison.
fn binding(file: &File, candidate: &Candidate) -> Result<[u8; 32], String> {
    let bytes = serde_json::to_vec(&(
        identity(file)?,
        &candidate.signed,
        &candidate.version,
        &candidate.build_id,
        &candidate.sha256,
        candidate.size,
    ))
    .map_err(|_| INVALID)?;
    Ok(Sha256::digest(bytes).into())
}

fn exists(path: &Path) -> Result<bool, String> {
    match fs::symlink_metadata(path) {
        Ok(_) => Ok(true),
        Err(e) if e.kind() == io::ErrorKind::NotFound => Ok(false),
        Err(e) => Err(io_error(e)),
    }
}

fn matching_size(dir: &Path, file: &File, candidate: &Candidate) -> Result<u64, String> {
    let length = file.metadata().map_err(io_error)?.len();
    let marker = dir.join(BINDING);
    if length == 0 || length > candidate.size || !exists(&marker)? {
        return Ok(0);
    }
    let mut marker = open_read(&marker)?;
    let mut stored = [0; 32];
    if marker.metadata().map_err(io_error)?.len() != stored.len() as u64 {
        return Ok(0);
    }
    marker.read_exact(&mut stored).map_err(io_error)?;
    Ok(if stored == binding(file, candidate)? {
        length
    } else {
        0
    })
}

/// Progress hint only. A full prefix may be awaiting verification after a crash.
pub fn partial_size(dir: &Path, candidate: &Candidate) -> Result<u64, String> {
    if !exists(dir)? {
        return Ok(0);
    }
    let _pins = pin_cache(dir, false)?;
    if !exists(&path(dir))? {
        return Ok(0);
    }
    matching_size(dir, &open_read(&path(dir))?, candidate)
}

pub fn forget_partial(dir: &Path) -> Result<(), String> {
    if !exists(dir)? {
        return Ok(());
    }
    let _pins = pin_cache(dir, false)?;
    for name in [PAYLOAD, BINDING] {
        let path = dir.join(name);
        if exists(&path)? {
            drop(open_read(&path)?);
            fs::remove_file(path).map_err(io_error)?;
        }
    }
    Ok(())
}

/// Caller holds directory pins and has authenticated the candidate. Keep this
/// same exclusive handle through the HTTP request, seek and all payload writes.
pub(super) fn open(dir: &Path, candidate: &Candidate) -> Result<(File, u64), String> {
    let payload = path(dir);
    if exists(&payload)? {
        // A cancelled attempt may still be finishing a read-only verification
        // on the blocking pool. Complete prefixes never need a write handle.
        let reader = open_read(&payload)?;
        if reader.metadata().map_err(io_error)?.len() == candidate.size
            && matching_size(dir, &reader, candidate)? == candidate.size
        {
            return Ok((reader, candidate.size));
        }
        drop(reader);
        let file = open_regular(&payload, true, false)?;
        let offset = matching_size(dir, &file, candidate)?;
        if offset > 0 {
            return Ok((file, offset));
        }
    }
    // Missing, stale or torn pair. Remove the old payload *before* publishing
    // a new binding so a crash never relabels old bytes for another candidate.
    forget_partial(dir)?;
    let file = open_regular(&payload, true, true)?;
    let mut marker = open_regular(&dir.join(BINDING), true, true)?;
    marker
        .write_all(&binding(&file, candidate)?)
        .map_err(io_error)?;
    marker.sync_all().map_err(io_error)?;
    Ok((file, 0))
}

pub(super) fn promote(dir: &Path, target: &Path) -> Result<(), String> {
    fs::rename(path(dir), target).map_err(io_error)?;
    fs::remove_file(dir.join(BINDING)).map_err(io_error)
}
