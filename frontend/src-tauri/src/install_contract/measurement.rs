use serde::Serialize;
use std::{collections::BTreeMap, time::Instant};

/// Absolute wall durations describe a verification; file operations are summed across workers.
/// Capability labels are bounded so diagnostics never serialize paths or manifest-provided text.
#[derive(Debug, Default, Serialize)]
#[serde(rename_all = "camelCase")]
pub struct VerificationMetrics {
    pub total_ms: f64,
    pub manifest_read_ms: f64,
    pub manifest_parse_ms: f64,
    pub manifest_hash_ms: f64,
    pub path_ms: f64,
    pub file_scan_wall_ms: f64,
    pub other_wall_ms: f64,
    pub worker_count: usize,
    pub open_attempts: usize,
    pub open_ms: f64,
    pub metadata_ms: f64,
    pub read_ms: f64,
    pub hash_ms: f64,
    pub close_ms: f64,
    pub other_file_work_ms: f64,
    pub manifest_files: usize,
    pub metadata_checked: usize,
    pub files_verified: usize,
    pub bytes_read: u64,
    pub by_capability: BTreeMap<&'static str, CapabilityMetrics>,
}

#[derive(Debug, Default, Serialize)]
#[serde(rename_all = "camelCase")]
pub struct CapabilityMetrics {
    pub manifest_files: usize,
    pub open_attempts: usize,
    pub files_verified: usize,
    pub bytes_read: u64,
}

pub(super) fn elapsed_ms(start: Instant) -> f64 {
    start.elapsed().as_secs_f64() * 1000.0
}

pub(super) fn timed<T>(counter: &mut f64, operation: impl FnOnce() -> T) -> T {
    let start = Instant::now();
    let result = operation();
    *counter += elapsed_ms(start);
    result
}

pub(super) fn capability_label(value: &str) -> &'static str {
    match value {
        "identity" => "identity",
        "runtime-managed-execution-python" => "runtime-managed-execution-python",
        "runtime-python" => "runtime-python",
        "runtime-support" => "runtime-support",
        "avatar-seed" => "avatar-seed",
        "runtime-vendor" => "runtime-vendor",
        "runtime-connectors" => "runtime-connectors",
        "runtime-models" => "runtime-models",
        _ => "other",
    }
}

impl VerificationMetrics {
    pub(super) fn finish(&mut self, start: Instant) {
        self.total_ms = elapsed_ms(start);
        self.other_wall_ms = (self.total_ms
            - self.manifest_read_ms
            - self.manifest_parse_ms
            - self.manifest_hash_ms
            - self.path_ms
            - self.file_scan_wall_ms)
            .max(0.0);
    }

    pub(super) fn file_operation_ms(&self) -> f64 {
        self.open_ms + self.metadata_ms + self.read_ms + self.hash_ms + self.close_ms
    }

    pub(super) fn merge_worker(&mut self, worker: Self) {
        self.open_attempts += worker.open_attempts;
        self.metadata_checked += worker.metadata_checked;
        self.files_verified += worker.files_verified;
        self.bytes_read += worker.bytes_read;
        self.open_ms += worker.open_ms;
        self.metadata_ms += worker.metadata_ms;
        self.read_ms += worker.read_ms;
        self.hash_ms += worker.hash_ms;
        self.close_ms += worker.close_ms;
        self.other_file_work_ms += worker.other_file_work_ms;
        for (label, counts) in worker.by_capability {
            let totals = self.by_capability.entry(label).or_default();
            totals.open_attempts += counts.open_attempts;
            totals.files_verified += counts.files_verified;
            totals.bytes_read += counts.bytes_read;
        }
    }
}
