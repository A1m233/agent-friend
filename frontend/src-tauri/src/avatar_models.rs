use notify_debouncer_full::{
    new_debouncer,
    notify::{RecommendedWatcher, RecursiveMode, Watcher},
    DebounceEventResult, Debouncer, FileIdMap,
};
use rand::RngCore;
use serde::{Deserialize, Serialize};
use sha2::{Digest, Sha256};
use std::{
    collections::BTreeMap,
    fs,
    io::{Read, Write},
    path::{Component, Path, PathBuf},
    sync::{
        atomic::{AtomicBool, Ordering},
        Arc, Mutex, OnceLock, RwLock, Weak,
    },
    time::Duration,
};
use tauri::{path::BaseDirectory, AppHandle, Emitter, Manager, State};
use tauri_plugin_opener::OpenerExt;

use crate::{paths, runtime_services::RuntimeServiceSupervisor};

const BUILTIN_MANIFEST_SCHEMA_VERSION: u32 = 1;
const BUILTIN_BUNDLE_VERSION: &str = "040-2026-06-30";
const RESOURCE_SEED_ROOT: &str = "avatar-seed";
const LIVE2D_HIYORI_ID: &str = "builtin:live2d:hiyori";

type SeedDigest = (&'static str, u64, &'static str);
const BUILTIN_DIGESTS: &[SeedDigest] =
    include!(concat!(env!("OUT_DIR"), "/avatar-seed-digests.rs"));

const ARK_SPINE_SLUGS: &[&str] = &[
    "002_amiya",
    "4202_haruka",
    "140_whitew",
    "103_angel",
    "358_lisa",
    "102_texas",
    "263_skadi",
    "003_kalts",
    "1035_wisdel",
    "4133_logos",
    "2027_wang",
    "2025_shu",
    "4179_monstr",
    "010_chen",
];

#[derive(Debug, Deserialize, Serialize, PartialEq, Eq)]
#[serde(rename_all = "camelCase")]
struct BuiltinManifest {
    schema_version: u32,
    bundle_version: String,
    files: BTreeMap<String, u64>,
}

#[derive(Serialize)]
#[serde(rename_all = "camelCase")]
pub struct InstalledAvatarModelResources {
    id: String,
    backend: String,
    resources: serde_json::Value,
    available: bool,
    error: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    name: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    content_revision: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    default_animation: Option<String>,
}

fn builtin_dir() -> PathBuf {
    paths::builtin_avatar_models_dir()
}

fn is_redirect(metadata: &fs::Metadata) -> bool {
    #[cfg(windows)]
    {
        use std::os::windows::fs::MetadataExt;
        const REPARSE_POINT: u32 = 0x400;
        metadata.file_attributes() & REPARSE_POINT != 0
    }
    #[cfg(not(windows))]
    {
        metadata.file_type().is_symlink()
    }
}

/// Inspect every component below the user data root before touching the leaf. Only the
/// repair path may create directories, and replaces files rather than writing through links.
fn local_file(data: &Path, relative: &Path, repair: bool) -> Result<PathBuf, String> {
    let data_metadata = fs::symlink_metadata(data)
        .map_err(|error| format!("read avatar data directory {data:?}: {error}"))?;
    if is_redirect(&data_metadata) || !data_metadata.is_dir() {
        return Err(format!("unexpected avatar data directory: {data:?}"));
    }
    let mut path = data.to_owned();
    let mut parts = relative.components().peekable();
    while let Some(part) = parts.next() {
        let Component::Normal(name) = part else {
            return Err("invalid avatar resource path".into());
        };
        path.push(name);
        let directory = parts.peek().is_some();
        match fs::symlink_metadata(&path) {
            Ok(metadata)
                if !is_redirect(&metadata)
                    && (if directory {
                        metadata.is_dir()
                    } else {
                        metadata.is_file()
                    }) => {}
            Ok(_) => return Err(format!("unexpected avatar resource type: {path:?}")),
            Err(error) if repair && error.kind() == std::io::ErrorKind::NotFound => {
                if directory {
                    fs::create_dir(&path)
                        .map_err(|e| format!("create avatar directory {path:?}: {e}"))?;
                }
            }
            Err(error) => return Err(format!("read avatar resource {path:?}: {error}")),
        }
    }
    Ok(path)
}

fn builtin_file(data: &Path, rel: &str, repair: bool) -> Result<PathBuf, String> {
    local_file(
        data,
        &Path::new(paths::AVATAR_MODELS_DIR)
            .join("builtin")
            .join(rel),
        repair,
    )
}

fn read_sized_file(path: &Path, size: u64) -> Option<Vec<u8>> {
    let file = fs::File::open(path).ok()?;
    if file.metadata().ok()?.len() != size {
        return None;
    }
    let mut bytes = Vec::with_capacity(size as usize);
    file.take(size + 1).read_to_end(&mut bytes).ok()?;
    (bytes.len() as u64 == size).then_some(bytes)
}

fn builtin_copy_matches(data: &Path, digests: &[SeedDigest]) -> bool {
    let Ok(manifest_path) = builtin_file(data, "manifest.json", false) else {
        return false;
    };
    let Some(manifest) = fs::File::open(manifest_path).ok().and_then(|file| {
        // A bounded receipt for product-owned assets. No paths from it are opened.
        if file.metadata().ok()?.len() > 128 * 1024 {
            return None;
        }
        serde_json::from_reader::<_, BuiltinManifest>(file.take(128 * 1024)).ok()
    }) else {
        return false;
    };
    manifest.schema_version == BUILTIN_MANIFEST_SCHEMA_VERSION
        && manifest.bundle_version == BUILTIN_BUNDLE_VERSION
        && !digests.is_empty()
        && manifest.files.len() == digests.len()
        && digests.iter().all(|&(relative, size, hash)| {
            manifest.files.get(relative) == Some(&size)
                && builtin_file(data, relative, false)
                    .ok()
                    .and_then(|path| read_sized_file(&path, size))
                    .is_some_and(|bytes| format!("{:x}", Sha256::digest(&bytes)) == hash)
        })
}

fn replace_builtin_file(target: &Path, bytes: &[u8]) -> Result<(), String> {
    let temporary = target.with_extension(format!("{}.partial", rand::random::<u64>()));
    let mut file = fs::OpenOptions::new()
        .write(true)
        .create_new(true)
        .open(&temporary)
        .map_err(|error| format!("create avatar resource {temporary:?}: {error}"))?;
    let result = file.write_all(bytes);
    drop(file);
    let result = result.and_then(|_| fs::rename(&temporary, target));
    if let Err(error) = result {
        let _ = fs::remove_file(temporary);
        return Err(format!("install avatar resource {target:?}: {error}"));
    }
    Ok(())
}

fn install_verified_seeds(
    data: &Path,
    live2d: &Path,
    spine: &Path,
    digests: &[SeedDigest],
) -> Result<(), String> {
    fs::create_dir_all(data).map_err(|error| format!("create avatar data directory: {error}"))?;
    let mut files = BTreeMap::new();
    for &(relative, size, hash) in digests {
        let source = if let Some(rest) = relative.strip_prefix("live2d/hiyori/") {
            live2d.join(rest)
        } else if let Some(rest) = relative.strip_prefix("spine/ark-models/") {
            spine.join(rest)
        } else {
            return Err("unknown builtin avatar seed".into());
        };
        let bytes = read_sized_file(&source, size)
            .filter(|bytes| format!("{:x}", Sha256::digest(bytes)) == hash)
            .ok_or_else(|| format!("avatar seed digest mismatch: {relative}"))?;
        let target = builtin_file(data, relative, true)?;
        replace_builtin_file(&target, &bytes)?;
        files.insert(relative.to_owned(), size);
    }
    let manifest = BuiltinManifest {
        schema_version: BUILTIN_MANIFEST_SCHEMA_VERSION,
        bundle_version: BUILTIN_BUNDLE_VERSION.into(),
        files,
    };
    let manifest_bytes = serde_json::to_vec_pretty(&manifest).map_err(|error| error.to_string())?;
    replace_builtin_file(&builtin_file(data, "manifest.json", true)?, &manifest_bytes)
}

fn dev_public_dir(relative: &str) -> PathBuf {
    PathBuf::from(env!("CARGO_MANIFEST_DIR"))
        .join("..")
        .join("public")
        .join(relative)
}

fn resolve_seed_dir(
    app: &tauri::AppHandle,
    payload_root: Option<&Path>,
    resource_rel: &str,
    dev_public_rel: &str,
) -> PathBuf {
    if let Some(root) = payload_root {
        return root.join(RESOURCE_SEED_ROOT).join(resource_rel);
    }
    let resource = app
        .path()
        .resolve(
            format!("{RESOURCE_SEED_ROOT}/{resource_rel}"),
            BaseDirectory::Resource,
        )
        .ok();
    if let Some(path) = resource {
        if path.is_dir() {
            return path;
        }
    }
    dev_public_dir(dev_public_rel)
}

fn path_string(path: PathBuf) -> String {
    path.to_string_lossy().to_string()
}

fn live2d_resources(builtin: &Path) -> InstalledAvatarModelResources {
    let model3 = builtin
        .join("live2d")
        .join("hiyori")
        .join("Hiyori.model3.json");
    let available = model3.is_file();
    InstalledAvatarModelResources {
        id: LIVE2D_HIYORI_ID.to_string(),
        backend: "live2d".to_string(),
        resources: serde_json::json!({
            "model3Path": path_string(model3),
        }),
        available,
        error: (!available).then(|| "missing Hiyori.model3.json".to_string()),
        name: None,
        content_revision: None,
        default_animation: None,
    }
}

fn spine_resources(builtin: &Path, slug: &str) -> InstalledAvatarModelResources {
    let dir = builtin.join("spine").join("ark-models").join(slug);
    let base = format!("build_char_{slug}");
    let skeleton = dir.join(format!("{base}.skel"));
    let atlas = dir.join(format!("{base}.atlas"));
    let texture = dir.join(format!("{base}.png"));
    let missing = [
        (&skeleton, "skeleton"),
        (&atlas, "atlas"),
        (&texture, "texture"),
    ]
    .iter()
    .filter_map(|(path, label)| (!path.is_file()).then_some(*label))
    .collect::<Vec<_>>();
    let available = missing.is_empty();
    InstalledAvatarModelResources {
        id: format!("builtin:spine:ark-models:{slug}"),
        backend: "spine".to_string(),
        resources: serde_json::json!({
            "skeletonPath": path_string(skeleton),
            "atlasPath": path_string(atlas),
            "texturePaths": [path_string(texture)],
        }),
        available,
        error: (!available).then(|| format!("missing {}", missing.join(", "))),
        name: None,
        content_revision: None,
        default_animation: None,
    }
}

const SIDECAR_FILE: &str = "agent-friend.model.json";
const USER_CATALOG_SCHEMA_VERSION: u32 = 1;
const EVENT_SCAN_UPDATED: &str = "avatar-models://scan-updated";
const EVENT_CATALOG_CHANGED: &str = "avatar-models://catalog-changed";

#[derive(Clone, Debug, Deserialize, Serialize)]
#[serde(rename_all = "camelCase")]
struct UserModelSidecar {
    schema_version: u32,
    id: String,
    name: String,
}

#[derive(Clone, Debug, Deserialize, Serialize)]
#[serde(rename_all = "camelCase")]
pub struct UserSpineCandidate {
    id: String,
    name: String,
    model_dir: String,
    skeleton_path: String,
    atlas_path: String,
    texture_paths: Vec<String>,
    content_revision: String,
    runtime_version: String,
}

#[derive(Clone, Debug, Deserialize, Serialize)]
#[serde(rename_all = "camelCase")]
pub struct UserModelDiagnostic {
    model_dir: String,
    code: String,
    message: String,
}

#[derive(Clone, Debug, Default, Deserialize, Serialize)]
#[serde(rename_all = "camelCase")]
pub struct UserModelScanSnapshot {
    candidates: Vec<UserSpineCandidate>,
    diagnostics: Vec<UserModelDiagnostic>,
}

#[derive(Clone, Debug, Deserialize, Serialize)]
#[serde(rename_all = "camelCase")]
struct ValidatedUserModel {
    #[serde(flatten)]
    candidate: UserSpineCandidate,
    default_animation: String,
}

#[derive(Clone, Debug, Deserialize, Serialize)]
#[serde(rename_all = "camelCase")]
struct UserCatalogFile {
    schema_version: u32,
    models: Vec<ValidatedUserModel>,
}

#[derive(Default)]
struct UserModelState {
    scan: UserModelScanSnapshot,
    validated: BTreeMap<String, ValidatedUserModel>,
}

type UserModelDebouncer = Debouncer<RecommendedWatcher, FileIdMap>;

#[derive(Default)]
struct BuiltinCopy {
    // Only provisioning can use this observation. Each new batch of catalog callers
    // verifies the editable user copy; concurrent webviews share the in-flight read.
    last_check: Mutex<Option<bool>>,
    reading: Mutex<Weak<OnceLock<bool>>>,
}

impl BuiltinCopy {
    fn batch(&self) -> Arc<OnceLock<bool>> {
        let mut reading = self.reading.lock().expect("avatar copy read lock");
        if let Some(batch) = reading.upgrade() {
            return batch;
        }
        let batch = Arc::new(OnceLock::new());
        *reading = Arc::downgrade(&batch);
        batch
    }

    fn read(&self, batch: &OnceLock<bool>, check: impl FnOnce() -> bool) -> bool {
        *batch.get_or_init(|| {
            let mut last = self.last_check.lock().expect("avatar copy check lock");
            let available = check();
            *last = Some(available);
            available
        })
    }

    fn prepare(
        &self,
        check: impl FnOnce() -> bool,
        install: impl FnOnce() -> Result<(), String>,
    ) -> Result<bool, String> {
        let observed = *self.last_check.lock().expect("avatar copy check lock");
        if observed.unwrap_or_else(|| self.read(&self.batch(), check)) {
            return Ok(false);
        }
        let mut last = self.last_check.lock().expect("avatar copy check lock");
        if *last == Some(true) {
            return Ok(false);
        }
        install()?;
        *last = Some(true);
        Ok(true)
    }
}

pub struct AvatarModelManager {
    builtin_copy: BuiltinCopy,
    restored_catalog: OnceLock<()>,
    needs_refresh: AtomicBool,
    state: RwLock<UserModelState>,
    debouncer: Mutex<Option<UserModelDebouncer>>,
    scanning: AtomicBool,
    dirty_again: AtomicBool,
}

impl AvatarModelManager {
    pub fn new() -> Self {
        Self {
            builtin_copy: BuiltinCopy::default(),
            restored_catalog: OnceLock::new(),
            needs_refresh: AtomicBool::new(false),
            state: RwLock::new(UserModelState::default()),
            debouncer: Mutex::new(None),
            scanning: AtomicBool::new(false),
            dirty_again: AtomicBool::new(false),
        }
    }

    fn restore_catalog(&self) {
        self.restored_catalog.get_or_init(|| {
            if let Some(catalog) = read_user_catalog() {
                self.state.write().expect("avatar state lock").validated = catalog
                    .models
                    .into_iter()
                    .map(|model| (model.candidate.id.clone(), model))
                    .collect();
            }
        });
    }

    pub(crate) async fn prepare(
        self: &Arc<Self>,
        app: AppHandle,
        supervisor: &RuntimeServiceSupervisor,
    ) -> Result<(), String> {
        let permit = crate::maintenance::admit()?;
        let manager = self.clone();
        supervisor
            .with_avatar_seeds(move |root| {
                let _permit = permit;
                let data = paths::user_data_dir();
                let repaired = manager.builtin_copy.prepare(
                    || builtin_copy_matches(&data, BUILTIN_DIGESTS),
                    || {
                        install_verified_seeds(
                            &data,
                            &resolve_seed_dir(&app, root, "live2d/hiyori", "live2d-models/hiyori"),
                            &resolve_seed_dir(
                                &app,
                                root,
                                "spine/ark-models",
                                "spine-models/ark-models",
                            ),
                            BUILTIN_DIGESTS,
                        )
                    },
                )?;
                manager.restore_catalog();
                manager.start(app.clone())?;
                let retry = manager.needs_refresh.swap(false, Ordering::AcqRel);
                if repaired || retry {
                    let _ = app.emit(EVENT_CATALOG_CHANGED, ());
                }
                Ok(())
            })
            .await
    }

    fn start(self: &Arc<Self>, app: AppHandle) -> Result<(), String> {
        let mut watcher = self
            .debouncer
            .lock()
            .map_err(|_| "avatar model watcher lock poisoned".to_string())?;
        if watcher.is_some() {
            return Ok(());
        }
        ensure_user_model_root()?;
        self.request_scan(app.clone());
        let manager = Arc::clone(self);
        let callback_app = app.clone();
        let mut debouncer = new_debouncer(
            Duration::from_millis(700),
            None,
            move |result: DebounceEventResult| match result {
                Ok(_) => manager.request_scan(callback_app.clone()),
                Err(errors) => {
                    log::warn!("avatar models: watcher errors: {errors:?}");
                    manager.request_scan(callback_app.clone());
                }
            },
        )
        .map_err(|error| format!("create user model watcher failed: {error}"))?;
        let root = paths::user_spine38_avatar_models_dir();
        let watch_root = root
            .parent()
            .ok_or("user model directory has no parent")?
            .to_path_buf();
        debouncer
            .watcher()
            .watch(&watch_root, RecursiveMode::Recursive)
            .map_err(|error| format!("watch {watch_root:?} failed: {error}"))?;
        debouncer
            .cache()
            .add_root(&watch_root, RecursiveMode::Recursive);
        *watcher = Some(debouncer);
        Ok(())
    }

    fn request_scan(self: &Arc<Self>, app: AppHandle) {
        if self.scanning.swap(true, Ordering::AcqRel) {
            self.dirty_again.store(true, Ordering::Release);
            return;
        }
        let manager = Arc::clone(self);
        let supervisor = app.state::<Arc<RuntimeServiceSupervisor>>().inner().clone();
        tauri::async_runtime::spawn(async move {
            loop {
                manager.dirty_again.store(false, Ordering::Release);
                let scanning = manager.clone();
                // The watcher can fire while migration rotates directories.
                // Hold admission through the blocking sidecar/catalog writes.
                let result = match crate::maintenance::admit() {
                    Ok(permit) => {
                        supervisor
                            .with_avatar_data(move || {
                                let _permit = permit;
                                scanning.restore_catalog();
                                scan_user_models(&scanning.state)
                            })
                            .await
                    }
                    Err(error) => Err(error),
                };
                match result {
                    Ok((snapshot, catalog_changed)) => {
                        let _ = app.emit(EVENT_SCAN_UPDATED, &snapshot);
                        if catalog_changed {
                            let _ = app.emit(EVENT_CATALOG_CHANGED, serde_json::json!({}));
                        }
                    }
                    Err(error) => log::error!("avatar models: user scan failed: {error}"),
                }
                if !manager.dirty_again.swap(false, Ordering::AcqRel) {
                    manager.scanning.store(false, Ordering::Release);
                    if manager.dirty_again.swap(false, Ordering::AcqRel)
                        && !manager.scanning.swap(true, Ordering::AcqRel)
                    {
                        continue;
                    }
                    break;
                }
            }
        });
    }
}

fn ensure_user_model_root() -> Result<PathBuf, String> {
    let root = paths::user_spine38_avatar_models_dir();
    fs::create_dir_all(&root)
        .map_err(|error| format!("create user model directory {root:?} failed: {error}"))?;
    Ok(root)
}

fn read_user_catalog() -> Option<UserCatalogFile> {
    let relative = Path::new(paths::AVATAR_MODELS_DIR).join(paths::AVATAR_MODEL_CATALOG_FILE);
    let path = local_file(&paths::user_data_dir(), &relative, false).ok()?;
    let raw = fs::read_to_string(path).ok()?;
    serde_json::from_str::<UserCatalogFile>(&raw)
        .ok()
        .filter(|catalog| catalog.schema_version == USER_CATALOG_SCHEMA_VERSION)
}

fn write_user_catalog(state: &UserModelState) -> Result<(), String> {
    let path = paths::avatar_model_catalog_path();
    let catalog = UserCatalogFile {
        schema_version: USER_CATALOG_SCHEMA_VERSION,
        models: state.validated.values().cloned().collect(),
    };
    let raw = serde_json::to_string_pretty(&catalog)
        .map_err(|error| format!("serialize user model catalog failed: {error}"))?;
    let temporary = path.with_extension("json.tmp");
    if let Some(parent) = path.parent() {
        fs::create_dir_all(parent)
            .map_err(|error| format!("create catalog parent {parent:?} failed: {error}"))?;
    }
    fs::write(&temporary, raw)
        .map_err(|error| format!("write catalog temporary file failed: {error}"))?;
    match fs::rename(&temporary, &path) {
        Ok(()) => Ok(()),
        Err(first_error) if path.exists() => {
            fs::remove_file(&path)
                .map_err(|error| format!("remove old catalog {path:?} failed: {error}"))?;
            fs::rename(&temporary, &path).map_err(|error| {
                format!("replace catalog {path:?} failed after {first_error}: {error}")
            })
        }
        Err(error) => Err(format!("replace catalog {path:?} failed: {error}")),
    }
}

fn random_user_model_id() -> String {
    let mut bytes = [0_u8; 16];
    rand::thread_rng().fill_bytes(&mut bytes);
    format!(
        "user:spine38:{}",
        bytes
            .iter()
            .map(|byte| format!("{byte:02x}"))
            .collect::<String>()
    )
}

fn collect_model_files(dir: &Path, out: &mut Vec<PathBuf>) -> Result<(), String> {
    for entry in fs::read_dir(dir).map_err(|error| format!("read {dir:?} failed: {error}"))? {
        let entry = entry.map_err(|error| format!("read entry in {dir:?} failed: {error}"))?;
        let path = entry.path();
        let metadata = entry
            .metadata()
            .map_err(|error| format!("read metadata {path:?} failed: {error}"))?;
        if metadata.is_dir() {
            collect_model_files(&path, out)?;
        } else if metadata.is_file()
            && path.file_name().and_then(|name| name.to_str()) != Some(SIDECAR_FILE)
        {
            out.push(path);
        }
    }
    Ok(())
}

fn read_binary_string(bytes: &[u8], offset: &mut usize) -> Result<String, String> {
    let mut value = 0_u32;
    for shift in (0..35).step_by(7) {
        let byte = *bytes.get(*offset).ok_or("truncated Spine binary header")?;
        *offset += 1;
        value |= u32::from(byte & 0x7f) << shift;
        if byte & 0x80 == 0 {
            if value <= 1 {
                return Ok(String::new());
            }
            let length = (value - 1) as usize;
            let end = offset
                .checked_add(length)
                .ok_or("invalid Spine string length")?;
            let raw = bytes
                .get(*offset..end)
                .ok_or("truncated Spine version string")?;
            *offset = end;
            return std::str::from_utf8(raw)
                .map(str::to_owned)
                .map_err(|error| format!("invalid Spine header utf-8: {error}"));
        }
    }
    Err("invalid Spine binary varint".to_string())
}

fn read_spine_version(path: &Path) -> Result<String, String> {
    let bytes =
        fs::read(path).map_err(|error| format!("read skeleton {path:?} failed: {error}"))?;
    let mut offset = 0;
    let _hash = read_binary_string(&bytes, &mut offset)?;
    read_binary_string(&bytes, &mut offset)
}

fn atlas_texture_pages(path: &Path) -> Result<Vec<String>, String> {
    let raw =
        fs::read_to_string(path).map_err(|error| format!("read atlas {path:?} failed: {error}"))?;
    let lines = raw.lines().map(str::trim).collect::<Vec<_>>();
    let mut pages = Vec::new();
    for pair in lines.windows(2) {
        if !pair[0].is_empty() && !pair[0].contains(':') && pair[1].starts_with("size:") {
            pages.push(pair[0].to_string());
        }
    }
    if pages.is_empty() {
        return Err("atlas does not declare any texture page".to_string());
    }
    Ok(pages)
}

fn content_revision(paths: &[PathBuf]) -> Result<String, String> {
    let mut sorted = paths.to_vec();
    sorted.sort();
    let mut digest = Sha256::new();
    for path in sorted {
        digest.update(path.to_string_lossy().as_bytes());
        digest.update(fs::read(&path).map_err(|error| format!("hash {path:?} failed: {error}"))?);
    }
    Ok(format!("{:x}", digest.finalize()))
}

fn load_or_create_sidecar(dir: &Path) -> Result<UserModelSidecar, String> {
    let path = dir.join(SIDECAR_FILE);
    if path.is_file() {
        let raw = fs::read_to_string(&path)
            .map_err(|error| format!("read sidecar {path:?} failed: {error}"))?;
        return serde_json::from_str(&raw)
            .map_err(|error| format!("parse sidecar {path:?} failed: {error}"));
    }
    let name = dir
        .file_name()
        .and_then(|value| value.to_str())
        .unwrap_or("Spine model")
        .to_string();
    let sidecar = UserModelSidecar {
        schema_version: 1,
        id: random_user_model_id(),
        name,
    };
    let raw = serde_json::to_string_pretty(&sidecar)
        .map_err(|error| format!("serialize sidecar failed: {error}"))?;
    fs::write(&path, raw).map_err(|error| format!("write sidecar {path:?} failed: {error}"))?;
    Ok(sidecar)
}

fn scan_model_dir(root: &Path, dir: &Path) -> Result<UserSpineCandidate, String> {
    let canonical_root = fs::canonicalize(root)
        .map_err(|error| format!("canonicalize root {root:?} failed: {error}"))?;
    let canonical_dir = fs::canonicalize(dir)
        .map_err(|error| format!("canonicalize model {dir:?} failed: {error}"))?;
    if !canonical_dir.starts_with(&canonical_root) {
        return Err("model directory escapes managed root".to_string());
    }
    let mut files = Vec::new();
    collect_model_files(&canonical_dir, &mut files)?;
    let mut pairs: BTreeMap<String, (Option<PathBuf>, Option<PathBuf>)> = BTreeMap::new();
    for path in &files {
        let extension = path
            .extension()
            .and_then(|value| value.to_str())
            .unwrap_or("");
        if extension != "skel" && extension != "atlas" {
            continue;
        }
        let stem = path
            .file_stem()
            .and_then(|value| value.to_str())
            .unwrap_or("")
            .to_string();
        let pair = pairs.entry(stem).or_default();
        if extension == "skel" {
            pair.0 = Some(path.clone());
        } else {
            pair.1 = Some(path.clone());
        }
    }
    let complete = pairs
        .into_values()
        .filter_map(|(skeleton, atlas)| Some((skeleton?, atlas?)))
        .collect::<Vec<_>>();
    if complete.len() != 1 {
        return Err(format!(
            "expected exactly one same-name .skel/.atlas pair, found {}",
            complete.len()
        ));
    }
    let (skeleton, atlas) = complete.into_iter().next().expect("one complete pair");
    let version = read_spine_version(&skeleton)?;
    if !version.starts_with("3.8.") || version == "3.8.75" {
        return Err(format!(
            "unsupported Spine runtime version {version:?}; expected 3.8.x except 3.8.75"
        ));
    }
    let atlas_parent = atlas.parent().ok_or("atlas has no parent")?;
    let textures = atlas_texture_pages(&atlas)?
        .into_iter()
        .map(|page| atlas_parent.join(page))
        .collect::<Vec<_>>();
    for texture in &textures {
        let canonical = fs::canonicalize(texture)
            .map_err(|error| format!("missing atlas texture {texture:?}: {error}"))?;
        if !canonical.starts_with(&canonical_dir) || !canonical.is_file() {
            return Err(format!(
                "atlas texture escapes model directory: {texture:?}"
            ));
        }
    }
    let sidecar = load_or_create_sidecar(&canonical_dir)?;
    let mut revision_files = vec![skeleton.clone(), atlas.clone()];
    revision_files.extend(textures.iter().cloned());
    Ok(UserSpineCandidate {
        id: sidecar.id,
        name: sidecar.name,
        model_dir: path_string(canonical_dir),
        skeleton_path: path_string(skeleton),
        atlas_path: path_string(atlas),
        texture_paths: textures.into_iter().map(path_string).collect(),
        content_revision: content_revision(&revision_files)?,
        runtime_version: version,
    })
}

fn scan_user_models(
    state: &RwLock<UserModelState>,
) -> Result<(UserModelScanSnapshot, bool), String> {
    let root = ensure_user_model_root()?;
    let mut directories = fs::read_dir(&root)
        .map_err(|error| format!("read user model root {root:?} failed: {error}"))?
        .filter_map(Result::ok)
        .filter_map(|entry| entry.file_type().ok()?.is_dir().then_some(entry.path()))
        .collect::<Vec<_>>();
    directories.sort();
    let previous_paths = state
        .read()
        .map_err(|_| "avatar model state poisoned".to_string())?
        .validated
        .values()
        .map(|model| model.candidate.model_dir.clone())
        .collect::<Vec<_>>();
    directories.sort_by_key(|dir| !previous_paths.contains(&path_string(dir.clone())));

    let mut candidates = Vec::new();
    let mut diagnostics = Vec::new();
    let mut claimed_ids = BTreeMap::<String, String>::new();
    for dir in directories {
        match scan_model_dir(&root, &dir) {
            Ok(mut candidate) => {
                if let Some(owner) = claimed_ids.get(&candidate.id) {
                    let sidecar_path = dir.join(SIDECAR_FILE);
                    candidate.id = random_user_model_id();
                    let replacement = UserModelSidecar {
                        schema_version: 1,
                        id: candidate.id.clone(),
                        name: candidate.name.clone(),
                    };
                    let result = serde_json::to_string_pretty(&replacement)
                        .map_err(|error| error.to_string())
                        .and_then(|raw| {
                            fs::write(&sidecar_path, raw).map_err(|error| error.to_string())
                        });
                    if let Err(error) = result {
                        diagnostics.push(UserModelDiagnostic {
                            model_dir: path_string(dir),
                            code: "duplicate-model-id-read-only".to_string(),
                            message: format!("model id already belongs to {owner}; could not rewrite sidecar: {error}"),
                        });
                        continue;
                    }
                }
                claimed_ids.insert(candidate.id.clone(), candidate.model_dir.clone());
                candidates.push(candidate);
            }
            Err(message) => diagnostics.push(UserModelDiagnostic {
                model_dir: path_string(dir),
                code: "preflight-failed".to_string(),
                message,
            }),
        }
    }
    let snapshot = UserModelScanSnapshot {
        candidates,
        diagnostics,
    };
    let mut current = state
        .write()
        .map_err(|_| "avatar model state poisoned".to_string())?;
    let previous_count = current.validated.len();
    current.validated.retain(|id, model| {
        snapshot.candidates.iter().any(|candidate| {
            candidate.id == *id && candidate.content_revision == model.candidate.content_revision
        })
    });
    current.scan = snapshot.clone();
    let catalog_changed = current.validated.len() != previous_count;
    write_user_catalog(&current)?;
    Ok((snapshot, catalog_changed))
}

#[derive(Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct ValidationResult {
    id: String,
    content_revision: String,
    success: bool,
    default_animation: Option<String>,
    error: Option<String>,
}

fn clear_runtime_validation_diagnostics(snapshot: &mut UserModelScanSnapshot, model_dir: &str) {
    snapshot.diagnostics.retain(|diagnostic| {
        diagnostic.code != "runtime-validation-failed" || diagnostic.model_dir != model_dir
    });
}

#[tauri::command]
pub fn get_user_avatar_model_scan(
    manager: State<'_, Arc<AvatarModelManager>>,
) -> Result<UserModelScanSnapshot, String> {
    manager
        .state
        .read()
        .map(|state| state.scan.clone())
        .map_err(|_| "avatar model state poisoned".to_string())
}

#[tauri::command]
pub fn rescan_user_avatar_models(app: AppHandle, manager: State<'_, Arc<AvatarModelManager>>) {
    manager.inner().request_scan(app);
}

#[tauri::command]
pub fn open_user_spine38_models_directory(app: AppHandle) -> Result<(), String> {
    let _permit = crate::maintenance::admit()?;
    let root = ensure_user_model_root()?;
    app.opener()
        .open_path(root.to_string_lossy(), None::<&str>)
        .map_err(|error| format!("open user model directory failed: {error}"))
}

#[tauri::command]
pub fn complete_user_avatar_model_validation(
    app: AppHandle,
    manager: State<'_, Arc<AvatarModelManager>>,
    result: ValidationResult,
) -> Result<(), String> {
    let _permit = crate::maintenance::admit()?;
    let mut state = manager
        .state
        .write()
        .map_err(|_| "avatar model state poisoned".to_string())?;
    let candidate = state
        .scan
        .candidates
        .iter()
        .find(|candidate| {
            candidate.id == result.id && candidate.content_revision == result.content_revision
        })
        .cloned()
        .ok_or("validation result is stale")?;
    clear_runtime_validation_diagnostics(&mut state.scan, &candidate.model_dir);
    if result.success {
        let default_animation = result
            .default_animation
            .filter(|value| !value.is_empty())
            .ok_or("successful validation must include a default animation")?;
        state.validated.insert(
            candidate.id.clone(),
            ValidatedUserModel {
                candidate,
                default_animation,
            },
        );
    } else {
        state.validated.remove(&result.id);
        if let Some(error) = result.error {
            state.scan.diagnostics.push(UserModelDiagnostic {
                model_dir: candidate.model_dir,
                code: "runtime-validation-failed".to_string(),
                message: error,
            });
        }
    }
    write_user_catalog(&state)?;
    app.emit(
        EVENT_CATALOG_CHANGED,
        serde_json::json!({ "id": result.id }),
    )
    .map_err(|error| error.to_string())
}

#[tauri::command]
pub async fn get_installed_avatar_model_resources(
    app: tauri::AppHandle,
    manager: State<'_, Arc<AvatarModelManager>>,
    supervisor: State<'_, Arc<RuntimeServiceSupervisor>>,
) -> Result<Vec<InstalledAvatarModelResources>, String> {
    let result = load_installed_catalog(app, &manager, &supervisor).await;
    if result.is_err() {
        manager.needs_refresh.store(true, Ordering::Release);
    }
    result
}

async fn load_installed_catalog(
    app: AppHandle,
    manager: &Arc<AvatarModelManager>,
    supervisor: &RuntimeServiceSupervisor,
) -> Result<Vec<InstalledAvatarModelResources>, String> {
    let selected = app
        .state::<Arc<Mutex<crate::settings::Settings>>>()
        .lock()
        .map_err(|_| "settings lock poisoned")?
        .avatar_model_id
        .clone();
    let reader = manager.clone();
    let batch = reader.builtin_copy.batch();
    let early = supervisor
        .with_avatar_data(move || {
            let data = paths::user_data_dir();
            if !reader
                .builtin_copy
                .read(&batch, || builtin_copy_matches(&data, BUILTIN_DIGESTS))
            {
                return Ok(None);
            }
            reader.restore_catalog();
            let state = reader
                .state
                .read()
                .map_err(|_| "avatar model state poisoned")?;
            if selected.starts_with("user:") && !state.validated.contains_key(&selected) {
                return Ok(None);
            }
            if !state.validated.is_empty() {
                let data = fs::canonicalize(&data).map_err(|e| e.to_string())?;
                if !state
                    .validated
                    .values()
                    .all(|model| user_model_belongs_to_data(&data, &model.candidate))
                {
                    return Ok(None);
                }
            }
            Ok(Some(installed_resources(&builtin_dir(), &state)))
        })
        .await?;
    if let Some(resources) = early {
        return Ok(resources);
    }
    manager.prepare(app, supervisor).await?;
    let reader = manager.clone();
    supervisor
        .with_avatar_data(move || {
            let state = reader
                .state
                .read()
                .map_err(|_| "avatar model state poisoned")?;
            Ok(installed_resources(&builtin_dir(), &state))
        })
        .await
}

fn user_model_belongs_to_data(data: &Path, model: &UserSpineCandidate) -> bool {
    let user_root = data.join(paths::AVATAR_MODELS_DIR).join("user/spine38");
    let dir = Path::new(&model.model_dir);
    if dir.parent() != Some(user_root.as_path()) {
        return false;
    }
    std::iter::once(&model.skeleton_path)
        .chain(std::iter::once(&model.atlas_path))
        .chain(&model.texture_paths)
        .all(|raw| {
            let path = Path::new(raw);
            path.starts_with(dir)
                && path
                    .strip_prefix(data)
                    .is_ok_and(|relative| local_file(data, relative, false).is_ok())
        })
}

fn installed_resources(
    builtin: &Path,
    state: &UserModelState,
) -> Vec<InstalledAvatarModelResources> {
    let mut resources = Vec::with_capacity(1 + ARK_SPINE_SLUGS.len());
    resources.push(live2d_resources(builtin));
    resources.extend(
        ARK_SPINE_SLUGS
            .iter()
            .map(|slug| spine_resources(builtin, slug)),
    );
    resources.extend(
        state
            .validated
            .values()
            .map(|model| InstalledAvatarModelResources {
                id: model.candidate.id.clone(),
                backend: "spine".to_string(),
                resources: serde_json::json!({
                    "skeletonPath": model.candidate.skeleton_path,
                    "atlasPath": model.candidate.atlas_path,
                    "texturePaths": model.candidate.texture_paths,
                }),
                available: true,
                error: None,
                name: Some(model.candidate.name.clone()),
                content_revision: Some(model.candidate.content_revision.clone()),
                default_animation: Some(model.default_animation.clone()),
            }),
    );
    resources
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::time::{SystemTime, UNIX_EPOCH};

    fn temp_dir(name: &str) -> PathBuf {
        let nonce = SystemTime::now()
            .duration_since(UNIX_EPOCH)
            .expect("time")
            .as_nanos();
        let dir = std::env::temp_dir().join(format!(
            "agent-friend-avatar-models-{name}-{}-{nonce}",
            std::process::id()
        ));
        fs::create_dir_all(&dir).expect("create temp dir");
        dir
    }

    fn binary_string(value: &str) -> Vec<u8> {
        let mut length = value.len() as u32 + 1;
        let mut out = Vec::new();
        loop {
            let mut byte = (length & 0x7f) as u8;
            length >>= 7;
            if length != 0 {
                byte |= 0x80;
            }
            out.push(byte);
            if length == 0 {
                break;
            }
        }
        out.extend_from_slice(value.as_bytes());
        out
    }

    fn write_skeleton_header(path: &Path, version: &str) {
        let mut bytes = binary_string("hash");
        bytes.extend(binary_string(version));
        fs::write(path, bytes).expect("write skeleton");
    }

    #[test]
    fn user_copy_requires_the_built_seed_bytes_and_repairs_only_builtin() {
        const TEST_DIGESTS: &[SeedDigest] = &[(
            "live2d/hiyori/model",
            3,
            "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad",
        )];
        let root = temp_dir("builtin-copy");
        let live = root.join("source");
        fs::create_dir(&live).unwrap();
        fs::write(live.join("model"), b"abc").unwrap();
        let user = root.join("avatar-models/user");
        fs::create_dir_all(&user).unwrap();
        fs::write(user.join("custom"), b"user-model").unwrap();
        assert!(!builtin_copy_matches(&root, TEST_DIGESTS));
        install_verified_seeds(&root, &live, &live, TEST_DIGESTS).unwrap();
        assert!(builtin_copy_matches(&root, TEST_DIGESTS));
        let target = builtin_file(&root, TEST_DIGESTS[0].0, false).unwrap();
        fs::write(&target, b"abd").unwrap();
        assert!(!builtin_copy_matches(&root, TEST_DIGESTS));
        install_verified_seeds(&root, &live, &live, TEST_DIGESTS).unwrap();
        assert_eq!(fs::read(&target).unwrap(), b"abc");
        let manifest = builtin_file(&root, "manifest.json", false).unwrap();
        let mut empty: BuiltinManifest =
            serde_json::from_slice(&fs::read(&manifest).unwrap()).unwrap();
        empty.files.clear();
        fs::write(&manifest, serde_json::to_vec(&empty).unwrap()).unwrap();
        assert!(!builtin_copy_matches(&root, TEST_DIGESTS));
        assert!(local_file(&root, Path::new("../out-of-scope"), false).is_err());
        fs::write(live.join("model"), b"bad").unwrap();
        assert!(install_verified_seeds(&root, &live, &live, TEST_DIGESTS).is_err());
        assert_eq!(fs::read(user.join("custom")).unwrap(), b"user-model");
        fs::remove_dir_all(root).unwrap();
    }

    #[test]
    fn overlapping_catalog_reads_and_startup_preparation_share_a_completed_hash() {
        let copy = BuiltinCopy::default();
        let first = copy.batch();
        let other = copy.batch();
        assert!(copy.read(&first, || true));
        assert!(copy.read(&other, || panic!("duplicate hash")));
        copy.prepare(
            || panic!("unnecessary startup verification"),
            || panic!("healthy copy overwritten"),
        )
        .unwrap();
        drop(first);
        drop(other);
        assert!(!copy.read(&copy.batch(), || false));
        let repaired = std::cell::Cell::new(false);
        copy.prepare(
            || panic!("known damaged copy re-read"),
            || {
                repaired.set(true);
                Ok(())
            },
        )
        .unwrap();
        assert!(repaired.get());
    }

    #[test]
    fn redirected_user_copy_directory_is_never_read_or_repaired_through() {
        let data = temp_dir("redirected-copy");
        let link = data.join(paths::AVATAR_MODELS_DIR);
        let target = data.join("separate");
        fs::create_dir(&target).unwrap();
        #[cfg(windows)]
        {
            let result = std::process::Command::new("powershell.exe")
                .args(["-NoProfile", "-NonInteractive", "-Command",
                    "New-Item -ItemType Junction -Path $env:AF_AVATAR_TEST_LINK -Target $env:AF_AVATAR_TEST_TARGET -ErrorAction Stop | Out-Null"])
                .env("AF_AVATAR_TEST_LINK", &link).env("AF_AVATAR_TEST_TARGET", &target)
                .output().unwrap();
            assert!(
                result.status.success(),
                "{}",
                String::from_utf8_lossy(&result.stderr)
            );
        }
        #[cfg(unix)]
        std::os::unix::fs::symlink(&target, &link).unwrap();
        for repair in [false, true] {
            assert!(builtin_file(&data, "manifest.json", repair).is_err());
        }
        assert!(fs::read_dir(&target).unwrap().next().is_none());
        #[cfg(windows)]
        fs::remove_dir(link).unwrap();
        #[cfg(unix)]
        fs::remove_file(link).unwrap();
        fs::remove_dir_all(data).unwrap();
    }

    #[test]
    fn local_catalog_keeps_the_validated_custom_models_identity_and_resources() {
        let data = temp_dir("custom-catalog").canonicalize().unwrap();
        let dir = data
            .join(paths::AVATAR_MODELS_DIR)
            .join("user/spine38/custom");
        fs::create_dir_all(&dir).unwrap();
        let asset = |name: &str| {
            let path = dir.join(name);
            fs::write(&path, name).unwrap();
            path_string(path)
        };
        let mut candidate = UserSpineCandidate {
            id: "user:spine38:custom".into(),
            name: "custom".into(),
            model_dir: path_string(dir.clone()),
            skeleton_path: asset("custom.skel"),
            atlas_path: asset("custom.atlas"),
            texture_paths: vec![asset("custom.png")],
            content_revision: "revision".into(),
            runtime_version: "3.8.99".into(),
        };
        assert!(user_model_belongs_to_data(&data, &candidate));
        let mut state = UserModelState::default();
        state.validated.insert(
            candidate.id.clone(),
            ValidatedUserModel {
                candidate: candidate.clone(),
                default_animation: "idle".into(),
            },
        );
        let resources = installed_resources(&data.join("empty-builtin"), &state);
        let custom = resources
            .iter()
            .find(|item| item.id == candidate.id)
            .unwrap();
        assert_eq!(custom.resources["skeletonPath"], candidate.skeleton_path);
        assert_eq!(custom.default_animation.as_deref(), Some("idle"));
        candidate.atlas_path = path_string(data.join("outside"));
        assert!(!user_model_belongs_to_data(&data, &candidate));
        fs::remove_dir_all(data).unwrap();
    }

    #[test]
    fn reads_spine_binary_version_header() {
        let dir = temp_dir("version");
        let skeleton = dir.join("model.skel");
        write_skeleton_header(&skeleton, "3.8.99");

        assert_eq!(read_spine_version(&skeleton).expect("version"), "3.8.99");
        fs::remove_dir_all(dir).expect("cleanup");
    }

    #[test]
    fn preflight_discovers_pair_textures_and_creates_stable_sidecar() {
        let root = temp_dir("preflight");
        let model = root.join("amiya");
        fs::create_dir_all(&model).expect("model dir");
        write_skeleton_header(&model.join("build_char.skel"), "3.8.99");
        fs::write(
            model.join("build_char.atlas"),
            "build_char.png\nsize: 64,64\nformat: RGBA8888\n\nbody\n  rotate: false\n",
        )
        .expect("atlas");
        fs::write(model.join("build_char.png"), b"png").expect("texture");

        let first = scan_model_dir(&root, &model).expect("first scan");
        let second = scan_model_dir(&root, &model).expect("second scan");

        assert_eq!(first.id, second.id);
        assert_eq!(first.content_revision, second.content_revision);
        assert_eq!(first.runtime_version, "3.8.99");
        assert_eq!(first.texture_paths.len(), 1);
        assert!(model.join(SIDECAR_FILE).is_file());
        fs::remove_dir_all(root).expect("cleanup");
    }

    #[test]
    fn preflight_rejects_known_incompatible_3_8_75() {
        let root = temp_dir("unsupported");
        let model = root.join("bad");
        fs::create_dir_all(&model).expect("model dir");
        write_skeleton_header(&model.join("model.skel"), "3.8.75");
        fs::write(model.join("model.atlas"), "model.png\nsize: 1,1\n").expect("atlas");
        fs::write(model.join("model.png"), b"png").expect("texture");

        let error = scan_model_dir(&root, &model).expect_err("must reject 3.8.75");
        assert!(error.contains("3.8.75"));
        fs::remove_dir_all(root).expect("cleanup");
    }

    #[test]
    fn successful_revalidation_can_clear_a_stale_runtime_diagnostic() {
        let mut snapshot = UserModelScanSnapshot {
            candidates: Vec::new(),
            diagnostics: vec![
                UserModelDiagnostic {
                    model_dir: "model-a".to_string(),
                    code: "runtime-validation-failed".to_string(),
                    message: "old runtime error".to_string(),
                },
                UserModelDiagnostic {
                    model_dir: "model-b".to_string(),
                    code: "preflight-failed".to_string(),
                    message: "keep me".to_string(),
                },
            ],
        };

        clear_runtime_validation_diagnostics(&mut snapshot, "model-a");

        assert_eq!(snapshot.diagnostics.len(), 1);
        assert_eq!(snapshot.diagnostics[0].model_dir, "model-b");
    }
}
