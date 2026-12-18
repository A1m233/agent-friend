use serde::{Deserialize, Deserializer, Serialize};
use serde_json::Value;
use std::collections::HashMap;
use tauri::{AppHandle, Runtime};
use tauri_plugin_store::StoreExt;

use crate::paths;

const CHAT_UI_KEY: &str = "chatUi";
const PET_UI_KEY: &str = "petUi";
const MIGRATION_RESULT_KEY: &str = "migrationResult";

// Load errors are ignored when the plugin opens a store, and open stores are
// saved again on Exit. Check the file independently, serialize each complete
// mutation and release the resource while the caller still holds admission.
static UI_ACCESS: std::sync::Mutex<()> = std::sync::Mutex::new(());

fn read_ui_file(path: &std::path::Path) -> Result<HashMap<String, Value>, String> {
    match std::fs::read(path) {
        Ok(bytes) => serde_json::from_slice(&bytes).map_err(|_| "ui_state_invalid".into()),
        Err(e) if e.kind() == std::io::ErrorKind::NotFound => Ok(HashMap::new()),
        Err(_) => Err("ui_state_read_failed".into()),
    }
}

pub(crate) fn read_ui_value<R: Runtime>(
    app: &AppHandle<R>,
    key: &str,
) -> Result<Option<Value>, String> {
    let _lock = UI_ACCESS.lock().map_err(|_| "ui_state_lock_failed")?;
    let path = tauri_plugin_store::resolve_store_path(app, paths::UI_STATE_STORE_PATH)
        .map_err(|e| e.to_string())?;
    Ok(read_ui_file(&path)?.remove(key))
}

fn update_ui_value<R: Runtime>(
    app: &AppHandle<R>,
    key: &str,
    update: impl FnOnce(Option<Value>) -> Result<Option<Value>, String>,
) -> Result<(), String> {
    let _lock = UI_ACCESS.lock().map_err(|_| "ui_state_lock_failed")?;
    let path = tauri_plugin_store::resolve_store_path(app, paths::UI_STATE_STORE_PATH)
        .map_err(|e| e.to_string())?;
    let original = read_ui_file(&path)?;
    let next = update(original.get(key).cloned())?;
    if original.get(key) == next.as_ref() {
        return Ok(());
    }
    let store = app
        .store_builder(paths::UI_STATE_STORE_PATH)
        .disable_auto_save()
        .build()
        .map_err(|e| e.to_string())?;
    if store.entries().into_iter().collect::<HashMap<_, _>>() != original {
        store.close_resource();
        return Err("ui_state_changed".into());
    }
    if let Some(value) = next {
        store.set(key, value);
    } else {
        store.delete(key);
    }
    let result = store.save().map_err(|e| e.to_string());
    store.close_resource();
    result
}

#[derive(Serialize, Deserialize, Clone, Debug, Default, PartialEq, Eq)]
#[serde(rename_all = "camelCase")]
pub struct ChatUiPersistence {
    pub last_chat_session_id: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub last_chat_session_created_at: Option<String>,
}

#[derive(Serialize, Deserialize, Clone, Debug, PartialEq)]
#[serde(rename_all = "camelCase")]
pub struct PetPointPersistence {
    pub x: f64,
    pub y: f64,
}

#[derive(Serialize, Deserialize, Clone, Debug, PartialEq)]
#[serde(rename_all = "camelCase")]
pub struct PetMonitorSnapshotPersistence {
    pub x: i32,
    pub y: i32,
    pub width: u32,
    pub height: u32,
    #[serde(default)]
    pub scale_milli: Option<i32>,
}

#[derive(Serialize, Deserialize, Clone, Debug, PartialEq)]
#[serde(rename_all = "camelCase")]
pub struct PetMonitorRelativeAnchorPersistence {
    pub monitor: PetMonitorSnapshotPersistence,
    pub relative_anchor: PetPointPersistence,
}

#[derive(Serialize, Deserialize, Clone, Copy, Debug, Default, PartialEq, Eq)]
#[serde(rename_all = "lowercase")]
pub enum PetFacingPersistence {
    Left,
    #[default]
    Right,
}

fn deserialize_pet_facing<'de, D>(deserializer: D) -> Result<PetFacingPersistence, D::Error>
where
    D: Deserializer<'de>,
{
    let value = serde_json::Value::deserialize(deserializer)?;
    Ok(match value.as_str() {
        Some("left") => PetFacingPersistence::Left,
        _ => PetFacingPersistence::Right,
    })
}

#[derive(Serialize, Deserialize, Clone, Debug, Default, PartialEq)]
#[serde(rename_all = "camelCase")]
pub struct PetUiPersistence {
    pub anchor: Option<PetMonitorRelativeAnchorPersistence>,
    #[serde(default, deserialize_with = "deserialize_pet_facing")]
    pub facing: PetFacingPersistence,
}

#[derive(Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct SetLastChatSessionPayload {
    pub session_id: Option<String>,
    pub created_at: Option<String>,
}

#[derive(Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct SetPetMonitorAnchorPayload {
    pub anchor: Option<PetMonitorRelativeAnchorPersistence>,
}

#[derive(Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct SetPetFacingPayload {
    pub facing: PetFacingPersistence,
}

fn normalize_session_id(value: Option<String>) -> Option<String> {
    value
        .map(|v| v.trim().to_string())
        .filter(|v| !v.is_empty())
}

fn parse_chat_ui(value: Option<serde_json::Value>) -> Result<ChatUiPersistence, String> {
    let Some(value) = value else {
        return Ok(ChatUiPersistence::default());
    };

    let mut state: ChatUiPersistence =
        serde_json::from_value(value).map_err(|e| format!("ui-state: parse chatUi failed: {e}"))?;
    state.last_chat_session_id = normalize_session_id(state.last_chat_session_id);
    if state.last_chat_session_id.is_none() {
        state.last_chat_session_created_at = None;
    }
    Ok(state)
}

fn parse_pet_ui(value: Option<serde_json::Value>) -> Result<PetUiPersistence, String> {
    let Some(value) = value else {
        return Ok(PetUiPersistence::default());
    };

    serde_json::from_value(value).map_err(|e| format!("ui-state: parse petUi failed: {e}"))
}

fn update_pet_monitor_anchor(
    mut state: PetUiPersistence,
    anchor: Option<PetMonitorRelativeAnchorPersistence>,
) -> PetUiPersistence {
    state.anchor = anchor;
    state
}

fn update_pet_facing(
    mut state: PetUiPersistence,
    facing: PetFacingPersistence,
) -> PetUiPersistence {
    state.facing = facing;
    state
}

#[tauri::command]
pub fn get_chat_ui_persistence<R: Runtime>(app: AppHandle<R>) -> Result<ChatUiPersistence, String> {
    parse_chat_ui(read_ui_value(&app, CHAT_UI_KEY)?)
}

#[tauri::command]
pub fn set_last_chat_session_id<R: Runtime>(
    app: AppHandle<R>,
    payload: SetLastChatSessionPayload,
) -> Result<(), String> {
    let _permit = crate::maintenance::admit()?;
    let id = normalize_session_id(payload.session_id);
    let created_at = id.as_ref().and(payload.created_at);
    let state = ChatUiPersistence {
        last_chat_session_id: id,
        last_chat_session_created_at: created_at,
    };
    write_chat_ui(&app, state)
}

#[tauri::command]
pub fn get_pet_ui_persistence<R: Runtime>(app: AppHandle<R>) -> Result<PetUiPersistence, String> {
    parse_pet_ui(read_ui_value(&app, PET_UI_KEY)?)
}

#[tauri::command]
pub fn set_pet_monitor_anchor<R: Runtime>(
    app: AppHandle<R>,
    payload: SetPetMonitorAnchorPayload,
) -> Result<(), String> {
    // All three commands save the same file, including the selected chat.
    let _permit = crate::maintenance::admit()?;
    update_ui_value(&app, PET_UI_KEY, |previous| {
        let state = update_pet_monitor_anchor(parse_pet_ui(previous)?, payload.anchor);
        serde_json::to_value(state)
            .map(Some)
            .map_err(|e| e.to_string())
    })
}

#[tauri::command]
pub fn set_pet_facing<R: Runtime>(
    app: AppHandle<R>,
    payload: SetPetFacingPayload,
) -> Result<(), String> {
    let _permit = crate::maintenance::admit()?;
    update_ui_value(&app, PET_UI_KEY, |previous| {
        let state = update_pet_facing(parse_pet_ui(previous)?, payload.facing);
        serde_json::to_value(state)
            .map(Some)
            .map_err(|e| e.to_string())
    })
}

pub fn migration_snapshot<R: Runtime>(app: &AppHandle<R>) -> Result<ChatUiPersistence, String> {
    parse_chat_ui(read_ui_value(app, CHAT_UI_KEY)?)
}

pub fn migration_replace<R: Runtime>(
    app: &AppHandle<R>,
    state: ChatUiPersistence,
) -> Result<(), String> {
    migration_restore(app, normalize_imported_selection(state)?)
}

pub(crate) fn normalize_imported_selection(
    state: ChatUiPersistence,
) -> Result<ChatUiPersistence, String> {
    selection_for_directory(state, &paths::user_data_dir().join("sessions"))
}

fn selection_for_directory(
    state: ChatUiPersistence,
    directory: &std::path::Path,
) -> Result<ChatUiPersistence, String> {
    let Some(session_id) = state.last_chat_session_id.as_deref() else {
        return Ok(ChatUiPersistence::default());
    };
    let read_error = |e| format!("migration_session_directory_read_failed: {e}");
    match std::fs::symlink_metadata(directory) {
        Ok(metadata) if metadata.is_dir() => {}
        Ok(_) => return Err("migration_session_directory_invalid".into()),
        Err(e) if e.kind() == std::io::ErrorKind::NotFound => {
            return Ok(ChatUiPersistence::default());
        }
        Err(e) => return Err(read_error(e)),
    }
    let target = std::ffi::OsString::from(format!("{session_id}.jsonl"));
    for entry in std::fs::read_dir(directory).map_err(read_error)? {
        let entry = entry.map_err(read_error)?;
        if entry.file_name() == target {
            if !entry.file_type().map_err(read_error)?.is_file() {
                return Err("migration_session_not_file".into());
            }
            return Ok(state);
        }
    }
    Ok(ChatUiPersistence::default())
}

/// A rollback restores the exact pre-operation selection, even if it was
/// already stale. Only a newly imported selection is filtered by file name.
pub(crate) fn migration_restore<R: Runtime>(
    app: &AppHandle<R>,
    state: ChatUiPersistence,
) -> Result<(), String> {
    write_chat_ui(app, state)
}

fn write_chat_ui<R: Runtime>(app: &AppHandle<R>, state: ChatUiPersistence) -> Result<(), String> {
    update_ui_value(app, CHAT_UI_KEY, |previous| {
        parse_chat_ui(previous)?;
        serde_json::to_value(state)
            .map(Some)
            .map_err(|e| e.to_string())
    })
}

pub fn migration_result<R: Runtime>(
    app: &AppHandle<R>,
) -> Result<Option<serde_json::Value>, String> {
    read_ui_value(app, MIGRATION_RESULT_KEY)
}

pub fn set_migration_result<R: Runtime>(
    app: &AppHandle<R>,
    result: serde_json::Value,
) -> Result<(), String> {
    update_ui_value(app, MIGRATION_RESULT_KEY, |_| Ok(Some(result)))
}

pub fn clear_migration_result<R: Runtime>(app: &AppHandle<R>) -> Result<(), String> {
    let _permit = crate::maintenance::admit()?;
    update_ui_value(app, MIGRATION_RESULT_KEY, |_| Ok(None))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn normalize_session_id_trims_and_drops_empty_values() {
        assert_eq!(
            normalize_session_id(Some(" sid ".to_string())),
            Some("sid".to_string())
        );
        assert_eq!(normalize_session_id(Some("   ".to_string())), None);
        assert_eq!(normalize_session_id(None), None);
    }

    #[test]
    fn only_missing_ui_state_is_empty() {
        let path =
            std::env::temp_dir().join(format!("af-ui-state-{:032x}", rand::random::<u128>()));
        assert!(read_ui_file(&path).unwrap().is_empty());
        std::fs::write(&path, b"broken").unwrap();
        assert_eq!(read_ui_file(&path).unwrap_err(), "ui_state_invalid");
        assert_eq!(std::fs::read(&path).unwrap(), b"broken");
        std::fs::remove_file(&path).unwrap();
    }

    #[test]
    fn parse_chat_ui_returns_default_when_missing() {
        assert_eq!(
            parse_chat_ui(None).expect("parse"),
            ChatUiPersistence::default()
        );
    }

    #[test]
    fn parse_chat_ui_normalizes_session_id() {
        let value = serde_json::json!({ "lastChatSessionId": " sid-1 " });

        assert_eq!(
            parse_chat_ui(Some(value)).expect("parse"),
            ChatUiPersistence {
                last_chat_session_id: Some("sid-1".to_string()),
                last_chat_session_created_at: None,
            }
        );
    }

    #[test]
    fn chat_restore_preserves_the_original_creation_identity() {
        let original = "2026-12-12T04:31:42.013579+00:00";
        let state = parse_chat_ui(Some(serde_json::json!({
            "lastChatSessionId": "s", "lastChatSessionCreatedAt": original,
        })))
        .expect("parse");
        assert_eq!(
            state.last_chat_session_created_at.as_deref(),
            Some(original)
        );
        let no_target = parse_chat_ui(Some(serde_json::json!({
            "lastChatSessionId": " ", "lastChatSessionCreatedAt": original,
        })))
        .expect("parse");
        assert_eq!(no_target, ChatUiPersistence::default());
    }

    #[test]
    fn import_clears_a_missing_target_but_does_not_mask_directory_errors() {
        let root = std::env::temp_dir().join(format!("af-chat-ui-{:032x}", rand::random::<u128>()));
        let original = ChatUiPersistence {
            last_chat_session_id: Some("chat".into()),
            last_chat_session_created_at: Some("2026-12-17T00:00:00Z".into()),
        };
        std::fs::create_dir(&root).unwrap();
        assert_eq!(
            selection_for_directory(original.clone(), &root).unwrap(),
            ChatUiPersistence::default()
        );
        let file = root.join("chat.jsonl");
        std::fs::write(&file, b"{}").unwrap();
        assert_eq!(
            selection_for_directory(original.clone(), &root).unwrap(),
            original
        );
        assert!(selection_for_directory(original, &file).is_err());
        std::fs::remove_file(file).unwrap();
        std::fs::remove_dir(root).unwrap();
    }

    #[test]
    fn parse_pet_ui_returns_default_when_missing() {
        assert_eq!(
            parse_pet_ui(None).expect("parse"),
            PetUiPersistence::default()
        );
    }

    #[test]
    fn parse_pet_ui_preserves_monitor_relative_anchor() {
        let value = serde_json::json!({
            "anchor": {
                "monitor": {
                    "x": -2560,
                    "y": 0,
                    "width": 2560,
                    "height": 1440,
                    "scaleMilli": 1250
                },
                "relativeAnchor": {
                    "x": 0.5,
                    "y": 0.25
                }
            }
        });

        assert_eq!(
            parse_pet_ui(Some(value)).expect("parse"),
            PetUiPersistence {
                anchor: Some(PetMonitorRelativeAnchorPersistence {
                    monitor: PetMonitorSnapshotPersistence {
                        x: -2560,
                        y: 0,
                        width: 2560,
                        height: 1440,
                        scale_milli: Some(1250),
                    },
                    relative_anchor: PetPointPersistence { x: 0.5, y: 0.25 },
                }),
                facing: PetFacingPersistence::Right,
            }
        );
    }

    #[test]
    fn parse_pet_ui_preserves_facing_and_defaults_invalid_values() {
        assert_eq!(
            parse_pet_ui(Some(serde_json::json!({ "facing": "left" })))
                .expect("parse")
                .facing,
            PetFacingPersistence::Left
        );
        assert_eq!(
            parse_pet_ui(Some(serde_json::json!({ "facing": "right" })))
                .expect("parse")
                .facing,
            PetFacingPersistence::Right
        );

        for invalid_facing in [
            serde_json::json!("sideways"),
            serde_json::json!(42),
            serde_json::json!({ "unexpected": true }),
            serde_json::Value::Null,
        ] {
            assert_eq!(
                parse_pet_ui(Some(serde_json::json!({
                    "anchor": {
                        "monitor": { "x": 0, "y": 0, "width": 100, "height": 100 },
                        "relativeAnchor": { "x": 0.25, "y": 0.75 }
                    },
                    "facing": invalid_facing
                })))
                .expect("parse"),
                PetUiPersistence {
                    anchor: Some(PetMonitorRelativeAnchorPersistence {
                        monitor: PetMonitorSnapshotPersistence {
                            x: 0,
                            y: 0,
                            width: 100,
                            height: 100,
                            scale_milli: None,
                        },
                        relative_anchor: PetPointPersistence { x: 0.25, y: 0.75 },
                    }),
                    facing: PetFacingPersistence::Right,
                }
            );
        }
    }

    #[test]
    fn pet_ui_field_updates_preserve_the_other_field() {
        let anchor = PetMonitorRelativeAnchorPersistence {
            monitor: PetMonitorSnapshotPersistence {
                x: 1,
                y: 2,
                width: 100,
                height: 200,
                scale_milli: Some(1250),
            },
            relative_anchor: PetPointPersistence { x: 0.2, y: 0.8 },
        };
        let state = update_pet_facing(
            PetUiPersistence {
                anchor: Some(anchor.clone()),
                facing: PetFacingPersistence::Right,
            },
            PetFacingPersistence::Left,
        );
        assert_eq!(state.anchor, Some(anchor));
        assert_eq!(state.facing, PetFacingPersistence::Left);

        let state = update_pet_monitor_anchor(state, None);
        assert_eq!(state.anchor, None);
        assert_eq!(state.facing, PetFacingPersistence::Left);
    }
}
