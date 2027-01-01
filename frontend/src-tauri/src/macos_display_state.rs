//! AppKit screen sleep and loginwindow lock are independent. Waking the
//! display at the login prompt must not resume the animation while locked.
use crate::pet_display_recovery::{handle_session_display_state, handle_session_locked};
use core_foundation::{base::TCFType, string::CFString};
use core_foundation_sys::{
    base::CFRelease,
    dictionary::{CFDictionaryGetValue, CFDictionaryRef},
    number::kCFBooleanTrue,
    string::CFStringRef,
};
use objc2_current::{
    class, define_class, msg_send,
    rc::Retained,
    runtime::{AnyObject, NSObject, Sel},
    sel, AnyThread, DefinedClass, MainThreadMarker,
};
use std::cell::RefCell;
use tauri::AppHandle;

#[link(name = "AppKit", kind = "framework")]
extern "C" {
    static NSWorkspaceScreensDidSleepNotification: CFStringRef;
    static NSWorkspaceScreensDidWakeNotification: CFStringRef;
}

#[link(name = "CoreGraphics", kind = "framework")]
extern "C" {
    fn CGGetOnlineDisplayList(max: u32, displays: *mut u32, count: *mut u32) -> i32;
    fn CGDisplayIsAsleep(display: u32) -> u32;
    fn CGSessionCopyCurrentDictionary() -> CFDictionaryRef;
}

define_class!(
    // SAFETY: NSObject has no additional subclass invariants. Each selector
    // has the notification center's required void-return, one-object ABI.
    #[unsafe(super(NSObject))]
    #[ivars = AppHandle]
    struct AFDisplayObserver;

    impl AFDisplayObserver {
        #[unsafe(method(afScreensAsleep:))]
        fn asleep(&self, _note: &AnyObject) {
            handle_session_display_state(self.ivars(), 0);
        }

        #[unsafe(method(afScreensAwake:))]
        fn awake(&self, _note: &AnyObject) {
            handle_session_display_state(self.ivars(), 1);
        }

        #[unsafe(method(afScreenLocked:))]
        fn locked(&self, _note: &AnyObject) {
            handle_session_locked(self.ivars(), true, "macos-loginwindow");
        }

        #[unsafe(method(afScreenUnlocked:))]
        fn unlocked(&self, _note: &AnyObject) {
            handle_session_locked(self.ivars(), false, "macos-loginwindow");
        }
    }
);

// Both setup and RunEvent::Exit run on the main thread. Selector registrations
// don't retain their target. Keep exactly one target for the app's lifetime.
thread_local! {
    static OBSERVER: RefCell<Option<Retained<AFDisplayObserver>>> = const { RefCell::new(None) };
}

fn centers(_main: MainThreadMarker) -> (*mut AnyObject, *mut AnyObject) {
    // SAFETY: both centers are system-owned singletons used synchronously.
    unsafe {
        let workspace: *mut AnyObject = msg_send![class!(NSWorkspace), sharedWorkspace];
        let screens = msg_send![workspace, notificationCenter];
        let lock = msg_send![class!(NSDistributedNotificationCenter), defaultCenter];
        (screens, lock)
    }
}

fn initial_state(app: &AppHandle) {
    // Only inspect the session's lock flag. This undocumented key and the
    // distributed names are rendering hints, never authorization signals.
    // SAFETY: Copy returns an owned dictionary (or null). The value is borrowed
    // and compared with the CFBoolean singleton before releasing the dictionary.
    unsafe {
        let session = CGSessionCopyCurrentDictionary();
        if !session.is_null() {
            let key = CFString::from_static_string("CGSSessionScreenIsLocked");
            let locked = CFDictionaryGetValue(session, key.as_concrete_TypeRef().cast())
                == kCFBooleanTrue.cast();
            CFRelease(session.cast());
            if locked {
                handle_session_locked(app, true, "macos-initial");
            }
        }
    }
    let mut displays = [0u32; 32];
    let mut count = 0;
    // SAFETY: size supplied to CoreGraphics matches the writable buffer.
    let status =
        unsafe { CGGetOnlineDisplayList(displays.len() as u32, displays.as_mut_ptr(), &mut count) };
    if status == 0
        && all_asleep(&displays, count as usize, |id| unsafe {
            CGDisplayIsAsleep(id) != 0
        })
    {
        handle_session_display_state(app, 0);
    }
}

fn all_asleep(displays: &[u32], count: usize, asleep: impl Fn(u32) -> bool) -> bool {
    // A sleeping built-in panel alone says nothing about an external monitor.
    // Fail open on an unavailable or potentially truncated display list.
    count > 0 && count < displays.len() && displays[..count].iter().copied().all(asleep)
}

pub(crate) fn install(app: &AppHandle) {
    let Some(main) = MainThreadMarker::new() else {
        log::warn!("macOS screen observation requires the main thread");
        return;
    };
    if OBSERVER.with(|slot| slot.borrow().is_some()) {
        return;
    }
    let (screens, lock) = centers(main);
    let observer = AFDisplayObserver::alloc().set_ivars(app.clone());
    // SAFETY: NSObject's designated initializer, after initializing our ivar.
    let observer: Retained<AFDisplayObserver> = unsafe { msg_send![super(observer), init] };
    let subscribe = |center: *mut AnyObject, selector: Sel, name: CFStringRef| {
        // SAFETY: NSString is toll-free bridged to CFString. Each name is
        // alive through addObserver and the center copies the filter.
        unsafe {
            let _: () = msg_send![center,
                addObserver: &*observer,
                selector: selector,
                name: name.cast::<AnyObject>(),
                object: std::ptr::null::<AnyObject>()
            ];
        }
    };
    // SAFETY: these exported AppKit notification names have static lifetime.
    unsafe {
        subscribe(
            screens,
            sel!(afScreensAsleep:),
            NSWorkspaceScreensDidSleepNotification,
        );
        subscribe(
            screens,
            sel!(afScreensAwake:),
            NSWorkspaceScreensDidWakeNotification,
        );
    }
    for (selector, name) in [
        (sel!(afScreenLocked:), "com.apple.screenIsLocked"),
        (sel!(afScreenUnlocked:), "com.apple.screenIsUnlocked"),
    ] {
        subscribe(
            lock,
            selector,
            CFString::from_static_string(name).as_concrete_TypeRef(),
        );
    }
    OBSERVER.with(|slot| slot.replace(Some(observer)));
    initial_state(app);
}

pub(crate) fn uninstall() {
    let Some(main) = MainThreadMarker::new() else {
        return;
    };
    let Some(observer) = OBSERVER.with(|slot| slot.take()) else {
        return;
    };
    let (screens, lock) = centers(main);
    // SAFETY: unregister from the same two centers before releasing the target.
    unsafe {
        let _: () = msg_send![screens, removeObserver: &*observer];
        let _: () = msg_send![lock, removeObserver: &*observer];
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use objc2_current::ClassType;

    #[test]
    fn pause_only_if_every_online_display_is_known_to_be_asleep() {
        let displays = [1, 2, 0];
        assert!(!all_asleep(&displays, 0, |_| true));
        assert!(!all_asleep(&displays, 2, |id| id == 1));
        assert!(all_asleep(&displays, 2, |id| id != 0));
        assert!(!all_asleep(&displays, 3, |_| true));
        assert!(!all_asleep(&displays, 4, |_| true));
    }

    #[test]
    fn observer_exports_notification_selectors() {
        for selector in [
            sel!(afScreensAsleep:),
            sel!(afScreensAwake:),
            sel!(afScreenLocked:),
            sel!(afScreenUnlocked:),
        ] {
            assert!(AFDisplayObserver::class()
                .instance_method(selector)
                .is_some());
        }
    }
}
