use std::ffi::c_void;
use std::sync::atomic::{AtomicBool, Ordering};

use tauri::{AppHandle, Manager};
use windows::Win32::{
    Foundation::{HANDLE, HWND, LPARAM, LRESULT, WIN32_ERROR, WPARAM},
    System::{
        Power::{
            PowerSettingRegisterNotification, PowerSettingUnregisterNotification,
            RegisterSuspendResumeNotification, UnregisterSuspendResumeNotification,
            DEVICE_NOTIFY_SUBSCRIBE_PARAMETERS, HPOWERNOTIFY, POWERBROADCAST_SETTING,
        },
        RemoteDesktop::{
            WTSActive, WTSFreeMemory, WTSQuerySessionInformationW, WTSRegisterSessionNotification,
            WTSSessionInfoEx, WTSUnRegisterSessionNotification, NOTIFY_FOR_THIS_SESSION,
            WTSINFOEXW, WTS_CURRENT_SESSION, WTS_SESSIONSTATE_LOCK, WTS_SESSIONSTATE_UNLOCK,
        },
        SystemServices::GUID_SESSION_DISPLAY_STATUS,
    },
    UI::{
        Shell::{DefSubclassProc, GetWindowSubclass, RemoveWindowSubclass, SetWindowSubclass},
        WindowsAndMessaging::{
            DEVICE_NOTIFY_CALLBACK, DEVICE_NOTIFY_WINDOW_HANDLE, PBT_APMRESUMEAUTOMATIC,
            PBT_APMRESUMECRITICAL, PBT_APMRESUMESUSPEND, PBT_APMSUSPEND, WM_NCDESTROY,
            WM_POWERBROADCAST, WM_WTSSESSION_CHANGE, WTS_CONSOLE_DISCONNECT, WTS_REMOTE_DISCONNECT,
            WTS_SESSION_LOCK, WTS_SESSION_LOGOFF, WTS_SESSION_TERMINATE, WTS_SESSION_UNLOCK,
        },
    },
};

const ERROR_SUCCESS: WIN32_ERROR = WIN32_ERROR(0);

struct CallbackContext {
    app: AppHandle,
}

pub(crate) struct SessionDisplayObserver {
    registration: HPOWERNOTIFY,
    _context: Box<CallbackContext>,
}

impl SessionDisplayObserver {
    fn register(app: &AppHandle) -> Result<Self, String> {
        let mut context = Box::new(CallbackContext { app: app.clone() });
        let parameters = DEVICE_NOTIFY_SUBSCRIBE_PARAMETERS {
            Callback: Some(display_status_callback),
            Context: (&mut *context as *mut CallbackContext).cast(),
        };
        let mut registration = std::ptr::null_mut();
        let result = unsafe {
            PowerSettingRegisterNotification(
                &GUID_SESSION_DISPLAY_STATUS,
                DEVICE_NOTIFY_CALLBACK,
                HANDLE(
                    (&parameters as *const DEVICE_NOTIFY_SUBSCRIBE_PARAMETERS)
                        .cast_mut()
                        .cast(),
                ),
                &mut registration,
            )
        };
        if result != ERROR_SUCCESS {
            return Err(format!(
                "PowerSettingRegisterNotification failed with WIN32_ERROR {}",
                result.0
            ));
        }
        Ok(Self {
            registration: HPOWERNOTIFY(registration as isize),
            _context: context,
        })
    }
}

impl Drop for SessionDisplayObserver {
    fn drop(&mut self) {
        let result = unsafe { PowerSettingUnregisterNotification(self.registration) };
        if result != ERROR_SUCCESS {
            log::warn!(
                "windows session display observer: unregister failed with WIN32_ERROR {}",
                result.0
            );
        }
    }
}

pub(crate) fn install(app: &AppHandle) {
    // Setup runs on the HWND's owning thread. Subscribe before registering the
    // power callback so an initial On cannot race ahead of the lock snapshot.
    if let Err(error) = install_session_observer(app) {
        log::warn!("windows session lock observer: {error}");
    }
    match SessionDisplayObserver::register(app) {
        Ok(observer) => {
            if app.manage(observer) {
                log::info!("windows session display observer registered");
            } else {
                log::warn!("windows session display observer was already registered");
            }
        }
        Err(error) => log::warn!("windows session display observer: {error}"),
    }
}

unsafe extern "system" fn display_status_callback(
    context: *const c_void,
    _event_type: u32,
    setting: *const c_void,
) -> u32 {
    if context.is_null() || setting.is_null() {
        return ERROR_SUCCESS.0;
    }
    let context = unsafe { &*(context.cast::<CallbackContext>()) };
    let setting = unsafe { &*(setting.cast::<POWERBROADCAST_SETTING>()) };
    if setting.PowerSetting != GUID_SESSION_DISPLAY_STATUS || setting.DataLength < 4 {
        return ERROR_SUCCESS.0;
    }
    let raw_state = unsafe { std::ptr::read_unaligned(setting.Data.as_ptr().cast::<u32>()) };
    let app = context.app.clone();
    let handle = app.clone();
    // Serialize power and WTS observations on the window thread. In particular,
    // a queued power notification must not restore a pet after a newer lock.
    if let Err(error) = app.run_on_main_thread(move || {
        if raw_state == 1 {
            match current_session_locked() {
                Ok(locked) => crate::pet_display_recovery::handle_session_locked(
                    &handle,
                    locked,
                    "display-on-query",
                ),
                Err(error) => log::warn!("windows display-on lock query failed: {error}"),
            }
        }
        crate::pet_display_recovery::handle_session_display_state(&handle, raw_state);
    }) {
        log::warn!("windows session display observation dispatch failed: {error}");
    }
    ERROR_SUCCESS.0
}

const SESSION_SUBCLASS_ID: usize = 0xAF_5345;

// A lock snapshot alone cannot prove uninterrupted observation across sleep.
// Only the main instance's single session observer on the pet HWND owns this flag.
static MONITORING: AtomicBool = AtomicBool::new(false);

struct SessionObserver {
    app: AppHandle,
    suspend_resume: Option<HPOWERNOTIFY>,
}

impl Drop for SessionObserver {
    fn drop(&mut self) {
        if let Some(registration) = self.suspend_resume {
            if let Err(error) = unsafe { UnregisterSuspendResumeNotification(registration) } {
                log::warn!("windows suspend/resume observer: unregister failed: {error}");
            }
        }
    }
}

fn install_session_observer(app: &AppHandle) -> Result<(), String> {
    let pet = app
        .get_webview_window("pet")
        .ok_or("pet window is unavailable")?;
    let hwnd = HWND(pet.hwnd().map_err(|error| error.to_string())?.0);
    let mut existing_context = 0;
    if unsafe {
        GetWindowSubclass(
            hwnd,
            Some(session_subclass),
            SESSION_SUBCLASS_ID,
            Some(&mut existing_context),
        )
        .as_bool()
    } {
        return Ok(());
    }
    unsafe { WTSRegisterSessionNotification(hwnd, NOTIFY_FOR_THIS_SESSION) }
        .map_err(|error| format!("WTSRegisterSessionNotification failed: {error}"))?;
    let suspend_resume =
        unsafe { RegisterSuspendResumeNotification(HANDLE(hwnd.0), DEVICE_NOTIFY_WINDOW_HANDLE) }
            .map_err(|error| log::warn!("windows suspend/resume observer unavailable: {error}"))
            .ok();
    let context = Box::into_raw(Box::new(SessionObserver {
        app: app.clone(),
        suspend_resume,
    }));
    unsafe {
        if !SetWindowSubclass(
            hwnd,
            Some(session_subclass),
            SESSION_SUBCLASS_ID,
            context as usize,
        )
        .as_bool()
        {
            let _ = WTSUnRegisterSessionNotification(hwnd);
            drop(Box::from_raw(context));
            return Err("SetWindowSubclass failed".into());
        }
    }
    MONITORING.store(suspend_resume.is_some(), Ordering::Release);
    let initial = current_session_state();
    crate::app_updates::observe_session(
        app,
        monitored_lock(initial.as_ref().ok(), suspend_resume.is_some()),
    );
    match initial {
        Ok(state) => {
            crate::pet_display_recovery::handle_session_locked(app, state.locked, "initial-query");
        }
        Err(error) => log::warn!("windows initial session lock query failed: {error}"),
    }
    log::info!("windows session lock observer registered");
    Ok(())
}

#[derive(Debug, PartialEq, Eq)]
enum SessionEvent {
    Lock(bool),
    Reset,
    Resample,
}

fn session_event(message: u32, code: u32) -> Option<SessionEvent> {
    match (message, code) {
        (WM_WTSSESSION_CHANGE, WTS_SESSION_LOCK) => Some(SessionEvent::Lock(true)),
        (WM_WTSSESSION_CHANGE, WTS_SESSION_UNLOCK) => Some(SessionEvent::Lock(false)),
        (
            WM_WTSSESSION_CHANGE,
            WTS_CONSOLE_DISCONNECT
            | WTS_REMOTE_DISCONNECT
            | WTS_SESSION_LOGOFF
            | WTS_SESSION_TERMINATE,
        )
        | (WM_POWERBROADCAST, PBT_APMSUSPEND) => Some(SessionEvent::Reset),
        (WM_WTSSESSION_CHANGE, _)
        | (
            WM_POWERBROADCAST,
            PBT_APMRESUMEAUTOMATIC | PBT_APMRESUMESUSPEND | PBT_APMRESUMECRITICAL,
        ) => Some(SessionEvent::Resample),
        _ => None,
    }
}

// The subclass owns its AppHandle until WM_NCDESTROY, including when the pet is
// hidden. All installation, callbacks and cleanup run on the owning UI thread.
unsafe extern "system" fn session_subclass(
    hwnd: HWND,
    message: u32,
    wparam: WPARAM,
    lparam: LPARAM,
    subclass_id: usize,
    context: usize,
) -> LRESULT {
    if let Some(event) = session_event(message, wparam.0 as u32) {
        let observer = unsafe { &*(context as *const SessionObserver) };
        let app = observer.app.clone();
        let registered = observer.suspend_resume.is_some();
        match event {
            SessionEvent::Lock(locked) => {
                if MONITORING.load(Ordering::Acquire) {
                    crate::app_updates::observe_session(&app, Some(locked));
                }
                crate::pet_display_recovery::handle_session_locked(
                    &app,
                    locked,
                    "wts-notification",
                );
            }
            SessionEvent::Reset | SessionEvent::Resample => {
                MONITORING.store(false, Ordering::Release);
                crate::app_updates::observe_session(&app, None);
                if event == SessionEvent::Resample && registered {
                    MONITORING.store(true, Ordering::Release);
                    crate::app_updates::observe_session(&app, locked_for_updates().ok());
                }
            }
        }
    } else if message == WM_NCDESTROY {
        MONITORING.store(false, Ordering::Release);
        unsafe {
            let _ = WTSUnRegisterSessionNotification(hwnd);
            let _ = RemoveWindowSubclass(hwnd, Some(session_subclass), subclass_id);
            let observer = Box::from_raw(context as *mut SessionObserver);
            crate::app_updates::observe_session(&observer.app, None);
        }
    }
    unsafe { DefSubclassProc(hwnd, message, wparam, lparam) }
}

fn current_session_locked() -> Result<bool, String> {
    current_session_state().map(|state| state.locked)
}

struct SessionState {
    locked: bool,
    active: bool,
}

fn monitored_lock(state: Option<&SessionState>, monitoring: bool) -> Option<bool> {
    state.filter(|s| s.active && monitoring).map(|s| s.locked)
}

pub(crate) fn locked_for_updates() -> Result<bool, String> {
    monitored_lock(
        Some(&current_session_state()?),
        MONITORING.load(Ordering::Acquire),
    )
    .ok_or_else(|| "session monitoring unavailable".into())
}

fn current_session_state() -> Result<SessionState, String> {
    let mut buffer = windows::core::PWSTR::null();
    let mut bytes = 0;
    unsafe {
        WTSQuerySessionInformationW(
            None,
            WTS_CURRENT_SESSION,
            WTSSessionInfoEx,
            &mut buffer,
            &mut bytes,
        )
        .map_err(|error| format!("WTSQuerySessionInformationW failed: {error}"))?;
        let result = if !buffer.is_null() && bytes as usize >= std::mem::size_of::<WTSINFOEXW>() {
            let info = &*buffer.0.cast::<WTSINFOEXW>();
            if info.Level == 1 {
                let session = &info.Data.WTSInfoExLevel1;
                let active = session.SessionState == WTSActive;
                match session.SessionFlags as u32 {
                    WTS_SESSIONSTATE_LOCK => Ok(SessionState {
                        locked: true,
                        active,
                    }),
                    WTS_SESSIONSTATE_UNLOCK => Ok(SessionState {
                        locked: false,
                        active,
                    }),
                    _ => Err("session lock state is unknown".into()),
                }
            } else {
                Err("unsupported session information level".into())
            }
        } else {
            Err("session information is missing or truncated".into())
        };
        WTSFreeMemory(buffer.0.cast());
        result
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use windows::Win32::UI::WindowsAndMessaging::{
        PBT_APMPOWERSTATUSCHANGE, PBT_POWERSETTINGCHANGE, WTS_CONSOLE_CONNECT, WTS_REMOTE_CONNECT,
    };

    #[test]
    fn only_session_lock_events_confirm_lock_or_unlock() {
        assert_eq!(
            session_event(WM_WTSSESSION_CHANGE, WTS_SESSION_LOCK),
            Some(SessionEvent::Lock(true))
        );
        assert_eq!(
            session_event(WM_WTSSESSION_CHANGE, WTS_SESSION_UNLOCK),
            Some(SessionEvent::Lock(false))
        );
        for code in [PBT_APMPOWERSTATUSCHANGE, PBT_POWERSETTINGCHANGE] {
            assert_eq!(session_event(WM_POWERBROADCAST, code), None);
        }
    }

    #[test]
    fn suspend_and_session_changes_invalidate_the_old_lock_interval() {
        assert_eq!(
            session_event(WM_POWERBROADCAST, PBT_APMSUSPEND),
            Some(SessionEvent::Reset)
        );
        for code in [
            WTS_CONSOLE_DISCONNECT,
            WTS_REMOTE_DISCONNECT,
            WTS_SESSION_LOGOFF,
        ] {
            assert_eq!(
                session_event(WM_WTSSESSION_CHANGE, code),
                Some(SessionEvent::Reset)
            );
        }
        for code in [PBT_APMRESUMEAUTOMATIC, PBT_APMRESUMESUSPEND] {
            assert_eq!(
                session_event(WM_POWERBROADCAST, code),
                Some(SessionEvent::Resample)
            );
        }
        for code in [WTS_CONSOLE_CONNECT, WTS_REMOTE_CONNECT] {
            assert_eq!(
                session_event(WM_WTSSESSION_CHANGE, code),
                Some(SessionEvent::Resample)
            );
        }
    }

    #[test]
    fn a_disconnected_session_or_missing_observer_is_not_lock_evidence() {
        let mut state = SessionState {
            locked: true,
            active: false,
        };
        assert_eq!(monitored_lock(None, true), None);
        assert_eq!(monitored_lock(Some(&state), true), None);
        state.active = true;
        assert_eq!(monitored_lock(Some(&state), false), None);
        assert_eq!(monitored_lock(Some(&state), true), Some(true));
        state.locked = false;
        assert_eq!(monitored_lock(Some(&state), true), Some(false));
    }
}
