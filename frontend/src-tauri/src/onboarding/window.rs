use super::{available_models, model_ready, AvailableModel};
use crate::{
    settings::{self, SetPayload, Settings},
    ChatOpenRequest, WorkspaceTarget,
};
use tauri::{
    AppHandle, LogicalSize, Manager, PhysicalSize, State, WebviewUrl, WebviewWindowBuilder, Window,
};
use tokio::sync::Mutex;

const LABEL: &str = "onboarding";
const STANDARD_SIZE: LogicalSize<f64> = LogicalSize::new(820.0, 660.0);

fn fitted_inner_size(
    scale: f64,
    work_area: PhysicalSize<u32>,
    outer: PhysicalSize<u32>,
    inner: PhysicalSize<u32>,
) -> PhysicalSize<u32> {
    let desired = STANDARD_SIZE.to_physical::<u32>(scale);
    let fit = |standard: u32, available: u32, outer: u32, inner: u32| {
        standard
            .min(available.saturating_sub(outer.saturating_sub(inner)))
            .max(1)
    };
    PhysicalSize::new(
        fit(desired.width, work_area.width, outer.width, inner.width),
        fit(desired.height, work_area.height, outer.height, inner.height),
    )
}

pub(crate) fn fit_to_monitor(window: &Window) -> tauri::Result<()> {
    if window.is_minimized()? {
        return Ok(());
    }
    if let Some(monitor) = window.current_monitor()? {
        let inner = window.inner_size()?;
        let target = fitted_inner_size(
            monitor.scale_factor(),
            monitor.work_area().size,
            window.outer_size()?,
            inner,
        );
        if inner != target {
            window.set_size(target)?;
        }
    }
    Ok(())
}

// Serialize creation and keep a step request available until the WebView has subscribed.
#[derive(Default)]
pub(crate) struct WindowState(Mutex<WindowSession>);

#[derive(Default)]
struct WindowSession {
    shown: bool,
    pending_step: Option<String>,
}

impl WindowSession {
    fn can_offer(&self, settings: &Settings) -> bool {
        !self.shown && !settings.onboarding_completed && !settings.onboarding_dismissed
    }

    fn should_offer(
        &self,
        inspected: &Settings,
        current: &Settings,
        models: &[AvailableModel],
    ) -> bool {
        // A manual open or settings edit during the catalog read supersedes this startup check.
        self.can_offer(current)
            && current.chat_model == inspected.chat_model
            && current.memory_model == inspected.memory_model
            && current.model_connections == inspected.model_connections
            && !(model_ready(models, &current.chat_model)
                && model_ready(models, &current.memory_model))
    }
}

pub(super) async fn offer_at_startup(app: &AppHandle) -> Result<(), String> {
    let state = app.state::<WindowState>();
    let inspected = settings::migration_snapshot(&app.state())?;
    if !state.0.lock().await.can_offer(&inspected) {
        return Ok(());
    }
    // A failed catalog or credential read is not evidence of an incomplete installation.
    let models = available_models(app, &inspected).await?;
    let mut session = state.0.lock().await;
    let current = settings::migration_snapshot(&app.state())?;
    if session.should_offer(&inspected, &current, &models) {
        show_locked(app, None, &mut session)?;
    }
    Ok(())
}

pub(crate) async fn show(app: &AppHandle, step: Option<String>) -> Result<(), String> {
    let state = app.state::<WindowState>();
    let mut session = state.0.lock().await;
    show_locked(app, step, &mut session)
}

fn show_locked(
    app: &AppHandle,
    step: Option<String>,
    session: &mut WindowSession,
) -> Result<(), String> {
    if app.get_webview_window(LABEL).is_none() {
        session.pending_step = None;
        let window =
            WebviewWindowBuilder::new(app, LABEL, WebviewUrl::App("onboarding.html".into()))
                .title("agent-friend · 设置助理")
                .inner_size(STANDARD_SIZE.width, STANDARD_SIZE.height)
                .resizable(false)
                .maximizable(false)
                .prevent_overflow()
                .center()
                .visible(false)
                .build()
                .map_err(|e| e.to_string())?;
        fit_to_monitor(&window.as_ref().window()).map_err(|e| e.to_string())?;
    }
    if step.is_some() {
        session.pending_step = step;
    }
    crate::show_and_focus(app, LABEL)?;
    session.shown = true;
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::settings::{ModelProvider, ModelSelection};

    fn available(selection: &ModelSelection) -> AvailableModel {
        AvailableModel {
            provider: selection.provider,
            model: selection.model.clone(),
            label: selection.model.clone(),
        }
    }

    #[test]
    fn startup_recognizes_existing_defaults_and_prompts_only_for_missing_uses() {
        let window = WindowSession::default();
        let mut settings = Settings::default();
        settings.memory_model = ModelSelection {
            provider: ModelProvider::Custom,
            model: "custom/existing/memory".into(),
            reasoning_preset: None,
        };
        let chat = available(&settings.chat_model);
        let memory = available(&settings.memory_model);
        let offer = |models: &[AvailableModel]| window.should_offer(&settings, &settings, models);
        assert!(offer(&[]));
        assert!(offer(std::slice::from_ref(&chat)));
        assert!(offer(std::slice::from_ref(&memory)));
        assert!(!offer(&[chat, memory]));

        settings.memory_model = settings.chat_model.clone();
        let shared = available(&settings.chat_model);
        assert!(!window.should_offer(&settings, &settings, &[shared]));
    }

    #[test]
    fn startup_never_reopens_after_manual_use_or_overrides_newer_settings() {
        let mut window = WindowSession::default();
        let inspected = Settings::default();
        let mut current = inspected.clone();
        current.onboarding_completed = true;
        assert!(!window.should_offer(&inspected, &current, &[]));
        current = inspected.clone();
        current.onboarding_dismissed = true;
        assert!(!window.should_offer(&inspected, &current, &[]));
        current = inspected.clone();
        current.chat_model.model = "changed-during-check".into();
        assert!(!window.should_offer(&inspected, &current, &[]));
        current = inspected.clone();
        current.model_connections["revision"] = serde_json::json!(9);
        assert!(!window.should_offer(&inspected, &current, &[]));
        window.shown = true;
        assert!(!window.should_offer(&inspected, &inspected, &[]));
    }

    #[test]
    fn fits_the_decorated_window_to_the_work_area_at_the_monitors_dpi() {
        let size = PhysicalSize::new;
        let fit = |work_area| fitted_inner_size(1.25, work_area, size(1033, 865), size(1025, 825));
        assert_eq!(fit(size(1920, 1040)), size(1025, 825));
        assert_eq!(fit(size(1280, 768)), size(1025, 728));
        assert_eq!(fit(size(900, 760)), size(892, 720));
    }
}

#[tauri::command]
pub(crate) async fn open_onboarding(app: AppHandle) -> Result<(), String> {
    show(&app, None).await
}

#[tauri::command]
pub(crate) async fn take_onboarding_step(
    state: State<'_, WindowState>,
) -> Result<Option<String>, String> {
    Ok(state.0.lock().await.pending_step.take())
}

#[tauri::command]
pub(crate) async fn dismiss_onboarding(window: tauri::WebviewWindow) -> Result<(), String> {
    if window.label() != LABEL {
        return Err("请从设置助理关闭引导提示。".into());
    }
    let app = window.app_handle();
    settings::set_setting(
        app.clone(),
        app.state(),
        SetPayload {
            key: "onboardingDismissed".into(),
            value: true.into(),
        },
    )?;
    window.close().map_err(|e| e.to_string())
}

#[tauri::command]
pub(crate) async fn finish_onboarding(app: AppHandle) -> Result<(), String> {
    let status = super::get_onboarding_status(app.clone()).await?;
    if !status.chat_ready || !status.memory_ready {
        return Err("基础配置有变化，请重新确认模型。".into());
    }
    crate::navigate_workspace_with_context(
        &app,
        WorkspaceTarget::Chat,
        Some(ChatOpenRequest {
            new_conversation: true,
            session_id: None,
            onboarding_model: Some(status.chat_model),
        }),
        None,
    )?;
    if let Some(window) = app.get_webview_window(LABEL) {
        window.close().map_err(|e| e.to_string())?;
    }
    Ok(())
}
