use super::codec::{expand_segment, Encoder};
use super::model::{ShellDiagnosticArtifact, ShellJournalRecord};
use fs4::fs_std::FileExt;
use std::{
    fs::{self, File, OpenOptions},
    io::{self, Read, Write},
    path::{Path, PathBuf},
    time::Duration,
};

const ACTIVE_FILE_NAME: &str = "events.jsonl";
const MAX_SEGMENT_BYTES: u64 = 2 * 1024 * 1024;
const MAX_FILES: usize = 4;
const MAX_AGE: Duration = Duration::from_secs(30 * 24 * 60 * 60);

#[derive(Clone, Copy)]
struct JournalLimits {
    max_segment_bytes: u64,
    max_files: usize,
    max_age: Duration,
}

impl Default for JournalLimits {
    fn default() -> Self {
        Self {
            max_segment_bytes: MAX_SEGMENT_BYTES,
            max_files: MAX_FILES,
            max_age: MAX_AGE,
        }
    }
}

pub(crate) struct ShellJournal {
    directory: PathBuf,
    limits: JournalLimits,
    active: Option<ActiveSegment>,
    _writer: File,
    #[cfg(test)]
    opens: usize,
}

struct ActiveSegment {
    file: File,
    physical: u64,
    expanded: u64,
    encoder: Encoder,
}

// Freeze bounded bytes at the export barrier. Expansion can then run off the
// writer thread without observing a later append or a recycled file name.
pub(super) struct FrozenJournal {
    segments: Vec<(String, Vec<u8>)>,
    failures: Vec<String>,
    limit: usize,
}

impl FrozenJournal {
    pub(super) fn expand(mut self) -> (Vec<ShellDiagnosticArtifact>, Vec<String>) {
        let mut artifacts = Vec::new();
        for (name, raw) in self.segments {
            let (bytes, gaps) = expand_segment(&raw, self.limit);
            if gaps > 0 {
                self.failures.push(format!(
                    "shell history incomplete in {name}: {gaps} invalid or unavailable records"
                ));
            }
            if !bytes.is_empty() {
                artifacts.push(ShellDiagnosticArtifact { name, bytes });
            }
        }
        (artifacts, self.failures)
    }
}

fn regular_segment(path: &Path) -> io::Result<bool> {
    match path.symlink_metadata() {
        Ok(meta) if meta.is_file() && !meta.file_type().is_symlink() => Ok(true),
        Ok(_) => Err(io::Error::other("not a regular journal file")),
        Err(error) if error.kind() == io::ErrorKind::NotFound => Ok(false),
        Err(error) => Err(error),
    }
}

fn read_segment(file: &File, limit: u64) -> io::Result<Vec<u8>> {
    let mut bytes = Vec::new();
    file.take(limit + 1).read_to_end(&mut bytes)?;
    Ok(bytes)
}

impl ShellJournal {
    pub(crate) fn open(directory: PathBuf) -> Result<Self, String> {
        Self::open_with_limits(directory, JournalLimits::default())
    }

    fn open_with_limits(directory: PathBuf, limits: JournalLimits) -> Result<Self, String> {
        fs::create_dir_all(&directory)
            .map_err(|error| format!("create shell diagnostics log directory failed: {error}"))?;
        // Persistent handles, rotation and snapshot bases must have one owner,
        // even when two runtime variants share a log root.
        let lock_path = directory.join("writer.lock");
        regular_segment(&lock_path).map_err(|e| format!("check shell writer lock: {e}"))?;
        let writer = OpenOptions::new()
            .create(true)
            .truncate(false)
            .read(true)
            .write(true)
            .open(lock_path)
            .map_err(|e| format!("open shell writer lock: {e}"))?;
        if !writer
            .try_lock_exclusive()
            .map_err(|e| format!("lock shell journal: {e}"))?
        {
            return Err("shell diagnostics journal has another writer".into());
        }
        let journal = Self {
            directory,
            limits,
            _writer: writer,
            active: None,
            #[cfg(test)]
            opens: 0,
        };
        journal.prune_expired()?;
        Ok(journal)
    }

    pub(crate) fn append(&mut self, record: &ShellJournalRecord) -> Result<(), String> {
        // Commit reference state only after a complete write. An error drops
        // the handle, the base snapshot and both byte counters together.
        let mut segment = match self.active.take() {
            Some(active) => active,
            None => self.open_segment()?,
        };
        let (mut bytes, mut full_len) = segment.encoder.encode(record)?;
        let limit = self.limits.max_segment_bytes;
        if full_len as u64 > limit || bytes.len() as u64 > limit {
            return Err("shell diagnostics record exceeds segment limit".into());
        }
        if segment.physical + bytes.len() as u64 > limit
            || segment.expanded + full_len as u64 > limit
        {
            drop(segment);
            // The new segment must start with a full snapshot.
            let mut encoder = Encoder::default();
            (bytes, full_len) = encoder.encode(record)?;
            if bytes.len() as u64 > limit || full_len as u64 > limit {
                return Err("shell diagnostics snapshot exceeds segment limit".into());
            }
            self.rotate()?;
            segment = self.open_segment()?;
            if segment.physical > 0 {
                return Err("shell diagnostics segment changed during rotation".into());
            }
            segment.encoder = encoder;
        }
        segment
            .file
            .write_all(&bytes)
            .and_then(|_| segment.file.flush())
            .map_err(|error| format!("write shell diagnostics journal failed: {error}"))?;
        segment.physical += bytes.len() as u64;
        segment.expanded += full_len as u64;
        self.active = Some(segment);
        Ok(())
    }

    fn open_segment(&mut self) -> Result<ActiveSegment, String> {
        let path = self.active_path();
        regular_segment(&path).map_err(|e| format!("check shell journal: {e}"))?;
        let file = OpenOptions::new()
            .create(true)
            .read(true)
            .append(true)
            .open(path)
            .map_err(|error| format!("open shell diagnostics journal failed: {error}"))?;
        #[cfg(test)]
        {
            self.opens += 1;
        }
        // Only on startup or reopen. Keep a torn tail separate from the next
        // good line. No previous writer's snapshot can become our base.
        let limit = self.limits.max_segment_bytes;
        let raw = read_segment(&file, limit).map_err(|e| format!("read shell journal: {e}"))?;
        let physical = raw.len() as u64;
        let expanded = if physical == 0 {
            0
        } else if physical >= limit || !raw.ends_with(b"\n") {
            limit
        } else {
            let (lines, gaps) = expand_segment(&raw, limit as usize);
            if gaps == 0 {
                lines.len() as u64
            } else {
                limit
            }
        };
        Ok(ActiveSegment {
            file,
            physical,
            expanded,
            encoder: Encoder::default(),
        })
    }

    pub(super) fn freeze(&self) -> FrozenJournal {
        let limit = self.limits.max_segment_bytes;
        let mut frozen = FrozenJournal {
            segments: Vec::new(),
            failures: Vec::new(),
            limit: limit as usize,
        };
        for path in self.paths_oldest_first() {
            let read = match regular_segment(&path) {
                Ok(false) => continue,
                Ok(true) => File::open(&path).and_then(|f| read_segment(&f, limit)),
                Err(e) => Err(e),
            };
            match read {
                Ok(mut bytes) => {
                    let index = frozen.segments.len() + 1;
                    let name = format!("diagnostics/windows-shell/events-{index:03}.jsonl");
                    if bytes.len() > frozen.limit {
                        frozen
                            .failures
                            .push(format!("shell history truncated at segment limit: {name}"));
                        bytes.truncate(frozen.limit);
                    }
                    frozen.segments.push((name, bytes));
                }
                Err(error) => frozen.failures.push(format!(
                    "read shell diagnostics journal segment {} failed: {error}",
                    path.file_name()
                        .and_then(|name| name.to_str())
                        .unwrap_or("<unknown>")
                )),
            }
        }
        frozen
    }

    fn rotate(&self) -> Result<(), String> {
        if self.limits.max_files <= 1 {
            let active = self.active_path();
            if active.exists() {
                fs::remove_file(active).map_err(|error| {
                    format!("replace shell diagnostics journal failed: {error}")
                })?;
            }
            return Ok(());
        }

        for index in (1..self.limits.max_files).rev() {
            let destination = self.segment_path(index);
            let source = if index == 1 {
                self.active_path()
            } else {
                self.segment_path(index - 1)
            };
            if regular_segment(&source).map_err(|e| format!("check rotation source: {e}"))? {
                regular_segment(&destination).map_err(|e| format!("check rotation target: {e}"))?;
                fs::rename(&source, &destination)
                    .map_err(|error| format!("rotate shell diagnostics journal failed: {error}"))?;
            }
        }
        Ok(())
    }

    fn prune_expired(&self) -> Result<(), String> {
        for path in self.paths_oldest_first() {
            let Ok(modified) = path.metadata().and_then(|metadata| metadata.modified()) else {
                continue;
            };
            let Ok(age) = modified.elapsed() else {
                continue;
            };
            if age > self.limits.max_age {
                fs::remove_file(&path).map_err(|error| {
                    format!("prune expired shell diagnostics journal failed: {error}")
                })?;
            }
        }
        Ok(())
    }

    fn paths_oldest_first(&self) -> Vec<PathBuf> {
        let mut paths = (1..self.limits.max_files)
            .rev()
            .map(|index| self.segment_path(index))
            .collect::<Vec<_>>();
        paths.push(self.active_path());
        paths
    }

    fn active_path(&self) -> PathBuf {
        self.directory.join(ACTIVE_FILE_NAME)
    }

    fn segment_path(&self, index: usize) -> PathBuf {
        self.directory.join(format!("{ACTIVE_FILE_NAME}.{index}"))
    }
}

#[cfg(test)]
#[path = "journal_tests.rs"]
mod tests;
