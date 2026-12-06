use super::*;
use std::{
    os::windows::process::CommandExt,
    process::Command,
    sync::{
        atomic::{AtomicBool, Ordering},
        Arc,
    },
    thread,
    time::Duration,
};
use windows::{
    core::w,
    Win32::{
        System::StationsAndDesktops::{
            CloseDesktop, CreateDesktopW, OpenDesktopW, SetThreadDesktop, DESKTOP_CONTROL_FLAGS,
            HDESK,
        },
        UI::{
            Input::KeyboardAndMouse::IsWindowEnabled,
            WindowsAndMessaging::{
                CreateWindowExW, DestroyWindow, DispatchMessageW, FindWindowExW, GetWindow,
                GetWindowTextW, PeekMessageW, PostMessageW, GW_OWNER, MSG, PM_REMOVE,
            },
        },
    },
};

#[test]
fn modal_content_owner_and_cancellation() {
    // Opening a private desktop doesn't switch the interactive user's input
    // desktop. Every test window is created only after SetThreadDesktop.
    const KEY: &str = "AF_RECOVERY_CONSENT_TEST_DESKTOP";
    if let Some(name) = std::env::var_os(KEY) {
        let name = name.to_str().unwrap();
        let suffix = name.strip_prefix("af-consent-test-").unwrap();
        assert!(suffix.len() == 32 && suffix.bytes().all(|b| b.is_ascii_hexdigit()));
        let wide: Vec<_> = name.encode_utf16().chain([0]).collect();
        let desktop = unsafe {
            OpenDesktopW(
                PCWSTR(wide.as_ptr()),
                DESKTOP_CONTROL_FLAGS(0),
                false,
                0x01ff,
            )
        }
        .unwrap();
        exercise(desktop);
        return;
    }
    let name = format!("af-consent-test-{:032x}", rand::random::<u128>());
    let wide: Vec<_> = name.encode_utf16().chain([0]).collect();
    let desktop = unsafe {
        CreateDesktopW(
            PCWSTR(wide.as_ptr()),
            None,
            None,
            DESKTOP_CONTROL_FLAGS(0),
            0x01ff,
            None,
        )
    }
    .unwrap();
    let result = Command::new(std::env::current_exe().unwrap())
        .args([
            "consent_dialog::tests::modal_content_owner_and_cancellation",
            "--nocapture",
        ])
        .env(KEY, name)
        .creation_flags(0x0800_0000)
        .output()
        .unwrap();
    unsafe { CloseDesktop(desktop) }.unwrap();
    assert!(
        result.status.success(),
        "{}",
        String::from_utf8_lossy(&result.stderr)
    );
    assert!(String::from_utf8_lossy(&result.stdout).contains("1 passed"));
}

fn exercise(desktop: HDESK) {
    let raw = desktop.0 as usize;
    thread::spawn(move || unsafe {
        SetThreadDesktop(HDESK(raw as *mut _)).unwrap();
        let owner = CreateWindowExW(
            Default::default(),
            w!("STATIC"),
            w!("test chat"),
            WS_VISIBLE,
            0,
            0,
            128,
            64,
            None,
            None,
            None,
            None,
        )
        .unwrap();
        let bound = Presentation::bind(owner.0 as usize as u64, GetCurrentProcess()).unwrap();
        // A long selection exercises the edit control's full UTF-16 contents,
        // including the last selected object beyond its visible viewport.
        let text = "本次选择的文件\n".repeat(6000) + "末项 📄";
        let full: Vec<u16> = text.replace('\n', "\r\n").encode_utf16().collect();
        for (case, expected) in [
            ("reject", Ok(false)),
            ("peer", Err(CLOSED)),
            ("expiry", Err(EXPIRED)),
        ] {
            let connected = Arc::new(AtomicBool::new(true));
            let live = connected.clone();
            let limit = Instant::now() + Duration::from_secs(if case == "expiry" { 2 } else { 8 });
            let plan = text.clone();
            let presenter = thread::spawn(move || {
                SetThreadDesktop(HDESK(raw as *mut _)).unwrap();
                ask(bound, &plan, limit, || live.load(Ordering::Acquire))
            });
            let mut seen = false;
            while !presenter.is_finished() && Instant::now() < limit + Duration::from_secs(2) {
                let mut m = MSG::default();
                while PeekMessageW(&mut m, None, 0, 0, PM_REMOVE).as_bool() {
                    DispatchMessageW(&m);
                }
                if !seen {
                    if let Ok(dialog) =
                        FindWindowExW(None, None, w!("#32770"), w!("agent-friend 工作区访问恢复"))
                    {
                        if !IsWindowEnabled(owner).as_bool() && IsWindowVisible(dialog).as_bool() {
                            assert_eq!(GetWindow(dialog, GW_OWNER).unwrap(), owner);
                            let edit = GetDlgItem(Some(dialog), PLAN_TEXT).unwrap();
                            let mut got = vec![0; full.len() + 1];
                            let copied = GetWindowTextW(edit, &mut got) as usize;
                            assert_eq!(copied, full.len());
                            assert_eq!(got[..copied], full);
                            match case {
                                "reject" => {
                                    PostMessageW(Some(dialog), WM_CLOSE, WPARAM(0), LPARAM(0))
                                        .unwrap()
                                }
                                "peer" => connected.store(false, Ordering::Release),
                                _ => (),
                            }
                            seen = true;
                        }
                    }
                }
                thread::sleep(Duration::from_millis(5));
            }
            assert!(presenter.is_finished(), "native dialog failed to unwind");
            assert_eq!(presenter.join().unwrap(), expected);
            assert!(seen, "complete native dialog wasn't observed");
            assert!(IsWindowEnabled(owner).as_bool());
        }
        DestroyWindow(owner).unwrap();
        assert_eq!(
            ask(bound, "t", Instant::now() + Duration::from_secs(1), || true),
            Err(CLOSED)
        );
    })
    .join()
    .unwrap();
}
