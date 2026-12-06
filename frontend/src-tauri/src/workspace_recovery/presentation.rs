//! Window ownership and foreground delegation for an authenticated desktop request.
//! Neither is an approval signal.
use super::image_security::{created_at, Check};
use serde::{Deserialize, Serialize};
use windows::{
    core::PCWSTR,
    Win32::{
        Foundation::{HANDLE, HWND, WAIT_TIMEOUT},
        System::{
            Diagnostics::Debug::OutputDebugStringW,
            Threading::{GetProcessId, WaitForSingleObject},
        },
        UI::WindowsAndMessaging::{
            AllowSetForegroundWindow, GetAncestor, GetWindowThreadProcessId, GA_ROOT,
        },
    },
};

const LOST: &str = "workspace_admin_requester_closed";

#[derive(Clone, Copy, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub(crate) struct Presentation {
    hwnd: u64,
    pid: u32,
    creation: u64,
    thread: u32,
}

impl Presentation {
    pub(crate) fn bind(raw: u64, process: HANDLE) -> Check<Self> {
        let hwnd = usize::try_from(raw)
            .ok()
            .filter(|n| *n > 0 && *n <= isize::MAX as usize)
            .map(|n| HWND(n as *mut _))
            .ok_or(LOST)?;
        let mut pid = 0;
        let thread = unsafe { GetWindowThreadProcessId(hwnd, Some(&mut pid)) };
        if thread == 0
            || pid == 0
            || unsafe { GetProcessId(process) } != pid
            || unsafe { WaitForSingleObject(process, 0) } != WAIT_TIMEOUT
            || unsafe { GetAncestor(hwnd, GA_ROOT) } != hwnd
        {
            return Err(LOST);
        }
        Ok(Self {
            hwnd: raw,
            pid,
            creation: created_at(process)?,
            thread,
        })
    }

    /// The process is already authenticated and retained by the caller.
    pub(crate) fn resolve(&self, process: HANDLE) -> Check<HWND> {
        if Self::bind(self.hwnd, process)? != *self {
            return Err(LOST);
        }
        Ok(HWND(self.hwnd as usize as *mut _))
    }
}

/// Windows may refuse delegation after intervening user input. Emit its actual
/// error to the native diagnostic stream and leave the dialog decision to the user.
pub(crate) fn handoff(child: HANDLE) {
    let pid = unsafe { GetProcessId(child) };
    if pid == 0 || pid == u32::MAX || unsafe { WaitForSingleObject(child, 0) } != WAIT_TIMEOUT {
        return;
    }
    if let Err(error) = unsafe { AllowSetForegroundWindow(pid) } {
        let message: Vec<u16> = format!(
            "agent-friend workspace confirmation: foreground handoff {} -> {} failed (HRESULT {:#x})",
            std::process::id(), pid, error.code().0
        ).encode_utf16().chain([0]).collect();
        unsafe { OutputDebugStringW(PCWSTR(message.as_ptr())) };
    }
}
