use serde::{Deserialize, Serialize};
use std::{
    collections::BTreeMap,
    fs,
    path::{Path, PathBuf},
    sync::{
        atomic::{AtomicU64, Ordering},
        Arc, Mutex,
    },
};
use tauri::{
    plugin::{Builder as PluginBuilder, TauriPlugin},
    AppHandle, Emitter, Manager, Runtime,
};
use tauri_plugin_store::{Store, StoreExt};

use crate::paths;
use crate::power_policy::{BackgroundOnlinePolicy, PowerPolicyManager};

#[derive(Serialize, Deserialize, Clone, Debug, PartialEq, Eq)]
#[serde(rename_all = "camelCase")]
pub struct Settings {
    pub theme: ThemeMode,
    #[serde(default)]
    pub onboarding_completed: bool,
    #[serde(default)]
    pub onboarding_dismissed: bool,
    #[serde(default)]
    pub first_model_defaults: FirstModelDefaults,
    #[serde(default)]
    pub authorization_mode: AuthorizationMode,
    #[serde(default)]
    pub im_reply_style: ImReplyStyle,
    #[serde(default)]
    pub authorization_policy_version: u64,
    #[serde(default)]
    pub companionship_limits: CompanionshipLimits,
    #[serde(default)]
    pub background_online_policy: BackgroundOnlinePolicy,
    #[serde(default)]
    pub app_auto_update: bool,
    #[serde(default = "default_true")]
    pub app_update_notify: bool,
    #[serde(default)]
    pub reminder_notification_mode: ReminderNotificationMode,
    #[serde(default)]
    pub notification_completion_mode: NotificationCompletionMode,
    #[serde(default = "default_true")]
    pub notification_needs_action_enabled: bool,
    #[serde(default = "default_true")]
    pub notification_failure_enabled: bool,
    #[serde(default = "default_true")]
    pub notification_sound_enabled: bool,
    #[serde(default)]
    pub notification_sound: NotificationSoundSource,
    #[serde(default)]
    pub voice_tunnel_consent_accepted: bool,
    #[serde(default = "default_immersive_mode")]
    pub immersive_mode: bool,
    #[serde(default)]
    pub display_recovery_protection_enabled: bool,
    #[serde(default = "default_chat_model")]
    pub chat_model: ModelSelection,
    #[serde(default = "default_memory_model")]
    pub memory_model: ModelSelection,
    #[serde(default = "default_model_connections")]
    pub model_connections: serde_json::Value,
    #[serde(default = "default_avatar_model_id")]
    pub avatar_model_id: String,
    #[serde(default)]
    pub pet_avatar_size: PetAvatarSize,
    #[serde(default)]
    pub pet_action_bar_page: u32,
    #[serde(default)]
    pub avatar_model_scale_percents: BTreeMap<String, u16>,
    #[serde(default = "default_pet_mini_scale_percent")]
    pub pet_mini_scale_percent: u16,
    /// Upper bound shared by both avatar backends. Zero explicitly opts out.
    #[serde(default = "default_pet_frame_rate_limit")]
    pub pet_frame_rate_limit: u32,
}

#[derive(Serialize, Deserialize, Clone, Debug, PartialEq, Eq)]
#[serde(rename_all = "lowercase")]
pub enum ThemeMode {
    Light,
    Dark,
}

#[derive(Serialize, Deserialize, Clone, Copy, Debug, Default, PartialEq, Eq)]
#[serde(rename_all = "snake_case")]
pub enum ImReplyStyle {
    #[default]
    Natural,
    Original,
}

#[derive(Serialize, Deserialize, Clone, Copy, Debug, Default, PartialEq, Eq)]
#[serde(rename_all = "snake_case")]
pub enum AuthorizationMode {
    #[default]
    AutoReview,
    FullAccess,
}

#[derive(Serialize, Deserialize, Clone, Debug, PartialEq, Eq)]
#[serde(default)]
pub struct CompanionshipLimits {
    pub interval_minutes: u32,
    pub minimum_interval_minutes: u32,
}

impl Default for CompanionshipLimits {
    fn default() -> Self {
        Self {
            interval_minutes: 60,
            minimum_interval_minutes: 10,
        }
    }
}

impl CompanionshipLimits {
    fn validate(&self) -> Result<(), String> {
        if !(10..=10080).contains(&self.interval_minutes)
            || !(1..=1440).contains(&self.minimum_interval_minutes)
            || self.interval_minutes < self.minimum_interval_minutes
        {
            return Err("唤醒间隔超出允许范围".into());
        }
        Ok(())
    }
}

#[derive(Serialize, Deserialize, Clone, Copy, Debug, Default, PartialEq, Eq)]
#[serde(rename_all = "lowercase")]
pub enum ReminderNotificationMode {
    #[default]
    Smart,
    All,
}

#[derive(Serialize, Deserialize, Clone, Copy, Debug, Default, PartialEq, Eq)]
#[serde(rename_all = "camelCase")]
pub enum NotificationCompletionMode {
    Never,
    #[default]
    WhenNotViewing,
    Always,
}

/// Sound selection is independent from its enabled flag and notification policy.
#[derive(Serialize, Deserialize, Clone, Debug, PartialEq, Eq)]
#[serde(tag = "kind", rename_all = "camelCase", deny_unknown_fields)]
pub enum NotificationSoundSource {
    // A struct variant makes Serde reject unknown payload fields as well as unknown kinds.
    Default {},
    Custom {
        #[serde(rename = "assetId")]
        asset_id: String,
        name: String,
    },
}

impl Default for NotificationSoundSource {
    fn default() -> Self {
        Self::Default {}
    }
}

#[derive(Serialize, Deserialize, Clone, Copy, Debug, PartialEq, Eq)]
pub enum DeepseekModel {
    #[serde(rename = "deepseek/deepseek-v4-flash")]
    Flash,
    #[serde(rename = "deepseek/deepseek-v4-pro")]
    Pro,
}

#[derive(Serialize, Deserialize, Clone, Copy, Debug, PartialEq, Eq)]
#[serde(rename_all = "lowercase")]
pub enum ModelProvider {
    Deepseek,
    Kimi,
    Openrouter,
    Custom,
}

#[derive(Serialize, Deserialize, Clone, Debug, PartialEq, Eq)]
#[serde(rename_all = "camelCase")]
pub struct ModelSelection {
    pub provider: ModelProvider,
    pub model: String,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub reasoning_preset: Option<String>,
}

#[derive(Serialize, Deserialize, Clone, Copy, Debug, Default, PartialEq, Eq)]
#[serde(rename_all = "camelCase")]
pub enum FirstModelDefaults {
    #[default]
    Unchecked,
    AwaitingModel,
    Settled,
}

#[derive(Serialize, Deserialize, Clone, Debug, Default, PartialEq, Eq)]
#[serde(rename_all = "camelCase")]
pub enum PetAvatarSize {
    #[default]
    Normal,
    Mini,
}

impl PetAvatarSize {
    pub fn attr(&self) -> &'static str {
        match self {
            PetAvatarSize::Normal => "normal",
            PetAvatarSize::Mini => "mini",
        }
    }
}

#[derive(Deserialize, Clone, Copy, Debug, PartialEq, Eq)]
#[serde(rename_all = "camelCase")]
enum LegacyPetDisplayMode {
    Normal,
    EdgeRecall,
}

impl Default for DeepseekModel {
    fn default() -> Self {
        default_deepseek_model()
    }
}

fn default_deepseek_model() -> DeepseekModel {
    DeepseekModel::Flash
}

fn deepseek_model_id(model: DeepseekModel) -> String {
    match model {
        DeepseekModel::Flash => "deepseek/deepseek-v4-flash".to_string(),
        DeepseekModel::Pro => "deepseek/deepseek-v4-pro".to_string(),
    }
}

fn default_chat_model() -> ModelSelection {
    ModelSelection {
        reasoning_preset: None,
        provider: ModelProvider::Deepseek,
        model: "deepseek/deepseek-flash".to_string(),
    }
}

fn default_memory_model() -> ModelSelection {
    ModelSelection {
        reasoning_preset: Some("max".to_string()),
        provider: ModelProvider::Deepseek,
        model: "deepseek/deepseek-flash".to_string(),
    }
}

fn model_selection_from_deepseek(model: DeepseekModel) -> ModelSelection {
    ModelSelection {
        reasoning_preset: None,
        provider: ModelProvider::Deepseek,
        model: deepseek_model_id(model),
    }
}

fn default_avatar_model_id() -> String {
    "builtin:live2d:hiyori".to_string()
}

fn default_pet_mini_scale_percent() -> u16 {
    50
}

fn default_pet_frame_rate_limit() -> u32 {
    60
}

fn default_immersive_mode() -> bool {
    true
}

fn default_true() -> bool {
    true
}

fn validate_percent(value: u16, min: u16, max: u16, key: &str) -> Result<u16, String> {
    if value < min || value > max {
        return Err(format!("invalid {key}: expected {min}..={max}"));
    }
    Ok(value)
}

impl Default for Settings {
    fn default() -> Self {
        Self {
            model_connections: default_model_connections(),
            onboarding_completed: false,
            onboarding_dismissed: false,
            first_model_defaults: FirstModelDefaults::Unchecked,
            theme: ThemeMode::Light,
            authorization_mode: AuthorizationMode::AutoReview,
            im_reply_style: ImReplyStyle::Natural,
            authorization_policy_version: 0,
            companionship_limits: CompanionshipLimits::default(),
            background_online_policy: BackgroundOnlinePolicy::FollowSystem,
            app_auto_update: false,
            app_update_notify: true,
            reminder_notification_mode: ReminderNotificationMode::Smart,
            notification_completion_mode: NotificationCompletionMode::WhenNotViewing,
            notification_needs_action_enabled: true,
            notification_failure_enabled: true,
            notification_sound_enabled: true,
            notification_sound: NotificationSoundSource::default(),
            voice_tunnel_consent_accepted: false,
            immersive_mode: default_immersive_mode(),
            display_recovery_protection_enabled: false,
            chat_model: default_chat_model(),
            memory_model: default_memory_model(),
            avatar_model_id: default_avatar_model_id(),
            pet_avatar_size: PetAvatarSize::Normal,
            pet_action_bar_page: 0,
            avatar_model_scale_percents: BTreeMap::new(),
            pet_mini_scale_percent: default_pet_mini_scale_percent(),
            pet_frame_rate_limit: default_pet_frame_rate_limit(),
        }
    }
}

fn default_model_connections() -> serde_json::Value {
    serde_json::json!({"revision": 0, "connections": []})
}

fn validate_custom_selection(
    connections: &serde_json::Value,
    selection: &ModelSelection,
) -> Result<(), String> {
    if selection.provider != ModelProvider::Custom {
        if selection.model.starts_with("custom/") {
            return Err("invalid_custom_model_provider".into());
        }
        return Ok(());
    }
    let found = connections["connections"]
        .as_array()
        .into_iter()
        .flatten()
        .any(|connection| {
            connection["models"]
                .as_array()
                .into_iter()
                .flatten()
                .any(|model| {
                    Some(selection.model.as_str())
                        == connection["id"]
                            .as_str()
                            .zip(model["id"].as_str())
                            .map(|(id, model)| format!("custom/{id}/{model}"))
                            .as_deref()
                })
        });
    if found {
        Ok(())
    } else {
        Err("custom_model_unavailable".into())
    }
}

pub(crate) fn save_connection_settings(
    app: &AppHandle,
    state: &Arc<Mutex<Settings>>,
    expected: &Settings,
    connections: serde_json::Value,
    chat: ModelSelection,
    memory: ModelSelection,
) -> Result<Settings, String> {
    let mut current = state.lock().map_err(|_| "settings_lock_failed")?;
    if current.model_connections != expected.model_connections
        || current.chat_model != expected.chat_model
        || current.memory_model != expected.memory_model
    {
        return Err("settings_changed_reload_required".into());
    }
    let mut next = current.clone();
    next.model_connections = connections;
    next.chat_model = chat;
    next.memory_model = memory;
    persist_snapshot(app, &current, &next)?;
    *current = next.clone();
    publish_commit(
        app,
        &current,
        &["modelConnections", "chatModel", "memoryModel"],
    );
    Ok(next)
}

/// The plugin tolerates missing or unreadable files on open and saves every
/// registered resource again at exit. Verify first and never retain the resource
/// past the operation that owns the maintenance permit. Credential journals use
/// the same file and must be serialized with preference writes.
pub(crate) fn with_settings_store<R: Runtime, T>(
    app: &AppHandle<R>,
    operation: impl FnOnce(&Store<R>) -> Result<T, String>,
) -> Result<T, String> {
    static ACCESS: Mutex<()> = Mutex::new(());
    let _access = ACCESS.lock().map_err(|_| "settings_access_failed")?;
    let path = paths::settings_store_path().ok_or("settings_path_unavailable")?;
    let existing = read_settings_file_with_presence(&path)?.is_some();
    let store = app
        .store_builder(paths::SETTINGS_STORE_PATH)
        .disable_auto_save()
        .build()
        .map_err(|_| "settings_store_failed")?;
    let result = if existing && store.reload_ignore_defaults().is_err() {
        Err("settings_reload_failed".into())
    } else {
        operation(&store)
    };
    store.close_resource();
    result
}

fn persist_snapshot<R: Runtime>(
    app: &AppHandle<R>,
    current: &Settings,
    next: &Settings,
) -> Result<(), String> {
    with_settings_store(app, |store| {
        store.set(
            "settings",
            serde_json::to_value(next).map_err(|_| "settings_serialize_failed")?,
        );
        if store.save().is_err() {
            store.set(
                "settings",
                serde_json::to_value(current).map_err(|_| "settings_serialize_failed")?,
            );
            return Err("settings_save_failed".into());
        }
        Ok(())
    })
}

pub(crate) fn save_first_model_defaults(
    app: &AppHandle,
    expected: &Settings,
    stage: FirstModelDefaults,
    model: Option<ModelSelection>,
) -> Result<(), String> {
    let state = app.state::<Arc<Mutex<Settings>>>();
    let mut current = state.lock().map_err(|_| "settings_lock_failed")?;
    let Some(next) = current.next_first_model_defaults(expected, stage, model.as_ref())? else {
        return Ok(());
    };
    persist_snapshot(app, &current, &next)?;
    *current = next;
    publish_commit(app, &current, &["chatModel", "memoryModel"]);
    Ok(())
}

impl Settings {
    /// Importing another device's settings must not grant an installation
    /// permission or undo this user's choice about proactive update messages.
    pub(crate) fn retain_local_update_preferences(&mut self, local: &Settings) {
        self.app_auto_update = local.app_auto_update;
        self.app_update_notify = local.app_update_notify;
    }

    fn next_first_model_defaults(
        &self,
        expected: &Self,
        stage: FirstModelDefaults,
        model: Option<&ModelSelection>,
    ) -> Result<Option<Self>, String> {
        if self.first_model_defaults == FirstModelDefaults::Settled {
            return Ok(None);
        }
        if self.first_model_defaults != expected.first_model_defaults
            || self.model_connections != expected.model_connections
            || self.chat_model != expected.chat_model
            || self.memory_model != expected.memory_model
        {
            return Err("settings_changed_reload_required".into());
        }
        let mut next = self.clone();
        next.first_model_defaults = stage;
        if let Some(selection) = model {
            validate_custom_selection(&self.model_connections, selection)?;
            for existing in [&mut next.chat_model, &mut next.memory_model] {
                if existing.provider != selection.provider || existing.model != selection.model {
                    *existing = selection.clone();
                }
            }
        }
        Ok(Some(next))
    }

    pub fn theme_attr(&self) -> &'static str {
        match self.theme {
            ThemeMode::Light => "light",
            ThemeMode::Dark => "dark",
        }
    }
}

const EVENT_CHANGED: &str = "settings://changed";

// All snapshots and increments are taken under the same Settings mutex. A revision
// is local to the desktop process and must never enter a user backup.
static SETTINGS_REVISION: AtomicU64 = AtomicU64::new(0);

#[derive(Clone, Serialize)]
#[serde(rename_all = "camelCase")]
pub struct SettingsSnapshot {
    #[serde(flatten)]
    settings: Settings,
    settings_revision: u64,
}

#[derive(Serialize)]
#[serde(rename_all = "camelCase")]
pub struct SettingsReceipt {
    snapshot: SettingsSnapshot,
    notified: bool,
    application_failed: bool,
}

fn publish_commit<R: Runtime>(
    app: &AppHandle<R>,
    current: &Settings,
    keys: &[&str],
) -> SettingsReceipt {
    let revision = SETTINGS_REVISION.fetch_add(1, Ordering::Relaxed) + 1;
    notify_commit(current, keys, revision, |event| {
        app.emit(EVENT_CHANGED, event).map_err(|e| e.to_string())
    })
}

fn notify_commit(
    current: &Settings,
    keys: &[&str],
    revision: u64,
    mut emit: impl FnMut(serde_json::Value) -> Result<(), String>,
) -> SettingsReceipt {
    let snapshot = SettingsSnapshot {
        settings: current.clone(),
        settings_revision: revision,
    };
    let mut notified = true;
    // Preserve the legacy key/value fields. A full snapshot covers missed changes,
    // computed fields and multi-key saves in one revision in each WebView.
    let body = serde_json::json!(snapshot);
    for &key in keys {
        let event = serde_json::json!({"key": key, "value": body[key], "snapshot": body});
        if let Err(error) = emit(event) {
            notified = false;
            log::warn!("settings: saved revision {revision}, broadcast failed for {key}: {error}");
        }
    }
    SettingsReceipt {
        snapshot,
        notified,
        application_failed: false,
    }
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
enum SettingsLoadSource {
    Canonical,
    LegacyLocal,
    Default,
}

struct LoadedSettings {
    settings: Settings,
    source: SettingsLoadSource,
    path: Option<PathBuf>,
    presence: SettingsPresence,
    needs_write: bool,
}

#[derive(Clone, Copy, Debug, Default, PartialEq, Eq)]
struct SettingsPresence {
    chat_model: bool,
    memory_model: bool,
    deepseek_model: Option<DeepseekModel>,
    deepseek_memory_model: Option<DeepseekModel>,
    pet_avatar_size: bool,
    legacy_pet_display_mode: Option<LegacyPetDisplayMode>,
}

fn parse_settings(raw: &str, path: &Path) -> Result<(Settings, SettingsPresence), String> {
    let value = serde_json::from_str::<serde_json::Value>(raw)
        .map_err(|e| format!("settings: parse {path:?} failed: {e}"))?;
    // Credential cleanup can save the plugin-store container before the first
    // preference is ever set. Only these known empty containers are legitimate.
    if let Some(container) = value.as_object() {
        let journal = container.get(crate::model_connections::PENDING_CREDENTIALS);
        if let Some(entries) = journal {
            crate::model_connections::pending_credential_names(entries)?;
        }
        if container.is_empty() || (container.len() == 1 && journal.is_some()) {
            return Ok((Settings::default(), SettingsPresence::default()));
        }
    }
    let inner = value.get("settings").unwrap_or(&value);
    let presence = SettingsPresence {
        chat_model: inner.get("chatModel").is_some(),
        memory_model: inner.get("memoryModel").is_some(),
        deepseek_model: inner
            .get("deepseekModel")
            .and_then(|value| serde_json::from_value(value.clone()).ok()),
        deepseek_memory_model: inner
            .get("deepseekMemoryModel")
            .and_then(|value| serde_json::from_value(value.clone()).ok()),
        pet_avatar_size: inner.get("petAvatarSize").is_some(),
        legacy_pet_display_mode: inner
            .get("petDisplayMode")
            .and_then(|value| serde_json::from_value(value.clone()).ok()),
    };
    let settings = serde_json::from_value::<Settings>(inner.clone())
        .map_err(|e| format!("settings: parse {path:?} failed: {e}"))?;
    Ok((settings, presence))
}

#[cfg(test)]
fn read_settings_file(path: &Path) -> Result<Settings, String> {
    let raw =
        fs::read_to_string(path).map_err(|e| format!("settings: read {path:?} failed: {e}"))?;
    parse_settings(&raw, path).map(|(settings, _)| settings)
}

fn read_settings_file_with_presence(
    path: &Path,
) -> Result<Option<(Settings, SettingsPresence)>, String> {
    match fs::read_to_string(path) {
        Ok(raw) => parse_settings(&raw, path).map(Some),
        Err(error) if error.kind() == std::io::ErrorKind::NotFound => Ok(None),
        Err(error) => Err(format!("settings: read {path:?} failed: {error}")),
    }
}

#[cfg(test)]
fn write_settings_file(path: &Path, settings: &Settings) -> Result<(), String> {
    if let Some(parent) = path.parent() {
        fs::create_dir_all(parent)
            .map_err(|e| format!("settings: create parent {parent:?} failed: {e}"))?;
    }
    let payload = serde_json::json!({ "settings": settings });
    let raw = serde_json::to_string_pretty(&payload)
        .map_err(|e| format!("settings: serialize {path:?} failed: {e}"))?;
    fs::write(path, raw).map_err(|e| format!("settings: write {path:?} failed: {e}"))
}

fn parse_deepseek_model(raw: &str) -> Option<DeepseekModel> {
    match raw.trim() {
        "deepseek/deepseek-v4-flash" => Some(DeepseekModel::Flash),
        "deepseek/deepseek-v4-pro" => Some(DeepseekModel::Pro),
        _ => None,
    }
}

fn dotenv_value(path: &Path, name: &str) -> Option<String> {
    let raw = fs::read_to_string(path).ok()?;
    raw.lines().find_map(|line| {
        let trimmed = line.trim();
        if trimmed.is_empty() || trimmed.starts_with('#') {
            return None;
        }
        let (key, value) = trimmed.split_once('=')?;
        let key = key.trim().strip_prefix("export ").unwrap_or(key.trim());
        if key != name {
            return None;
        }
        let value = value.trim().trim_matches(&['"', '\''][..]).trim();
        if value.is_empty() {
            None
        } else {
            Some(value.to_string())
        }
    })
}

fn looks_like_agent_friend_root(path: &Path) -> bool {
    path.join(".env.example").is_file()
        && path.join("pyproject.toml").is_file()
        && path.join("frontend").is_dir()
}

fn find_repo_dotenv_from(start: &Path) -> Option<PathBuf> {
    start
        .ancestors()
        .find(|candidate| looks_like_agent_friend_root(candidate))
        .map(|root| root.join(".env"))
}

fn legacy_deepseek_memory_model() -> Option<DeepseekModel> {
    const NAME: &str = "DEEPSEEK_MEMORY_MODEL";
    if let Ok(value) = std::env::var(NAME) {
        if let Some(model) = parse_deepseek_model(&value) {
            return Some(model);
        }
    }

    let mut paths = Vec::new();
    if let Ok(root) = std::env::var("AGENT_FRIEND_REPO_ROOT") {
        paths.push(PathBuf::from(root).join(".env"));
    }
    if let Ok(cwd) = std::env::current_dir() {
        if let Some(path) = find_repo_dotenv_from(&cwd) {
            paths.push(path);
        }
    }
    #[cfg(debug_assertions)]
    {
        let manifest_dir = PathBuf::from(env!("CARGO_MANIFEST_DIR"));
        if let Some(path) = find_repo_dotenv_from(&manifest_dir) {
            paths.push(path);
        }
    }

    paths.dedup();
    paths
        .iter()
        .filter_map(|path| dotenv_value(path, NAME))
        .find_map(|value| parse_deepseek_model(&value))
}

fn migrate_deepseek_model(settings: &mut Settings, presence: SettingsPresence) -> bool {
    if presence.chat_model {
        return false;
    }
    let Some(model) = presence.deepseek_model else {
        return false;
    };
    settings.chat_model = model_selection_from_deepseek(model);
    true
}

fn migrate_deepseek_memory_model(
    settings: &mut Settings,
    presence: SettingsPresence,
    legacy_model: Option<DeepseekModel>,
) -> bool {
    if presence.memory_model {
        return false;
    }
    let model = presence.deepseek_memory_model.or(legacy_model);
    let Some(model) = model else {
        return false;
    };
    settings.memory_model = model_selection_from_deepseek(model);
    true
}

fn migrate_pet_avatar_size(settings: &mut Settings, presence: SettingsPresence) -> bool {
    if presence.pet_avatar_size {
        return false;
    }
    let Some(legacy_mode) = presence.legacy_pet_display_mode else {
        return false;
    };
    if legacy_mode == LegacyPetDisplayMode::EdgeRecall {
        settings.pet_avatar_size = PetAvatarSize::Mini;
    }
    true
}

/// Read-only bootstrap. Never fall back to an older file if the canonical one
/// exists but cannot be read or decoded, even before maintenance has finished.
fn load_from_paths(
    canonical: &Path,
    legacy_local: Option<&Path>,
) -> Result<LoadedSettings, String> {
    let mut loaded = LoadedSettings {
        settings: Settings::default(),
        source: SettingsLoadSource::Default,
        path: None,
        presence: SettingsPresence::default(),
        needs_write: false,
    };
    for (source, path) in [
        (SettingsLoadSource::Canonical, Some(canonical)),
        (
            SettingsLoadSource::LegacyLocal,
            legacy_local.filter(|path| *path != canonical),
        ),
    ] {
        let Some(path) = path else { continue };
        if let Some((settings, presence)) = read_settings_file_with_presence(path)? {
            loaded.settings = settings;
            loaded.presence = presence;
            loaded.source = source;
            loaded.path = Some(path.to_owned());
            break;
        }
    }

    let migrated_chat_model = migrate_deepseek_model(&mut loaded.settings, loaded.presence);
    let migrated_memory_model = migrate_deepseek_memory_model(
        &mut loaded.settings,
        loaded.presence,
        legacy_deepseek_memory_model(),
    );
    let migrated_pet_avatar_size = migrate_pet_avatar_size(&mut loaded.settings, loaded.presence);
    loaded.needs_write = loaded.source == SettingsLoadSource::LegacyLocal
        || migrated_chat_model
        || migrated_memory_model
        || migrated_pet_avatar_size;
    Ok(loaded)
}

fn load_from_disk() -> Result<LoadedSettings, String> {
    let canonical = paths::settings_store_path().ok_or("settings_path_unavailable")?;
    load_from_paths(
        &canonical,
        paths::legacy_local_settings_store_path().as_deref(),
    )
}

/// Recovery cannot rely on the display fallback used before the first frame.
pub(crate) fn migration_read_settings() -> Result<Settings, String> {
    Ok(load_from_disk()?.settings)
}

/// Only seed the window for its first frame. This runs before migration recovery.
pub fn load_from_disk_or_default() -> Settings {
    match load_from_disk() {
        Ok(loaded) => {
            log::info!(
                "settings: read-only bootstrap source={:?} path={:?}",
                loaded.source,
                loaded.path
            );
            loaded.settings
        }
        Err(error) => {
            log::warn!("settings: bootstrap unavailable, using display defaults: {error}");
            Settings::default()
        }
    }
}

/// Re-read after recovery so a stale bootstrap value cannot overwrite a restored
/// one. The caller holds ordinary startup closed until this succeeds.
pub(crate) fn finish_settings_bootstrap<R: Runtime>(
    app: &AppHandle<R>,
    state: &Arc<Mutex<Settings>>,
) -> Result<(), String> {
    let mut current = state.lock().map_err(|_| "settings_lock_failed")?;
    let loaded = finish_loading(load_from_disk(), |next| {
        persist_snapshot(app, &current, next)
    })?;
    if *current != loaded.settings {
        *current = loaded.settings;
        publish_commit(app, &current, &["*"]);
        request_power_policy_refresh(app);
    }
    Ok(())
}

fn finish_loading(
    loaded: Result<LoadedSettings, String>,
    save: impl FnOnce(&Settings) -> Result<(), String>,
) -> Result<LoadedSettings, String> {
    let loaded = loaded?;
    if loaded.needs_write {
        save(&loaded.settings)?;
    }
    Ok(loaded)
}

/// 把当前 settings 拼成 webview 初始化脚本。会在每个 webview 加载 HTML 之前同步执行，
/// 保证首帧主题正确、window.__AGENT_FRIEND_SETTINGS__ 立即可用。
pub fn build_init_script(s: &Settings) -> String {
    let json = serde_json::to_string(s).expect("settings serialize");
    format!(
        r#"
        window.__AGENT_FRIEND_SETTINGS__ = {json};
        "#,
        json = json,
    )
}

pub(crate) fn migration_snapshot(state: &Arc<Mutex<Settings>>) -> Result<Settings, String> {
    state
        .lock()
        .map(|settings| settings.clone())
        .map_err(|error| format!("migration_settings_lock_failed: {error}"))
}

pub(crate) fn migration_replace<R: Runtime>(
    app: &AppHandle<R>,
    state: &Arc<Mutex<Settings>>,
    next: Settings,
) -> Result<Settings, String> {
    let mut current = state.lock().map_err(|_| "migration_settings_lock_failed")?;
    persist_snapshot(app, &current, &next)?;
    let previous = std::mem::replace(&mut *current, next);
    publish_commit(app, &current, &["*"]);
    request_power_policy_refresh(app);
    Ok(previous)
}

fn request_power_policy_refresh<R: Runtime>(app: &AppHandle<R>) {
    if let Some(manager) = app.try_state::<Arc<PowerPolicyManager>>() {
        manager.request_refresh();
    }
}

#[tauri::command]
pub fn get_setting(
    state: tauri::State<'_, Arc<Mutex<Settings>>>,
) -> Result<SettingsSnapshot, String> {
    let current = state.lock().map_err(|_| "settings_lock_failed")?;
    Ok(SettingsSnapshot {
        settings: current.clone(),
        settings_revision: SETTINGS_REVISION.load(Ordering::Relaxed),
    })
}

/// The startup installer reads this after recovery and before normal writes
/// are admitted. Keep reads available during the final handoff check as well.
pub(crate) fn update_preferences(app: &AppHandle) -> Result<(bool, bool), String> {
    let state = app
        .try_state::<Arc<Mutex<Settings>>>()
        .ok_or("settings_unavailable")?;
    let current = state.lock().map_err(|_| "settings_lock_failed")?;
    Ok((current.app_auto_update, current.app_update_notify))
}

fn commit_update_preference(
    current: &mut Settings,
    automatic: bool,
    enabled: bool,
    persist: impl FnOnce(&Settings, &Settings) -> Result<(), String>,
) -> Result<Option<&'static str>, String> {
    let mut next = current.clone();
    let (key, value) = if automatic {
        ("appAutoUpdate", &mut next.app_auto_update)
    } else {
        ("appUpdateNotify", &mut next.app_update_notify)
    };
    if *value == enabled {
        return Ok(None);
    }
    *value = enabled;
    persist(current, &next)?;
    *current = next;
    Ok(Some(key))
}

pub(crate) fn set_update_preference(
    app: &AppHandle,
    automatic: bool,
    enabled: bool,
) -> Result<(), String> {
    let _permit = crate::maintenance::admit()?;
    let state = app
        .try_state::<Arc<Mutex<Settings>>>()
        .ok_or("settings_unavailable")?;
    let mut current = state.lock().map_err(|_| "settings_lock_failed")?;
    let key = commit_update_preference(&mut current, automatic, enabled, |previous, next| {
        persist_snapshot(app, previous, next)
    })?;
    if let Some(key) = key {
        publish_commit(app, &current, &[key]);
    }
    Ok(())
}

#[derive(Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct SetPayload {
    pub key: String,
    pub value: serde_json::Value,
}

fn update_notification_setting(
    settings: &mut Settings,
    key: &str,
    value: serde_json::Value,
) -> Result<(), String> {
    let invalid = |error| format!("invalid {key}: {error}");
    match key {
        "notificationCompletionMode" => {
            settings.notification_completion_mode =
                serde_json::from_value(value).map_err(invalid)?;
        }
        "notificationNeedsActionEnabled" => {
            settings.notification_needs_action_enabled =
                serde_json::from_value(value).map_err(invalid)?;
        }
        "notificationFailureEnabled" => {
            settings.notification_failure_enabled =
                serde_json::from_value(value).map_err(invalid)?;
        }
        "notificationSoundEnabled" => {
            settings.notification_sound_enabled = serde_json::from_value(value).map_err(invalid)?;
        }
        "notificationSound" => {
            settings.notification_sound = serde_json::from_value(value).map_err(invalid)?;
        }
        _ => return Err(format!("unknown notification setting key: {key}")),
    }
    Ok(())
}

fn update_pet_action_bar_page(
    settings: &mut Settings,
    value: serde_json::Value,
) -> Result<(), String> {
    settings.pet_action_bar_page = serde_json::from_value(value)
        .map_err(|error| format!("invalid petActionBarPage: {error}"))?;
    Ok(())
}

fn update_pet_frame_rate_limit(
    settings: &mut Settings,
    value: serde_json::Value,
) -> Result<(), String> {
    settings.pet_frame_rate_limit = serde_json::from_value(value)
        .map_err(|error| format!("invalid petFrameRateLimit: {error}"))?;
    Ok(())
}

#[tauri::command]
pub fn set_setting(
    app: AppHandle,
    state: tauri::State<'_, Arc<Mutex<Settings>>>,
    payload: SetPayload,
) -> Result<SettingsReceipt, String> {
    let _permit = crate::maintenance::admit()?;
    if payload.key == "notificationSound" {
        return Err("请通过提示音导入或恢复默认操作更换音源".into());
    }
    if matches!(payload.key.as_str(), "appAutoUpdate" | "appUpdateNotify") {
        return Err("请通过应用更新操作修改更新偏好".into());
    }
    let mut current = state
        .lock()
        .map_err(|e| format!("settings state poisoned: {e}"))?;
    let mut s = current.clone();

    let mut event_key = payload.key.clone();

    match payload.key.as_str() {
        "theme" => {
            let theme: ThemeMode = serde_json::from_value(payload.value.clone())
                .map_err(|e| format!("invalid theme: {e}"))?;
            s.theme = theme;
        }
        "backgroundOnlinePolicy" => {
            let policy: BackgroundOnlinePolicy = serde_json::from_value(payload.value.clone())
                .map_err(|e| format!("invalid backgroundOnlinePolicy: {e}"))?;
            s.background_online_policy = policy;
        }
        "imReplyStyle" => {
            s.im_reply_style = serde_json::from_value(payload.value.clone())
                .map_err(|e| format!("invalid imReplyStyle: {e}"))?;
        }
        "authorizationMode" => {
            let mode: AuthorizationMode = serde_json::from_value(payload.value.clone())
                .map_err(|e| format!("invalid authorizationMode: {e}"))?;
            if s.authorization_mode != mode {
                s.authorization_mode = mode;
                s.authorization_policy_version = s.authorization_policy_version.saturating_add(1);
            }
        }
        "companionshipLimits" => {
            let limits: CompanionshipLimits = serde_json::from_value(payload.value.clone())
                .map_err(|e| format!("invalid companionshipLimits: {e}"))?;
            limits.validate()?;
            s.companionship_limits = limits;
        }
        "reminderNotificationMode" => {
            let mode: ReminderNotificationMode = serde_json::from_value(payload.value.clone())
                .map_err(|e| format!("invalid reminderNotificationMode: {e}"))?;
            s.reminder_notification_mode = mode;
        }
        key @ ("notificationCompletionMode"
        | "notificationNeedsActionEnabled"
        | "notificationFailureEnabled"
        | "notificationSoundEnabled"
        | "notificationSound") => {
            update_notification_setting(&mut s, key, payload.value.clone())?;
        }
        "onboardingCompleted" => {
            s.onboarding_completed =
                serde_json::from_value(payload.value.clone()).map_err(|e| e.to_string())?;
        }
        "onboardingDismissed" => {
            s.onboarding_dismissed =
                serde_json::from_value(payload.value.clone()).map_err(|e| e.to_string())?;
        }
        "voiceTunnelConsentAccepted" => {
            let accepted: bool = serde_json::from_value(payload.value.clone())
                .map_err(|e| format!("invalid voiceTunnelConsentAccepted: {e}"))?;
            s.voice_tunnel_consent_accepted = accepted;
        }
        "immersiveMode" => {
            let enabled: bool = serde_json::from_value(payload.value.clone())
                .map_err(|e| format!("invalid immersiveMode: {e}"))?;
            s.immersive_mode = enabled;
        }
        "displayRecoveryProtectionEnabled" => {
            let enabled: bool = serde_json::from_value(payload.value.clone())
                .map_err(|e| format!("invalid displayRecoveryProtectionEnabled: {e}"))?;
            s.display_recovery_protection_enabled = enabled;
        }
        "chatModel" => {
            let model: ModelSelection = serde_json::from_value(payload.value.clone())
                .map_err(|e| format!("invalid chatModel: {e}"))?;
            validate_custom_selection(&s.model_connections, &model)?;
            s.chat_model = model;
        }
        "memoryModel" => {
            let model: ModelSelection = serde_json::from_value(payload.value.clone())
                .map_err(|e| format!("invalid memoryModel: {e}"))?;
            validate_custom_selection(&s.model_connections, &model)?;
            s.memory_model = model;
        }
        "deepseekModel" => {
            let model: DeepseekModel = serde_json::from_value(payload.value.clone())
                .map_err(|e| format!("invalid deepseekModel: {e}"))?;
            s.chat_model = model_selection_from_deepseek(model);
            event_key = "chatModel".to_string();
        }
        "deepseekMemoryModel" => {
            let model: DeepseekModel = serde_json::from_value(payload.value.clone())
                .map_err(|e| format!("invalid deepseekMemoryModel: {e}"))?;
            s.memory_model = model_selection_from_deepseek(model);
            event_key = "memoryModel".to_string();
        }
        "avatarModelId" => {
            let model_id: String = serde_json::from_value(payload.value.clone())
                .map_err(|e| format!("invalid avatarModelId: {e}"))?;
            s.avatar_model_id = model_id;
        }
        "petAvatarSize" => {
            let size: PetAvatarSize = serde_json::from_value(payload.value.clone())
                .map_err(|e| format!("invalid petAvatarSize: {e}"))?;
            s.pet_avatar_size = size;
        }
        "petActionBarPage" => {
            update_pet_action_bar_page(&mut s, payload.value.clone())?;
        }
        "avatarModelScalePercents" => {
            let scales: BTreeMap<String, u16> = serde_json::from_value(payload.value.clone())
                .map_err(|e| format!("invalid avatarModelScalePercents: {e}"))?;
            for (model_id, value) in &scales {
                validate_percent(
                    *value,
                    50,
                    200,
                    &format!("avatarModelScalePercents.{model_id}"),
                )?;
            }
            s.avatar_model_scale_percents = scales;
        }
        "petMiniScalePercent" => {
            let percent: u16 = serde_json::from_value(payload.value.clone())
                .map_err(|e| format!("invalid petMiniScalePercent: {e}"))?;
            s.pet_mini_scale_percent = validate_percent(percent, 25, 75, "petMiniScalePercent")?;
        }
        "petFrameRateLimit" => {
            update_pet_frame_rate_limit(&mut s, payload.value.clone())?;
        }
        "petDisplayMode" => {
            let mode: LegacyPetDisplayMode = serde_json::from_value(payload.value.clone())
                .map_err(|e| format!("invalid legacy petDisplayMode: {e}"))?;
            s.pet_avatar_size = match mode {
                LegacyPetDisplayMode::Normal => PetAvatarSize::Normal,
                LegacyPetDisplayMode::EdgeRecall => PetAvatarSize::Mini,
            };
            event_key = "petAvatarSize".to_string();
        }
        _ => return Err(format!("unknown setting key: {}", payload.key)),
    }

    persist_snapshot(&app, &current, &s)?;
    *current = s;
    let recovery_disabled = !current.display_recovery_protection_enabled;
    let mut receipt = publish_commit(&app, &current, &[&event_key]);

    if event_key == "displayRecoveryProtectionEnabled" && recovery_disabled {
        if let Err(error) = crate::pet_display_recovery::disable_protection(&app) {
            receipt.application_failed = true;
            log::warn!("pet display recovery: failed to apply disabled setting: {error}");
        }
    }

    if event_key == "backgroundOnlinePolicy" {
        request_power_policy_refresh(&app);
    }

    Ok(receipt)
}

fn commit_notification_sound(
    current: &mut Settings,
    source: NotificationSoundSource,
    persist: impl FnOnce(&Settings) -> Result<(), String>,
) -> Result<(), String> {
    let mut next = current.clone();
    next.notification_sound = source;
    persist(&next)?;
    *current = next;
    Ok(())
}

pub(crate) fn save_notification_sound(
    app: &AppHandle,
    state: &Arc<Mutex<Settings>>,
    source: NotificationSoundSource,
) -> Result<(), String> {
    let mut current = state.lock().map_err(|_| "设置不可用")?;
    let previous = current.clone();
    commit_notification_sound(&mut current, source, |next| {
        persist_snapshot(app, &previous, next)
    })?;
    publish_commit(app, &current, &["notificationSound"]);
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn update_preferences_are_independent_and_round_trip_for_legacy_settings() {
        let mut current: Settings = serde_json::from_str(r#"{"theme":"dark"}"#).unwrap();
        assert!(!current.app_auto_update);
        assert!(current.app_update_notify);
        let defaults = Settings::default();
        assert!(!defaults.app_auto_update);
        assert!(defaults.app_update_notify);

        let mut saved = serde_json::Value::Null;
        for (automatic, enabled, key, expected) in [
            (true, true, "appAutoUpdate", (true, true)),
            (false, false, "appUpdateNotify", (true, false)),
            (true, false, "appAutoUpdate", (false, false)),
        ] {
            let committed =
                commit_update_preference(&mut current, automatic, enabled, |_, next| {
                    saved = serde_json::json!(next);
                    Ok(())
                })
                .unwrap();
            assert_eq!(committed, Some(key));
            assert_eq!(saved[key], enabled);
            assert_eq!(saved["theme"], "dark");
            let restored: Settings = serde_json::from_value(saved.clone()).unwrap();
            assert_eq!(restored, current);
            assert_eq!(
                (restored.app_auto_update, restored.app_update_notify),
                expected
            );
            let receipt = notify_commit(&current, &[key], 3, |event| {
                assert_eq!(event["key"], key);
                assert_eq!(event["value"], enabled);
                assert_eq!(event["snapshot"][key], enabled);
                Err("window closed".into())
            });
            assert!(!receipt.notified);
            assert_eq!(receipt.snapshot.settings, current);
        }
        assert_eq!(
            commit_update_preference(&mut current, false, false, |_, _| panic!("no change")),
            Ok(None)
        );
    }

    #[test]
    fn failed_update_preference_save_preserves_both_values() {
        let mut current = Settings::default();
        let before = current.clone();
        for (automatic, enabled) in [(true, true), (false, false)] {
            let result = commit_update_preference(&mut current, automatic, enabled, |old, next| {
                assert_eq!(old, &before);
                assert_ne!(old, next);
                Err("settings_save_failed".into())
            });
            assert_eq!(result, Err("settings_save_failed".into()));
            assert_eq!(current, before);
        }
    }

    #[test]
    fn imported_settings_cannot_replace_local_update_preferences() {
        let mut incoming = Settings {
            theme: ThemeMode::Dark,
            app_auto_update: true,
            app_update_notify: false,
            ..Settings::default()
        };
        incoming.retain_local_update_preferences(&Settings::default());
        assert!(!incoming.app_auto_update);
        assert!(incoming.app_update_notify);
        assert_eq!(incoming.theme, ThemeMode::Dark);
    }

    #[test]
    fn missing_global_authorization_defaults_to_review_and_limits_are_bounded() {
        let mut value = serde_json::to_value(Settings::default()).unwrap();
        value.as_object_mut().unwrap().remove("authorizationMode");
        value.as_object_mut().unwrap().remove("companionshipLimits");
        let migrated: Settings = serde_json::from_value(value).unwrap();
        assert_eq!(migrated.authorization_mode, AuthorizationMode::AutoReview);
        assert!(migrated.companionship_limits.validate().is_ok());
        assert!(
            serde_json::from_value::<AuthorizationMode>(serde_json::json!("session_auto")).is_err()
        );
        let mut limits = CompanionshipLimits::default();
        limits.interval_minutes = 0;
        assert!(limits.validate().is_err());
        limits = CompanionshipLimits::default();
        limits.minimum_interval_minutes = limits.interval_minutes + 1;
        assert!(limits.validate().is_err());
    }

    #[test]
    fn failed_sound_save_preserves_all_current_settings() {
        let mut current = Settings::default();
        let previous = current.clone();
        let sound = NotificationSoundSource::Custom {
            asset_id: format!("{}.wav", "a".repeat(64)),
            name: "提醒.wav".into(),
        };
        assert!(commit_notification_sound(
            &mut current,
            sound.clone(),
            |_| Err("disk full".into())
        )
        .is_err());
        assert_eq!(current, previous);
        commit_notification_sound(&mut current, sound.clone(), |_| Ok(())).unwrap();
        assert_eq!(current.notification_sound, sound);
        let restored: Settings =
            serde_json::from_value(serde_json::to_value(&current).unwrap()).unwrap();
        assert_eq!(restored, current);
    }

    #[test]
    fn model_selection_preserves_custom_effort_and_legacy_default() {
        let legacy: ModelSelection =
            serde_json::from_value(serde_json::json!({"provider":"kimi","model":"kimi/kimi-k2.6"}))
                .unwrap();
        assert_eq!(legacy.reasoning_preset, None);
        let value = serde_json::json!({"provider":"custom","model":"custom/fixture/model","reasoningPreset":"effort:vendor-next"});
        let selection: ModelSelection = serde_json::from_value(value.clone()).unwrap();
        assert_eq!(serde_json::to_value(selection).unwrap(), value);
    }

    #[test]
    fn custom_model_selection_requires_current_directory_and_matching_provider() {
        let config =
            serde_json::json!({"connections":[{"id":"connection", "models":[{"id":"model"}]}]});
        let selection = ModelSelection {
            reasoning_preset: None,
            provider: ModelProvider::Custom,
            model: "custom/connection/model".into(),
        };
        assert!(validate_custom_selection(&config, &selection).is_ok());
        assert!(validate_custom_selection(&default_model_connections(), &selection).is_err());
        let wrong = ModelSelection {
            reasoning_preset: None,
            provider: ModelProvider::Deepseek,
            model: selection.model,
        };
        assert!(validate_custom_selection(&config, &wrong).is_err());
    }

    use std::time::{SystemTime, UNIX_EPOCH};

    fn temp_settings_dir(name: &str) -> PathBuf {
        let nonce = SystemTime::now()
            .duration_since(UNIX_EPOCH)
            .expect("time")
            .as_nanos();
        let dir = std::env::temp_dir().join(format!(
            "agent-friend-settings-{name}-{}-{nonce}",
            std::process::id()
        ));
        fs::create_dir_all(&dir).expect("create temp settings dir");
        dir
    }

    fn write_raw(path: &Path, raw: &str) {
        fs::create_dir_all(path.parent().expect("parent")).expect("create parent");
        fs::write(path, raw).expect("write raw settings");
    }

    #[test]
    fn first_model_fills_both_defaults_and_retains_matching_reasoning_preferences() {
        use FirstModelDefaults::{AwaitingModel, Settled};
        let initial = Settings::default();
        let mut settings = initial
            .next_first_model_defaults(&initial, AwaitingModel, None)
            .unwrap()
            .unwrap();
        let chat = settings.chat_model.clone();
        let memory = settings.memory_model.clone();
        let matching = settings
            .next_first_model_defaults(&settings, Settled, Some(&chat))
            .unwrap()
            .unwrap();
        assert_eq!(matching.memory_model, memory);
        let custom = ModelSelection {
            provider: ModelProvider::Custom,
            model: "custom/first/a".into(),
            reasoning_preset: None,
        };
        assert!(settings
            .next_first_model_defaults(&settings, Settled, Some(&custom))
            .is_err());
        assert_eq!(settings.chat_model, chat);
        settings.model_connections =
            serde_json::json!({"connections":[{"id":"first","models":[{"id":"a"}]}]});
        assert!(settings
            .next_first_model_defaults(&initial, Settled, Some(&custom))
            .is_err());
        let saved = settings
            .next_first_model_defaults(&settings, Settled, Some(&custom))
            .unwrap()
            .unwrap();
        assert_eq!(saved.chat_model, custom);
        assert_eq!(saved.memory_model, custom);
        let mut reopened: Settings =
            serde_json::from_value(serde_json::to_value(saved).unwrap()).unwrap();
        reopened.memory_model = memory;
        assert!(reopened
            .next_first_model_defaults(&reopened, Settled, Some(&chat))
            .unwrap()
            .is_none());
    }

    #[test]
    fn dismissing_onboarding_survives_reload_without_completing_setup() {
        let mut legacy = serde_json::to_value(Settings::default()).unwrap();
        legacy
            .as_object_mut()
            .unwrap()
            .remove("onboardingDismissed");
        let mut settings: Settings = serde_json::from_value(legacy).unwrap();
        assert!(!settings.onboarding_dismissed);
        settings.onboarding_dismissed = true;
        let saved = serde_json::to_value(settings).unwrap();
        assert_eq!(saved["onboardingDismissed"], true);
        let reopened: Settings = serde_json::from_value(saved).unwrap();
        assert!(reopened.onboarding_dismissed);
        assert!(!reopened.onboarding_completed);
    }

    #[test]
    fn onboarding_only_stays_complete_when_explicitly_saved() {
        let fresh = Settings::default();
        assert!(!fresh.onboarding_completed);
        let mut stored = serde_json::to_value(fresh).unwrap();
        stored
            .as_object_mut()
            .unwrap()
            .remove("onboardingCompleted");
        assert!(
            !serde_json::from_value::<Settings>(stored.clone())
                .unwrap()
                .onboarding_completed
        );
        stored["onboardingCompleted"] = serde_json::json!(true);
        assert!(
            serde_json::from_value::<Settings>(stored)
                .unwrap()
                .onboarding_completed
        );
    }

    #[test]
    fn action_bar_page_defaults_to_zero_for_existing_settings() {
        assert_eq!(Settings::default().pet_action_bar_page, 0);
        for raw in [r#"{"theme":"dark"}"#, r#"{"settings":{"theme":"dark"}}"#] {
            let (settings, _) =
                parse_settings(raw, Path::new("settings.json")).expect("legacy settings");
            assert_eq!(settings.pet_action_bar_page, 0);
            assert_eq!(settings.theme, ThemeMode::Dark);
            assert_eq!(
                serde_json::to_value(settings).unwrap()["petActionBarPage"],
                0
            );
        }
    }

    #[test]
    fn action_bar_page_updates_round_trip_without_a_layout_specific_limit() {
        let dir = temp_settings_dir("action-bar-page");
        let path = dir.join("settings.json");
        let mut settings = Settings::default();
        for page in [0, 2, 100, u32::MAX] {
            update_pet_action_bar_page(&mut settings, serde_json::json!(page))
                .expect("update page");
            assert_eq!(settings.pet_action_bar_page, page);
            write_settings_file(&path, &settings).expect("save");
            let restored = read_settings_file(&path).expect("read saved settings");
            assert_eq!(restored, settings);
            assert!(build_init_script(&restored).contains(&format!("\"petActionBarPage\":{page}")));
        }
        fs::remove_dir_all(dir).expect("cleanup");
    }

    #[test]
    fn invalid_action_bar_pages_are_rejected_without_changing_current_settings() {
        let mut settings = Settings {
            pet_action_bar_page: 2,
            ..Settings::default()
        };
        let previous = settings.clone();
        for value in [
            serde_json::json!(-1),
            serde_json::json!(1.5),
            serde_json::json!(1.0),
            serde_json::json!(u64::from(u32::MAX) + 1),
            serde_json::json!("2"),
            serde_json::json!(true),
            serde_json::json!(null),
            serde_json::json!([]),
            serde_json::json!({}),
        ] {
            let error =
                update_pet_action_bar_page(&mut settings, value.clone()).expect_err("invalid page");
            assert!(error.starts_with("invalid petActionBarPage:"));
            assert_eq!(settings, previous);
            let raw = serde_json::json!({"settings":{"theme":"dark","petActionBarPage":value}})
                .to_string();
            assert!(parse_settings(&raw, Path::new("settings.json")).is_err());
        }
    }

    #[test]
    fn notification_defaults_are_compatible_with_existing_settings() {
        let (settings, _) = parse_settings(
            r#"{"settings":{"theme":"dark"}}"#,
            Path::new("settings.json"),
        )
        .expect("legacy settings parse");
        assert_eq!(
            settings.notification_completion_mode,
            NotificationCompletionMode::WhenNotViewing
        );
        assert!(settings.notification_needs_action_enabled);
        assert!(settings.notification_failure_enabled);
        assert!(settings.notification_sound_enabled);
        assert_eq!(
            settings.notification_sound,
            NotificationSoundSource::default()
        );
        let value = serde_json::to_value(settings).expect("serialize");
        assert_eq!(value["notificationCompletionMode"], "whenNotViewing");
        assert_eq!(
            value["notificationSound"],
            serde_json::json!({"kind":"default"})
        );
    }

    #[test]
    fn notification_setting_updates_persist_in_canonical_snapshot() {
        let dir = temp_settings_dir("notification-settings");
        let path = dir.join("settings.json");
        let mut settings = Settings::default();
        for (key, value) in [
            ("notificationCompletionMode", serde_json::json!("always")),
            ("notificationNeedsActionEnabled", serde_json::json!(false)),
            ("notificationFailureEnabled", serde_json::json!(false)),
            ("notificationSoundEnabled", serde_json::json!(false)),
            ("notificationSound", serde_json::json!({"kind":"default"})),
        ] {
            update_notification_setting(&mut settings, key, value).expect("update");
        }
        write_settings_file(&path, &settings).expect("save");
        let restored = read_settings_file(&path).expect("read saved settings");
        assert_eq!(restored, settings);
        assert_eq!(
            restored.notification_completion_mode,
            NotificationCompletionMode::Always
        );
        assert!(!restored.notification_needs_action_enabled);
        assert!(!restored.notification_failure_enabled);
        assert!(!restored.notification_sound_enabled);
        assert_eq!(
            restored.notification_sound,
            NotificationSoundSource::default()
        );
        fs::remove_dir_all(dir).expect("cleanup");
    }

    #[test]
    fn invalid_notification_settings_do_not_change_current_values() {
        let mut settings = Settings::default();
        for (key, value) in [
            ("notificationCompletionMode", serde_json::json!("sometimes")),
            ("notificationNeedsActionEnabled", serde_json::json!("true")),
            ("notificationFailureEnabled", serde_json::json!(1)),
            ("notificationSoundEnabled", serde_json::json!(null)),
            (
                "notificationSound",
                serde_json::json!({"kind":"file","path":"sound.wav"}),
            ),
            ("notificationSound", serde_json::json!("default")),
            (
                "notificationSound",
                serde_json::json!({"kind":"default","path":"sound.wav"}),
            ),
        ] {
            assert!(update_notification_setting(&mut settings, key, value).is_err());
            assert_eq!(settings, Settings::default());
        }
    }

    #[test]
    fn saved_snapshot_survives_broadcast_failure_and_covers_all_fields() {
        let current = Settings {
            theme: ThemeMode::Dark,
            authorization_policy_version: 8,
            ..Settings::default()
        };
        let mut sent = Vec::new();
        let receipt = notify_commit(&current, &["chatModel", "memoryModel"], 13, |payload| {
            sent.push(payload);
            if sent.len() == 1 {
                Err("window closed".into())
            } else {
                Ok(())
            }
        });
        let result = serde_json::json!(receipt);
        assert_eq!(result["notified"], false);
        assert_eq!(result["snapshot"]["settingsRevision"], 13);
        assert_eq!(result["snapshot"]["authorizationPolicyVersion"], 8);
        assert_eq!(result["snapshot"]["theme"], "dark");
        assert_eq!(sent.len(), 2);
        assert_eq!(sent[0]["snapshot"], sent[1]["snapshot"]);
        assert_eq!(sent[1]["snapshot"], result["snapshot"]);
        assert_eq!(sent[1]["value"], result["snapshot"]["memoryModel"]);
        assert!(serde_json::json!(current).get("settingsRevision").is_none());
    }

    #[test]
    fn empty_plugin_store_with_a_credential_journal_is_a_valid_first_launch() {
        let path = Path::new("settings.json");
        for raw in [r#"{}"#, r#"{"modelConnectionPendingCredentials":[]}"#] {
            assert_eq!(parse_settings(raw, path).unwrap().0, Settings::default());
        }
        for raw in [
            r#"{"settings":{}}"#,
            r#"{"modelConnectionPendingCredentials":"oops"}"#,
            r#"{"modelConnectionPendingCredentials":[123],"settings":{"theme":"light"}}"#,
            r#"{"modelConnectionPendingCredentials":[],"unrecognized":42}"#,
        ] {
            assert!(parse_settings(raw, path).is_err());
        }
    }

    #[test]
    fn invalid_or_unreadable_settings_never_fall_back_or_migrate() {
        let dir = temp_settings_dir("unreadable-settings");
        let canonical = dir.join("settings.json");
        let legacy = dir.join("legacy.json");
        write_raw(&legacy, r#"{"settings":{"theme":"dark"}}"#);
        write_raw(&canonical, "{");
        let check = || {
            assert!(
                finish_loading(load_from_paths(&canonical, Some(&legacy)), |_| {
                    panic!("invalid settings must never be overwritten")
                })
                .is_err()
            );
        };
        check();
        assert_eq!(fs::read_to_string(&canonical).unwrap(), "{");
        fs::remove_file(&canonical).unwrap();
        fs::create_dir(&canonical).unwrap();
        check();
        fs::remove_dir(&canonical).unwrap();
        write_raw(&legacy, "invalid legacy");
        check();
        assert!(!canonical.exists());
        fs::remove_dir_all(dir).unwrap();
    }

    #[test]
    fn load_from_paths_reads_legacy_local_and_migrates_to_canonical() {
        let dir = temp_settings_dir("legacy-migration");
        let canonical = dir.join("roaming").join("settings.json");
        let legacy = dir.join("local").join("settings.json");
        write_raw(
            &legacy,
            r#"{
  "settings": {
    "theme": "dark",
    "voiceTunnelConsentAccepted": true
  }
}"#,
        );

        let loaded = load_from_paths(&canonical, Some(&legacy));
        assert!(
            !canonical.exists(),
            "bootstrap must not migrate while recovery is pending"
        );
        let loaded = finish_loading(loaded, |next| write_settings_file(&canonical, next)).unwrap();

        assert_eq!(loaded.source, SettingsLoadSource::LegacyLocal);
        assert_eq!(loaded.path, Some(legacy));
        assert_eq!(loaded.settings.theme, ThemeMode::Dark);
        assert!(loaded.settings.voice_tunnel_consent_accepted);
        assert_eq!(loaded.settings.avatar_model_id, default_avatar_model_id());
        let migrated = read_settings_file(&canonical).expect("read migrated canonical");
        assert_eq!(migrated, loaded.settings);

        fs::remove_dir_all(dir).expect("cleanup");
    }

    #[test]
    fn load_from_paths_prefers_canonical_over_legacy() {
        let dir = temp_settings_dir("canonical-first");
        let canonical = dir.join("roaming").join("settings.json");
        let legacy = dir.join("local").join("settings.json");
        write_raw(
            &canonical,
            r#"{
  "settings": {
    "theme": "light",
    "voiceTunnelConsentAccepted": true
  }
}"#,
        );
        write_raw(
            &legacy,
            r#"{
  "settings": {
    "theme": "dark",
    "voiceTunnelConsentAccepted": false
  }
}"#,
        );

        let loaded = load_from_paths(&canonical, Some(&legacy)).unwrap();

        assert_eq!(loaded.source, SettingsLoadSource::Canonical);
        assert_eq!(loaded.path, Some(canonical));
        assert_eq!(loaded.settings.theme, ThemeMode::Light);
        assert!(loaded.settings.voice_tunnel_consent_accepted);

        fs::remove_dir_all(dir).expect("cleanup");
    }

    #[test]
    fn load_from_paths_returns_default_when_no_store_exists() {
        let dir = temp_settings_dir("missing");
        let loaded = load_from_paths(
            &dir.join("roaming").join("settings.json"),
            Some(&dir.join("local").join("settings.json")),
        )
        .unwrap();

        assert_eq!(loaded.source, SettingsLoadSource::Default);
        assert_eq!(loaded.settings, Settings::default());

        fs::remove_dir_all(dir).expect("cleanup");
    }

    #[test]
    fn product_defaults_use_deepseek_flash_with_max_reasoning_for_memory() {
        let settings = Settings::default();

        assert_eq!(settings.chat_model.provider, ModelProvider::Deepseek);
        assert_eq!(settings.chat_model.model, "deepseek/deepseek-flash");
        assert_eq!(settings.memory_model.provider, ModelProvider::Deepseek);
        assert_eq!(settings.memory_model.model, "deepseek/deepseek-flash");
        assert_eq!(
            settings.memory_model.reasoning_preset.as_deref(),
            Some("max")
        );
    }

    #[test]
    fn default_background_online_policy_follows_system() {
        assert_eq!(
            Settings::default().background_online_policy,
            BackgroundOnlinePolicy::FollowSystem
        );
    }

    #[test]
    fn default_immersive_mode_is_enabled() {
        assert!(Settings::default().immersive_mode);
    }

    #[test]
    fn display_recovery_protection_defaults_to_disabled() {
        assert!(!Settings::default().display_recovery_protection_enabled);
    }

    #[test]
    fn missing_display_recovery_protection_in_legacy_settings_defaults_to_disabled() {
        let dir = temp_settings_dir("display-recovery-default");
        let path = dir.join("settings.json");
        write_raw(&path, r#"{"settings":{"theme":"light"}}"#);

        let settings = read_settings_file(&path).expect("read settings");

        assert!(!settings.display_recovery_protection_enabled);
        fs::remove_dir_all(dir).expect("cleanup");
    }

    #[test]
    fn missing_immersive_mode_in_legacy_settings_defaults_to_enabled() {
        let dir = temp_settings_dir("immersive-mode-default");
        let path = dir.join("settings.json");
        write_raw(&path, r#"{"settings":{"theme":"light"}}"#);

        let settings = read_settings_file(&path).expect("read settings");

        assert!(settings.immersive_mode);
        fs::remove_dir_all(dir).expect("cleanup");
    }

    #[test]
    fn explicit_transparent_mode_round_trips() {
        let dir = temp_settings_dir("immersive-mode-false");
        let path = dir.join("settings.json");
        write_raw(
            &path,
            r#"{"settings":{"theme":"light","immersiveMode":false}}"#,
        );

        let settings = read_settings_file(&path).expect("read settings");

        assert!(!settings.immersive_mode);
        assert!(serde_json::to_string(&settings)
            .expect("serialize settings")
            .contains(r#""immersiveMode":false"#));
        fs::remove_dir_all(dir).expect("cleanup");
    }

    #[test]
    fn reminder_notification_mode_defaults_to_smart_and_all_round_trips() {
        let dir = temp_settings_dir("reminder-notification-mode");
        let legacy = dir.join("legacy.json");
        write_raw(&legacy, r#"{"settings":{"theme":"light"}}"#);
        assert_eq!(
            read_settings_file(&legacy)
                .expect("read legacy settings")
                .reminder_notification_mode,
            ReminderNotificationMode::Smart
        );

        let all = dir.join("all.json");
        write_raw(
            &all,
            r#"{"settings":{"theme":"light","reminderNotificationMode":"all"}}"#,
        );
        let settings = read_settings_file(&all).expect("read all settings");
        assert_eq!(
            settings.reminder_notification_mode,
            ReminderNotificationMode::All
        );
        assert!(serde_json::to_string(&settings)
            .expect("serialize settings")
            .contains(r#""reminderNotificationMode":"all""#));
        fs::remove_dir_all(dir).expect("cleanup");
    }

    #[test]
    fn default_avatar_model_id_uses_builtin_hiyori() {
        let settings = Settings::default();

        assert_eq!(settings.avatar_model_id, "builtin:live2d:hiyori");
    }

    #[test]
    fn default_pet_avatar_size_is_normal() {
        let settings = Settings::default();

        assert_eq!(settings.pet_avatar_size, PetAvatarSize::Normal);
    }

    #[test]
    fn default_avatar_scales_are_normal_and_half_size() {
        let settings = Settings::default();

        assert!(settings.avatar_model_scale_percents.is_empty());
        assert_eq!(settings.pet_mini_scale_percent, 50);
    }

    #[test]
    fn pet_frame_rate_defaults_and_round_trips_custom_and_uncapped_values() {
        assert_eq!(Settings::default().pet_frame_rate_limit, 60);
        let dir = temp_settings_dir("pet-frame-rate");
        let path = dir.join("settings.json");
        write_raw(&path, r#"{"settings":{"theme":"dark"}}"#);
        let mut settings = read_settings_file(&path).expect("legacy settings");
        assert_eq!(settings.pet_frame_rate_limit, 60);
        for limit in [0, 1, 15, 30, 45, 60, 120, 144, u32::MAX] {
            update_pet_frame_rate_limit(&mut settings, serde_json::json!(limit)).unwrap();
            write_settings_file(&path, &settings).unwrap();
            let restored = read_settings_file(&path).unwrap();
            assert_eq!(restored.pet_frame_rate_limit, limit);
            assert!(
                build_init_script(&restored).contains(&format!("\"petFrameRateLimit\":{limit}"))
            );
        }
        fs::remove_dir_all(dir).expect("cleanup");
    }

    #[test]
    fn invalid_pet_frame_rate_rejects_the_write_and_preserves_the_limit() {
        let mut settings = Settings::default();
        for invalid in [
            serde_json::json!(-1),
            serde_json::json!(59.5),
            serde_json::json!(u64::from(u32::MAX) + 1),
            serde_json::json!("60"),
            serde_json::json!(true),
            serde_json::json!(null),
        ] {
            assert!(update_pet_frame_rate_limit(&mut settings, invalid).is_err());
            assert_eq!(settings.pet_frame_rate_limit, 60);
        }
    }

    #[test]
    fn scale_percent_validation_uses_product_ranges_with_one_percent_steps() {
        assert_eq!(validate_percent(50, 50, 200, "model"), Ok(50));
        assert_eq!(validate_percent(51, 50, 200, "model"), Ok(51));
        assert_eq!(validate_percent(200, 50, 200, "model"), Ok(200));
        assert!(validate_percent(49, 50, 200, "model").is_err());
        assert_eq!(validate_percent(25, 25, 75, "mini"), Ok(25));
        assert_eq!(validate_percent(26, 25, 75, "mini"), Ok(26));
        assert!(validate_percent(80, 25, 75, "mini").is_err());
    }

    #[test]
    fn parse_settings_preserves_pet_avatar_size() {
        let dir = temp_settings_dir("pet-avatar-size");
        let path = dir.join("settings.json");
        write_raw(
            &path,
            r#"{
  "settings": {
    "theme": "light",
    "petAvatarSize": "mini"
  }
}"#,
        );

        let settings = read_settings_file(&path).expect("read settings");

        assert_eq!(settings.pet_avatar_size, PetAvatarSize::Mini);
        fs::remove_dir_all(dir).expect("cleanup");
    }

    #[test]
    fn load_from_paths_migrates_legacy_edge_recall_to_mini_avatar_size() {
        let dir = temp_settings_dir("pet-avatar-size-legacy-edge");
        let canonical = dir.join("settings.json");
        write_raw(
            &canonical,
            r#"{
  "settings": {
    "theme": "light",
    "petDisplayMode": "edgeRecall"
  }
}"#,
        );

        let loaded = finish_loading(load_from_paths(&canonical, None), |next| {
            write_settings_file(&canonical, next)
        })
        .unwrap();

        assert_eq!(loaded.settings.pet_avatar_size, PetAvatarSize::Mini);
        let migrated = fs::read_to_string(&canonical).expect("read migrated");
        assert!(migrated.contains("\"petAvatarSize\": \"mini\""));
        assert!(!migrated.contains("petDisplayMode"));
        fs::remove_dir_all(dir).expect("cleanup");
    }

    #[test]
    fn migrate_deepseek_memory_model_fills_missing_legacy_value() {
        let mut settings = Settings::default();

        let changed = migrate_deepseek_memory_model(
            &mut settings,
            SettingsPresence {
                memory_model: false,
                ..SettingsPresence::default()
            },
            Some(DeepseekModel::Flash),
        );

        assert!(changed);
        assert_eq!(
            settings.memory_model,
            model_selection_from_deepseek(DeepseekModel::Flash)
        );
    }

    #[test]
    fn migrate_deepseek_memory_model_does_not_override_existing_setting() {
        let mut settings = Settings {
            memory_model: model_selection_from_deepseek(DeepseekModel::Pro),
            ..Settings::default()
        };

        let changed = migrate_deepseek_memory_model(
            &mut settings,
            SettingsPresence {
                memory_model: true,
                ..SettingsPresence::default()
            },
            Some(DeepseekModel::Flash),
        );

        assert!(!changed);
        assert_eq!(
            settings.memory_model,
            model_selection_from_deepseek(DeepseekModel::Pro)
        );
    }

    #[test]
    fn parse_settings_migrates_legacy_deepseek_models() {
        let dir = temp_settings_dir("legacy-deepseek-models");
        let canonical = dir.join("settings.json");
        write_raw(
            &canonical,
            r#"{
  "settings": {
    "theme": "light",
    "deepseekModel": "deepseek/deepseek-v4-pro",
    "deepseekMemoryModel": "deepseek/deepseek-v4-flash"
  }
}"#,
        );

        let loaded = finish_loading(load_from_paths(&canonical, None), |next| {
            write_settings_file(&canonical, next)
        })
        .unwrap();

        assert_eq!(
            loaded.settings.chat_model,
            model_selection_from_deepseek(DeepseekModel::Pro)
        );
        assert_eq!(
            loaded.settings.memory_model,
            model_selection_from_deepseek(DeepseekModel::Flash)
        );
        let migrated = fs::read_to_string(&canonical).expect("read migrated");
        assert!(migrated.contains("\"chatModel\""));
        assert!(migrated.contains("\"memoryModel\""));
        assert!(!migrated.contains("deepseekModel"));
        assert!(!migrated.contains("deepseekMemoryModel"));
        fs::remove_dir_all(dir).expect("cleanup");
    }

    #[test]
    fn reads_shared_provider_aware_desktop_settings_fixture() {
        let fixture = PathBuf::from(env!("CARGO_MANIFEST_DIR"))
            .join("..")
            .join("..")
            .join("runtime_config")
            .join("tests")
            .join("fixtures")
            .join("desktop-settings-provider-aware.json");

        let settings = read_settings_file(&fixture).expect("read shared settings fixture");

        assert_eq!(settings.theme, ThemeMode::Dark);
        assert!(settings.voice_tunnel_consent_accepted);
        assert_eq!(settings.chat_model.provider, ModelProvider::Kimi);
        assert_eq!(settings.chat_model.model, "kimi/kimi-k2.7-code-highspeed");
        assert_eq!(settings.memory_model.provider, ModelProvider::Deepseek);
        assert_eq!(settings.memory_model.model, "deepseek/deepseek-v4-pro");
        assert_eq!(
            settings.avatar_model_id,
            "builtin:spine:ark-models:2025_shu"
        );
        assert_eq!(settings.pet_avatar_size, PetAvatarSize::Mini);
    }
}

/// 028 · settings facade plugin。
/// js_init_script 在 lib.rs 构造 plugin 时由外部传入（启动期同步读盘后拼接）。
/// command 直接注册到 app 级 invoke_handler，避免自定义 plugin 权限文件开销。
pub fn init<R: Runtime>(js_init_script: String) -> TauriPlugin<R> {
    PluginBuilder::new("agent-friend-settings")
        .js_init_script(js_init_script)
        .build()
}

#[cfg(test)]
mod init_script_tests {
    use super::{build_init_script, Settings, ThemeMode};

    #[test]
    fn build_init_script_injects_settings_snapshot() {
        let script = build_init_script(&Settings {
            theme: ThemeMode::Dark,
            ..Settings::default()
        });

        assert!(script.contains("window.__AGENT_FRIEND_SETTINGS__"));
        assert!(script.contains(r#""theme":"dark""#));
    }

    #[test]
    fn build_init_script_does_not_mutate_dom_theme() {
        let script = build_init_script(&Settings {
            theme: ThemeMode::Light,
            ..Settings::default()
        });

        assert!(!script.contains("document.documentElement.setAttribute('theme'"));
        assert!(!script.contains("theme-mode"));
    }

    #[test]
    fn build_init_script_injects_avatar_model_and_pet_avatar_size() {
        let script = build_init_script(&Settings {
            avatar_model_id: "builtin:spine:ark-models:103_angel".to_string(),
            pet_avatar_size: super::PetAvatarSize::Mini,
            ..Settings::default()
        });

        assert!(script.contains("\"avatarModelId\":\"builtin:spine:ark-models:103_angel\""));
        assert!(script.contains("\"petAvatarSize\":\"mini\""));
        assert!(!script.contains("petDisplayMode"));
    }
}
