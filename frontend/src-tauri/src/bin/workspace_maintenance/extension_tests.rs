//! Ordinary-process qualification of the maintenance helper's loader policy.
use super::*;

fn mapped_images() -> std::collections::BTreeSet<std::path::PathBuf> {
    use std::{
        ffi::OsString,
        mem::size_of,
        os::windows::{
            ffi::OsStringExt,
            io::{FromRawHandle, OwnedHandle},
        },
    };
    use windows::Win32::{
        Foundation::{GetLastError, ERROR_NO_MORE_FILES},
        System::Diagnostics::ToolHelp::{
            CreateToolhelp32Snapshot, Module32FirstW, Module32NextW, MODULEENTRY32W,
            TH32CS_SNAPMODULE, TH32CS_SNAPMODULE32,
        },
    };
    let raw = unsafe {
        CreateToolhelp32Snapshot(TH32CS_SNAPMODULE | TH32CS_SNAPMODULE32, std::process::id())
            .unwrap()
    };
    let snapshot = unsafe { OwnedHandle::from_raw_handle(raw.0) };
    let mut module = MODULEENTRY32W {
        dwSize: size_of::<MODULEENTRY32W>() as u32,
        ..Default::default()
    };
    unsafe {
        Module32FirstW(identity::handle(&snapshot), &mut module).unwrap();
    }
    let mut paths = std::collections::BTreeSet::new();
    loop {
        let n = module.szExePath.iter().position(|c| *c == 0).unwrap();
        paths.insert(OsString::from_wide(&module.szExePath[..n]).into());
        if unsafe { Module32NextW(identity::handle(&snapshot), &mut module) }.is_err() {
            assert_eq!(unsafe { GetLastError() }, ERROR_NO_MORE_FILES);
            return paths;
        }
    }
}

fn ordinary_shell_exit() -> u32 {
    use std::{
        ffi::OsString,
        mem::size_of,
        os::windows::{
            ffi::OsStringExt,
            io::{FromRawHandle, OwnedHandle},
        },
        path::PathBuf,
    };
    use windows::{
        core::{w, PCWSTR},
        Win32::{
            Foundation::WAIT_OBJECT_0,
            System::{
                SystemInformation::GetSystemDirectoryW,
                Threading::{GetExitCodeProcess, WaitForSingleObject},
            },
            UI::Shell::{
                ShellExecuteExW, SEE_MASK_FLAG_NO_UI, SEE_MASK_NOASYNC, SEE_MASK_NOCLOSEPROCESS,
                SEE_MASK_NO_CONSOLE, SHELLEXECUTEINFOW,
            },
        },
    };
    let mut system = vec![0u16; 32768];
    let n = unsafe { GetSystemDirectoryW(Some(&mut system)) } as usize;
    assert!(n > 0 && n < system.len());
    let file = PathBuf::from(OsString::from_wide(&system[..n])).join("cmd.exe");
    let wide = image_security::wide(file.as_os_str());
    let mut info = SHELLEXECUTEINFOW {
        cbSize: size_of::<SHELLEXECUTEINFOW>() as u32,
        fMask: SEE_MASK_NOCLOSEPROCESS
            | SEE_MASK_NOASYNC
            | SEE_MASK_FLAG_NO_UI
            | SEE_MASK_NO_CONSOLE,
        lpVerb: w!("open"),
        lpFile: PCWSTR(wide.as_ptr()),
        lpParameters: w!("/d /c exit 0"),
        lpDirectory: PCWSTR(system.as_ptr()),
        nShow: 0,
        ..Default::default()
    };
    unsafe {
        ShellExecuteExW(&mut info).unwrap();
    }
    let child = unsafe { OwnedHandle::from_raw_handle(info.hProcess.0) };
    assert_eq!(
        unsafe { WaitForSingleObject(identity::handle(&child), 10000) },
        WAIT_OBJECT_0
    );
    let mut code = 0;
    unsafe {
        GetExitCodeProcess(identity::handle(&child), &mut code).unwrap();
    }
    code
}

#[test]
fn maintenance_process_requires_signed_dynamic_images() {
    use std::{
        fs,
        os::windows::ffi::OsStrExt,
        process::{Command, Stdio},
    };
    use windows::Win32::System::Threading::{
        GetCurrentProcess, GetProcessMitigationPolicy, ProcessSignaturePolicy,
    };
    const CHILD: &str = "AF_TEST_WORKSPACE_SIGNED_LOAD";
    const NAME: &str = "extension_tests::maintenance_process_requires_signed_dynamic_images";
    if std::env::var_os(CHILD).is_none() {
        let result = Command::new(std::env::current_exe().unwrap())
            .args(["--exact", NAME, "--nocapture"])
            .env(CHILD, "1")
            .stdin(Stdio::null())
            .output()
            .unwrap();
        assert!(
            result.status.success(),
            "{}",
            String::from_utf8_lossy(&result.stderr)
        );
        return;
    }
    assert!(identity::Process::open(std::process::id())
        .unwrap()
        .principal
        .ordinary());
    let dir = std::env::temp_dir().join(format!("af-signed-load-{:032x}", rand::random::<u128>()));
    fs::create_dir(&dir).unwrap();
    let source = dir.join("fixture.rs");
    let dll = dir.join("fixture.dll");
    fs::write(
        &source,
        "#[no_mangle] pub extern \"C\" fn fixture() -> u32 { 7 }",
    )
    .unwrap();
    let built = Command::new("rustc")
        .args([
            "--crate-type",
            "cdylib",
            "--crate-name",
            "fixture",
            "-C",
            "debuginfo=0",
        ])
        .arg(&source)
        .arg("-o")
        .arg(&dll)
        .output()
        .unwrap();
    assert!(
        built.status.success(),
        "{}",
        String::from_utf8_lossy(&built.stderr)
    );
    #[link(name = "kernel32")]
    extern "system" {
        fn LoadLibraryExW(name: *const u16, file: isize, flags: u32) -> isize;
        fn FreeLibrary(library: isize) -> i32;
    }
    let load = |name: &[u16]| -> std::io::Result<()> {
        let module = unsafe { LoadLibraryExW(name.as_ptr(), 0, 0x800) };
        if module == 0 {
            return Err(std::io::Error::last_os_error());
        }
        assert_ne!(unsafe { FreeLibrary(module) }, 0);
        Ok(())
    };
    let fixture: Vec<u16> = dll.as_os_str().encode_wide().chain([0]).collect();
    load(&fixture).unwrap();
    configure_loader().unwrap();
    let mut policy = 0u32;
    unsafe {
        GetProcessMitigationPolicy(
            GetCurrentProcess(),
            ProcessSignaturePolicy,
            std::ptr::from_mut(&mut policy).cast(),
            std::mem::size_of::<u32>(),
        )
        .unwrap();
    }
    assert_eq!(policy & 1, 1);
    assert_eq!(load(&fixture).unwrap_err().raw_os_error(), Some(577));
    let system: Vec<u16> = "version.dll".encode_utf16().chain([0]).collect();
    load(&system).unwrap();
    for entry in fs::read_dir(&dir).unwrap() {
        fs::remove_file(entry.unwrap().path()).unwrap();
    }
    fs::remove_dir(dir).unwrap();
}

#[test]
fn legacy_extension_policy_keeps_image_verification_active_across_shell_execution() {
    use serde_json::{json, Value};
    use std::{
        mem::size_of,
        process::{Command, Stdio},
    };
    use windows::Win32::System::Threading::{
        GetCurrentProcess, GetProcessMitigationPolicy, ProcessExtensionPointDisablePolicy,
    };
    const MODE: &str = "AF_TEST_WORKSPACE_ORDINARY_EXTENSION_CONTROL";
    const NAME:&str="extension_tests::legacy_extension_policy_keeps_image_verification_active_across_shell_execution";
    if let Ok(mode) = std::env::var(MODE) {
        let me = unsafe { GetCurrentProcess() };
        let sid = image_security::host_user(me).expect("ordinary isolated test process");
        let executable = std::env::current_exe().unwrap();
        if mode == "protected" {
            configure_loader().unwrap();
        } else {
            assert_eq!(mode, "baseline");
            #[link(name = "kernel32")]
            extern "system" {
                fn SetDefaultDllDirectories(flags: u32) -> i32;
            }
            assert_ne!(unsafe { SetDefaultDllDirectories(0x800) }, 0);
        }
        let mut policy = 0u32;
        unsafe {
            GetProcessMitigationPolicy(
                me,
                ProcessExtensionPointDisablePolicy,
                std::ptr::from_mut(&mut policy).cast(),
                size_of::<u32>(),
            )
            .unwrap();
        }
        // Hold the pre-launch pins as the real broker does. A development
        // target may have a broader ACL than a qualified installation.
        let before = image_security::verify_host(me, &sid, &executable);
        let baseline = mapped_images();
        let exit = ordinary_shell_exit();
        let after_modules = mapped_images();
        let mut pins = image_security::Pins::default();
        let mut rejected = Vec::new();
        for path in after_modules.difference(&baseline) {
            if let Err(cause) = pins.image(path, &sid) {
                rejected
                    .push(json!({"module":path.file_name().and_then(|n|n.to_str()),"cause":cause}));
            }
        }
        let after = image_security::verify_host(me, &sid, &executable);
        println!(
            "extension-sample={}",
            json!({"mode":mode,"policy":policy,"ordinary_exit":exit,
            "before_error":before.as_ref().err(),"after_error":after.as_ref().err(),
            "added_modules":after_modules.difference(&baseline).count(),"rejected":rejected})
        );
        return;
    }
    for mode in ["baseline", "protected"] {
        let output = Command::new(std::env::current_exe().unwrap())
            .args(["--exact", NAME, "--nocapture"])
            .env(MODE, mode)
            .stdin(Stdio::null())
            .output()
            .unwrap();
        assert!(
            output.status.success(),
            "{}",
            String::from_utf8_lossy(&output.stderr)
        );
        let stdout = String::from_utf8(output.stdout).unwrap();
        let sample: Value = serde_json::from_str(
            stdout
                .lines()
                .find_map(|line| line.strip_prefix("extension-sample="))
                .unwrap(),
        )
        .unwrap();
        println!("extension-sample={sample}");
        assert_eq!(sample["ordinary_exit"], 0);
        if mode == "protected" {
            assert_ne!(sample["policy"].as_u64().unwrap() & 1, 0);
        }
        if !sample["rejected"].as_array().unwrap().is_empty() {
            assert!(!sample["after_error"].is_null());
        } else if sample["before_error"].is_null() {
            assert!(sample["after_error"].is_null(), "{sample}");
        }
    }
}
