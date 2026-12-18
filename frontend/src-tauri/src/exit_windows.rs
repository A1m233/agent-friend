//! Release the interactive desktop while the owner thread can still update its windows.
//! Tauri's default Windows hide runs *after* the application's Exit callback.
#[cfg(any(windows, test))]
use std::sync::atomic::{AtomicBool, Ordering};

#[cfg(windows)]
static EXITING: AtomicBool = AtomicBool::new(false);

#[cfg(windows)]
pub(crate) fn closing() -> bool {
    EXITING.load(Ordering::Acquire)
}

#[cfg(not(windows))]
pub(crate) fn closing() -> bool {
    false
}

#[cfg(any(windows, test))]
fn withdraw<T>(
    exiting: &AtomicBool,
    windows: impl FnOnce() -> std::collections::HashMap<String, T>,
    mut hide: impl FnMut(&T) -> bool,
    mut release_input: impl FnMut(&T) -> bool,
    mut release_topmost: impl FnMut(&T) -> bool,
) -> usize {
    exiting.store(true, Ordering::Release);
    let mut windows = windows();
    let mut failures = 0;
    // Remove the virtual-desktop surface first. Each operation is independent:
    // a failed hide must not prevent click-through, or delay the other windows.
    for label in ["pet", "bubble"] {
        if let Some(overlay) = windows.remove(label) {
            failures += usize::from(!hide(&overlay));
            failures += usize::from(!release_input(&overlay));
            failures += usize::from(!release_topmost(&overlay));
        }
    }
    for window in windows.values() {
        failures += usize::from(!hide(window));
    }
    failures
}

#[cfg(windows)]
pub(crate) fn before_cleanup(app: &tauri::AppHandle) -> usize {
    use tauri::Manager;
    withdraw(
        &EXITING,
        || app.webview_windows(),
        |window| window.hide().is_ok(),
        |window| window.set_ignore_cursor_events(true).is_ok(),
        |window| window.set_always_on_top(false).is_ok(),
    )
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::cell::RefCell;

    #[test]
    fn exit_hides_overlays_before_other_windows_even_after_failure_or_repeat() {
        let exiting = AtomicBool::new(false);
        let calls = RefCell::new(Vec::new());
        for _ in 0..2 {
            let failures = withdraw(
                &exiting,
                || {
                    assert!(exiting.load(Ordering::Acquire));
                    [("chat".into(), 3), ("bubble".into(), 2), ("pet".into(), 1)].into()
                },
                |id| {
                    calls.borrow_mut().push((*id, "hide"));
                    *id != 1
                },
                |id| {
                    calls.borrow_mut().push((*id, "ignore"));
                    true
                },
                |id| {
                    calls.borrow_mut().push((*id, "lower"));
                    true
                },
            );
            assert_eq!(failures, 1);
            assert_eq!(
                calls.take(),
                [
                    (1, "hide"),
                    (1, "ignore"),
                    (1, "lower"),
                    (2, "hide"),
                    (2, "ignore"),
                    (2, "lower"),
                    (3, "hide")
                ]
            );
        }
    }
}
