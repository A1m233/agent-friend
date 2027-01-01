//! Local-only compaction. Every exported line is an independent v1 record.
use super::model::{ShellJournalRecord, ShellSnapshot, SHELL_DIAGNOSTICS_SCHEMA_VERSION};
use serde::{Deserialize, Serialize};
use sha2::{Digest, Sha256};

pub(super) const FULL_INTERVAL: usize = 32;

#[derive(Serialize, Deserialize)]
#[serde(rename_all = "camelCase", deny_unknown_fields)]
struct Reference {
    base_sequence: u64,
    base_digest: String,
    captured_at: String,
}

struct Base {
    session: String,
    sequence: u64,
    digest: String,
    snapshot: ShellSnapshot,
    count: usize,
}

impl Base {
    fn follows(&self, session: &str, sequence: u64) -> bool {
        self.session == session
            && self.count < FULL_INTERVAL
            && self.sequence.checked_add(self.count as u64) == Some(sequence)
    }
}

#[derive(Default)]
pub(super) struct Encoder {
    base: Option<Base>,
    saved_bytes: Option<usize>,
}

fn json(value: &impl Serialize) -> Result<Vec<u8>, String> {
    serde_json::to_vec(value).map_err(|error| format!("serialize shell diagnostics: {error}"))
}

impl Encoder {
    /// Advances the encoder. Reset it at a segment boundary or after a failed write.
    /// The second length includes the newline and is charged against the export budget.
    pub(super) fn encode(
        &mut self,
        record: &ShellJournalRecord,
    ) -> Result<(Vec<u8>, usize), String> {
        if let Some(base) = &mut self.base {
            // Ignore *only* the capture time. Derived equality includes any future fields.
            base.snapshot
                .captured_at
                .clone_from(&record.snapshot.captured_at);
            if base.follows(&record.process_session_id, record.sequence)
                && base.snapshot == record.snapshot
            {
                let reference = Reference {
                    base_sequence: base.sequence,
                    base_digest: base.digest.clone(),
                    captured_at: record.snapshot.captured_at.clone(),
                };
                // Both encodings contain the same escaped timestamp. Their size difference
                // is constant across the group, even as events and timestamps change.
                let saved = match self.saved_bytes {
                    Some(saved) => saved,
                    None => {
                        let saved = json(&record.snapshot)?
                            .len()
                            .saturating_sub(json(&reference)?.len());
                        self.saved_bytes = Some(saved);
                        saved
                    }
                };
                if saved > 0 {
                    let compact = ShellJournalRecord {
                        schema_version: record.schema_version,
                        sequence: record.sequence,
                        process_session_id: record.process_session_id.clone(),
                        recorded_at: record.recorded_at.clone(),
                        events: record.events.clone(),
                        truncated_event_count: record.truncated_event_count,
                        dropped_event_count: record.dropped_event_count,
                        snapshot: reference,
                    };
                    let mut bytes = json(&compact)?;
                    let expanded = bytes.len() + saved + 1;
                    seal(&mut bytes);
                    base.count += 1;
                    return Ok((bytes, expanded));
                }
            }
        }
        let mut bytes = json(record)?;
        let expanded = bytes.len() + 1;
        let digest = seal(&mut bytes);
        self.base = Some(Base {
            session: record.process_session_id.clone(),
            sequence: record.sequence,
            digest,
            snapshot: record.snapshot.clone(),
            count: 1,
        });
        self.saved_bytes = None;
        Ok((bytes, expanded))
    }
}

// A fixed prefix lets us verify the original serialized bytes without normalizing
// JSON or including the checksum in its own input. Legacy lines have no prefix.
const PREFIX: &[u8] = br#"{"localSha256":""#;

fn seal(bytes: &mut Vec<u8>) -> String {
    let digest = format!("{:x}", Sha256::digest(bytes.as_slice()));
    bytes.splice(1..1, format!("\"localSha256\":\"{digest}\",").bytes());
    bytes.push(b'\n');
    digest
}

#[derive(Deserialize)]
#[serde(untagged)]
enum Snapshot {
    Full(ShellSnapshot),
    Repeat(Reference),
}

fn decode(line: &[u8], base: &mut Option<Base>) -> Option<Vec<u8>> {
    let mut bytes = Vec::new();
    let digest = if let Some(tagged) = line.strip_prefix(PREFIX) {
        let expected = std::str::from_utf8(tagged.get(..64)?).ok()?;
        bytes.push(b'{');
        bytes.extend_from_slice(tagged[64..].strip_prefix(b"\",")?);
        if expected != format!("{:x}", Sha256::digest(&bytes)) {
            return None;
        }
        Some(expected)
    } else if line.iter().find(|b| !b.is_ascii_whitespace()) == Some(&b'{') {
        bytes.extend_from_slice(line);
        None
    } else {
        // Serde also accepts positional arrays for structs, but the public format
        // requires named fields and legacy producers always wrote objects.
        return None;
    };
    let row: ShellJournalRecord<Snapshot> = serde_json::from_slice(&bytes).ok()?;
    if row.schema_version != SHELL_DIAGNOSTICS_SCHEMA_VERSION || row.process_session_id.is_empty() {
        return None;
    }
    match row.snapshot {
        Snapshot::Full(snapshot) => {
            if snapshot.schema_version != SHELL_DIAGNOSTICS_SCHEMA_VERSION {
                return None;
            }
            // An old record is independently readable but cannot be a reference target.
            *base = digest.map(|value| Base {
                session: row.process_session_id,
                sequence: row.sequence,
                digest: value.to_owned(),
                snapshot,
                count: 1,
            });
        }
        Snapshot::Repeat(reference) => {
            digest?;
            let base = base.as_mut()?;
            if !base.follows(&row.process_session_id, row.sequence)
                || base.sequence != reference.base_sequence
                || base.digest != reference.base_digest
            {
                return None;
            }
            base.snapshot.captured_at = reference.captured_at;
            let full = ShellJournalRecord {
                schema_version: row.schema_version,
                sequence: row.sequence,
                process_session_id: row.process_session_id,
                recorded_at: row.recorded_at,
                events: row.events,
                truncated_event_count: row.truncated_event_count,
                dropped_event_count: row.dropped_event_count,
                snapshot: &base.snapshot,
            };
            bytes = serde_json::to_vec(&full).ok()?;
            base.count += 1;
        }
    }
    bytes.push(b'\n');
    Some(bytes)
}

/// Never carry a reference across files or gaps. Keep later standalone records
/// recoverable and report how many rows could not be faithfully exported.
pub(super) fn expand_segment(bytes: &[u8], limit: usize) -> (Vec<u8>, usize) {
    let mut output = Vec::with_capacity(bytes.len().min(limit));
    let mut rejected = 0;
    let mut base = None;
    for line in bytes.split_inclusive(|byte| *byte == b'\n') {
        let line = line.strip_suffix(b"\n").unwrap_or(line);
        if line.len() <= limit {
            if let Some(expanded) = decode(line, &mut base) {
                if expanded.len() <= limit - output.len() {
                    output.extend_from_slice(&expanded);
                    continue;
                }
            }
        }
        base = None;
        rejected += 1;
    }
    (output, rejected)
}

#[cfg(test)]
#[path = "codec_tests.rs"]
mod tests;
