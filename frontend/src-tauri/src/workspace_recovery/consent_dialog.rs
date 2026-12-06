//! Ordinary desktop UI for a single, already-bound recovery plan.
use super::{image_security::Check, presentation::Presentation};
use std::{cell::Cell, ptr, sync::Mutex, time::Instant};
use windows::{
    core::PCWSTR,
    Win32::{
        Foundation::{HWND, LPARAM, WPARAM},
        System::Threading::GetCurrentProcess,
        UI::{
            Input::KeyboardAndMouse::SetFocus,
            WindowsAndMessaging::{
                DialogBoxIndirectParamW, EndDialog, GetDlgItem, GetWindowTextLengthW,
                IsWindowVisible, KillTimer, SetDlgItemTextW, SetTimer, BS_DEFPUSHBUTTON, DS_CENTER,
                DS_MODALFRAME, DS_SETFONT, ES_AUTOVSCROLL, ES_MULTILINE, ES_READONLY, IDCANCEL,
                IDYES, WM_CLOSE, WM_COMMAND, WM_INITDIALOG, WM_NCDESTROY, WM_TIMER, WS_BORDER,
                WS_CAPTION, WS_CHILD, WS_POPUP, WS_SYSMENU, WS_TABSTOP, WS_VISIBLE, WS_VSCROLL,
            },
        },
    },
};

const UNAVAILABLE: &str = "workspace_confirmation_unavailable";
const CLOSED: &str = "workspace_admin_requester_closed";
const EXPIRED: &str = "workspace_confirmation_expired";
const PLAN_TEXT: i32 = 100;
const TIMER: usize = 1;
const INVALIDATED: isize = -2;

// AF has one chat owner. Two concurrent modal loops could otherwise each
// restore its enabled state while the other prompt is still active.
static MODAL: Mutex<()> = Mutex::new(());

struct Prompt<'a> {
    owner: Presentation,
    expires: Instant,
    connected: &'a dyn Fn() -> bool,
    text: Vec<u16>,
    window: Cell<Option<HWND>>,
    failure: Cell<Option<&'static str>>,
}

impl Prompt<'_> {
    fn check(&self) -> Check<HWND> {
        if let Some(error) = self.failure.get() {
            return Err(error);
        }
        if Instant::now() >= self.expires {
            return Err(EXPIRED);
        }
        let owner = self.owner.resolve(unsafe { GetCurrentProcess() })?;
        if !(self.connected)() || !unsafe { IsWindowVisible(owner) }.as_bool() {
            return Err(CLOSED);
        }
        Ok(owner)
    }

    fn stop(&self, window: HWND, error: &'static str) {
        self.failure.set(Some(error));
        let _ = unsafe { EndDialog(window, INVALIDATED) };
    }
}

// The dialog procedure runs synchronously on the thread inside DialogBox.
// Its context comes only from this thread, never from an incoming message.
thread_local! { static ACTIVE: Cell<*const ()> = const { Cell::new(ptr::null()) }; }

unsafe extern "system" fn dialog_proc(window: HWND, msg: u32, wp: WPARAM, _: LPARAM) -> isize {
    ACTIVE.with(|slot| {
        let Some(prompt) = (unsafe { slot.get().cast::<Prompt<'_>>().as_ref() }) else {
            return 0;
        };
        if msg == WM_INITDIALOG && prompt.window.get().is_none() {
            prompt.window.set(Some(window));
            if let Err(error) = prompt.check() {
                prompt.stop(window, error);
                return 1;
            }
            let initialized = unsafe {
                SetDlgItemTextW(window, PLAN_TEXT, PCWSTR(prompt.text.as_ptr())).is_ok()
                    && GetDlgItem(Some(window), PLAN_TEXT).is_ok_and(|edit| {
                        GetWindowTextLengthW(edit) as usize == prompt.text.len() - 1
                    })
                    && SetTimer(Some(window), TIMER, 100, None) != 0
            };
            if !initialized {
                prompt.stop(window, UNAVAILABLE);
                return 1;
            }
            if let Ok(cancel) = unsafe { GetDlgItem(Some(window), IDCANCEL.0) } {
                let _ = unsafe { SetFocus(Some(cancel)) };
                return 0; // WM_INITDIALOG: focus was assigned explicitly.
            }
            prompt.stop(window, UNAVAILABLE);
            return 1;
        }
        if prompt.window.get() != Some(window) {
            return 0;
        }
        match msg {
            WM_TIMER if wp.0 == TIMER => {
                if let Err(error) = prompt.check() {
                    prompt.stop(window, error);
                }
            }
            WM_CLOSE => {
                let _ = unsafe { EndDialog(window, IDCANCEL.0 as isize) };
            }
            WM_COMMAND if wp.0 == IDCANCEL.0 as usize => {
                let _ = unsafe { EndDialog(window, IDCANCEL.0 as isize) };
            }
            WM_COMMAND if wp.0 == IDYES.0 as usize => match prompt.check() {
                Ok(_) => {
                    let _ = unsafe { EndDialog(window, IDYES.0 as isize) };
                }
                Err(error) => prompt.stop(window, error),
            },
            WM_NCDESTROY => {
                let _ = unsafe { KillTimer(Some(window), TIMER) };
                return 0;
            }
            _ => return 0,
        }
        1
    })
}

pub(super) fn ask(
    owner: Presentation,
    text: &str,
    expires: Instant,
    still_connected: impl Fn() -> bool,
) -> Check<bool> {
    let _modal = MODAL.try_lock().map_err(|_| UNAVAILABLE)?;
    if text.trim().is_empty() || text.contains('\0') {
        return Err(UNAVAILABLE);
    }
    let prompt = Prompt {
        owner,
        expires,
        connected: &still_connected,
        text: text
            .replace("\r\n", "\n")
            .replace('\n', "\r\n")
            .encode_utf16()
            .chain([0])
            .collect(),
        window: Cell::new(None),
        failure: Cell::new(None),
    };
    let hwnd = prompt.check()?;
    let template = template();
    // `prompt` and `template` outlive every callback until the modal call
    // returns. USER32 restores the owner as part of normal EndDialog cleanup.
    let answer = ACTIVE.with(|slot| {
        slot.set(ptr::from_ref(&prompt).cast());
        let result = unsafe {
            DialogBoxIndirectParamW(
                None,
                template.as_ptr().cast(),
                Some(hwnd),
                Some(dialog_proc),
                LPARAM(0),
            )
        };
        slot.set(ptr::null());
        result
    });
    prompt.check()?;
    match answer {
        n if n == IDYES.0 as isize => Ok(true),
        n if n == IDCANCEL.0 as isize => Ok(false),
        _ => Err(UNAVAILABLE),
    }
}

// Standard DLGTEMPLATE, in dialog units. Windows supplies fonts, keyboard
// navigation and scrolling. DWORD backing and padding align each control.
fn template() -> Vec<u32> {
    fn dword(words: &mut Vec<u16>, value: u32) {
        words.extend([value as u16, (value >> 16) as u16]);
    }
    fn string(words: &mut Vec<u16>, text: &str) {
        words.extend(text.encode_utf16().chain([0]));
    }
    let mut words = Vec::new();
    let frame = WS_POPUP | WS_CAPTION | WS_SYSMENU;
    dword(
        &mut words,
        frame.0 | (DS_SETFONT | DS_MODALFRAME | DS_CENTER) as u32,
    );
    dword(&mut words, 0);
    words.extend([3, 0, 0, 280, 150, 0, 0]); // items, bounds, menu, class
    string(&mut words, "agent-friend 工作区访问恢复");
    words.push(9);
    string(&mut words, "MS Shell Dlg 2");
    let edit = (WS_BORDER | WS_VSCROLL).0 | (ES_MULTILINE | ES_READONLY | ES_AUTOVSCROLL) as u32;
    for (id, class, style, bounds, title) in [
        (PLAN_TEXT, 0x81, edit, [7, 7, 266, 114], ""),
        (IDYES.0, 0x80, 0, [145, 128, 60, 15], "允许(&Y)"),
        (
            IDCANCEL.0,
            0x80,
            BS_DEFPUSHBUTTON as u32,
            [213, 128, 60, 15],
            "拒绝(&N)",
        ),
    ] {
        if words.len() % 2 != 0 {
            words.push(0);
        }
        dword(&mut words, (WS_CHILD | WS_VISIBLE | WS_TABSTOP).0 | style);
        dword(&mut words, 0);
        words.extend(bounds);
        words.extend([id as u16, 0xffff, class]);
        string(&mut words, title);
        words.push(0); // no creation data
    }
    if words.len() % 2 != 0 {
        words.push(0);
    }
    words
        .chunks_exact(2)
        .map(|w| u32::from(w[0]) | u32::from(w[1]) << 16)
        .collect()
}

#[cfg(test)]
#[path = "consent_dialog_tests.rs"]
mod tests;
