use super::{
    identity::{self, Host},
    protocol::{Attempt, Pending, WindowIntent},
    Outcome,
};
use crate::{
    app_updates::{cache_dir, download, state_dir},
    workspace_recovery::image_security::{self as security, Pins},
};
use std::{
    fs::{self, File, OpenOptions},
    io::{self, BufRead, Read, Write},
    os::windows::{fs::OpenOptionsExt, process::CommandExt},
    path::{Path, PathBuf},
    process::{Child, Command, Stdio},
    sync::{mpsc, OnceLock},
    thread,
    time::Duration,
};
use tauri::{AppHandle, Manager};
use windows::Win32::{
    Foundation::{ERROR_SHARING_VIOLATION, HWND, WAIT_OBJECT_0},
    System::Threading::{WaitForSingleObject, CREATE_NO_WINDOW},
    UI::WindowsAndMessaging::{ShowWindow, SW_SHOWMINNOACTIVE, SW_SHOWNA},
};

const WORKER_ARG: &str = "--af-internal-update-handoff";
const GUARD: &str = "handoff.lock";
const RECORD: &str = "handoff.json";
const WORKER: &str = "update-host.exe";
const FAILED: &str = "update_handoff_failed";
const READY: u8 = 1;
const COMMIT: u8 = 2;
const LIMIT: u64 = 4096;

fn in_progress(dir: &Path) -> bool {
    File::open(dir.join(GUARD))
        .is_err_and(|error| error.raw_os_error() == Some(ERROR_SHARING_VIOLATION.0 as i32))
}

fn acquire(dir: &Path) -> Result<File, String> {
    OpenOptions::new()
        .share_mode(0)
        .create(true)
        .truncate(false)
        .write(true)
        .open(dir.join(GUARD))
        .map_err(|_| "update_in_progress".into())
}

/// Called before the normal single-instance handler. A second click while
/// NSIS is replacing the shell must not start services or focus any window.
pub fn run_internal() -> Option<i32> {
    let mut args = std::env::args_os().skip(1);
    if args.next().is_some_and(|arg| arg == WORKER_ARG) {
        if args.next().is_some() || identity::production().is_none() {
            return Some(1);
        }
        return Some(i32::from(run_worker().is_err()));
    }
    if identity::production().is_none() {
        return None;
    }
    if std::env::current_exe()
        .ok()
        .is_some_and(|path| path.file_name().is_some_and(|name| name == WORKER))
    {
        return Some(1);
    }
    let dir = state_dir();
    if in_progress(&dir) {
        // The one process the worker launched can get here before CreateProcess
        // returns to its parent. A normal second click has a different parent.
        let expected = read_record(&dir).is_some_and(|pending| {
            identity::launched_by(&worker_dir(&pending.attempt).join(WORKER)).is_ok()
        });
        if !expected && in_progress(&dir) {
            return Some(0);
        }
    }
    None
}

fn read_record(dir: &Path) -> Option<Pending> {
    let mut bytes = Vec::new();
    File::open(dir.join(RECORD))
        .ok()?
        .take(LIMIT + 1)
        .read_to_end(&mut bytes)
        .ok()?;
    if bytes.len() as u64 > LIMIT {
        return None;
    }
    let pending: Pending = serde_json::from_slice(&bytes).ok()?;
    pending.attempt.valid().then_some(pending)
}

fn persist(dir: &Path, pending: &Pending) -> Result<(), String> {
    let tmp = dir.join(format!("{}.tmp", pending.attempt.nonce));
    let mut out = File::create_new(&tmp).map_err(|_| FAILED)?;
    let result = serde_json::to_writer(&mut out, pending)
        .map_err(|_| FAILED)
        .and_then(|()| out.sync_all().map_err(|_| FAILED));
    drop(out);
    if result.is_err() || fs::rename(&tmp, dir.join(RECORD)).is_err() {
        let _ = fs::remove_file(tmp);
        return Err(FAILED.into());
    }
    Ok(())
}

fn worker_dir(attempt: &Attempt) -> PathBuf {
    state_dir().join(format!("worker-{}", attempt.nonce))
}

fn cleanup(dir: &Path) {
    // Only remove this attempt's two known entries, never the cache tree.
    let Ok(sid) = security::host_user(identity::current()) else {
        return;
    };
    for _ in 0..40 {
        let mut pins = Pins::default();
        if pins.private_directory(dir, &sid).is_err() {
            break;
        }
        let _ = fs::remove_file(dir.join(WORKER));
        drop(pins);
        if fs::remove_dir(dir).is_ok() || !dir.exists() {
            break;
        }
        thread::sleep(Duration::from_millis(100));
    }
}

/// Stdin is the live, single-use commit capability. Drop closes it before
/// waiting for cancellation. No record or command line can replay the commit.
pub(crate) struct Prepared {
    child: Option<Child>,
    attempt: Attempt,
    app: Option<AppHandle>,
    staged: bool,
}

impl Drop for Prepared {
    fn drop(&mut self) {
        if let Some(mut child) = self.child.take() {
            drop(child.stdin.take());
            if self.staged {
                let _ = fs::remove_file(state_dir().join(RECORD));
            }
            let dir = worker_dir(&self.attempt);
            thread::spawn(move || {
                let _ = child.wait();
                cleanup(&dir);
            });
        }
    }
}

impl Prepared {
    /// Finish all potentially slow window and disk work before the final veto.
    pub(crate) fn stage(&mut self) -> Result<(), String> {
        let pending = Pending {
            attempt: self.attempt.clone(),
            windows: self.app.as_ref().map(window_intent).transpose()?,
        };
        persist(&state_dir(), &pending)?;
        self.staged = true;
        Ok(())
    }

    pub(crate) fn commit(mut self) -> Result<(), String> {
        if !self.staged {
            return Err(FAILED.into());
        }
        let pipe = self
            .child
            .as_mut()
            .and_then(|child| child.stdin.as_mut())
            .ok_or(FAILED)?;
        pipe.write_all(&[COMMIT]).map_err(|_| FAILED)?;
        // Do not reap from the exiting parent. The relaunched app cleans up
        // the pinned, temporary image once this worker has returned.
        self.child.take();
        Ok(())
    }
}

pub(crate) fn prepare(
    app: &AppHandle,
    version: &str,
    build_id: &str,
    sha256: &str,
) -> Result<Prepared, String> {
    start(Some(app.clone()), version, build_id, sha256)
}

pub(crate) fn prepare_startup(
    _: &AppHandle,
    version: &str,
    build_id: &str,
    sha256: &str,
) -> Result<Prepared, String> {
    start(None, version, build_id, sha256)
}

fn start(
    app: Option<AppHandle>,
    version: &str,
    build_id: &str,
    sha256: &str,
) -> Result<Prepared, String> {
    let attempt = Attempt {
        nonce: format!("{:032x}", rand::random::<u128>()),
        version: version.to_owned(),
        build_id: build_id.to_owned(),
        sha256: sha256.to_owned(),
    };
    let mut pins = Pins::default();
    let (host, mut source) = Host::bind(&mut pins, identity::current())?;
    if !attempt.upgrade_from(&host.build) {
        return Err(FAILED.into());
    }
    let root = state_dir();
    fs::create_dir_all(&root).map_err(|_| FAILED)?;
    pins.private_directory(&root, &host.sid)?;
    let install = host
        .exe
        .parent()
        .ok_or(FAILED)?
        .canonicalize()
        .map_err(|_| FAILED)?;
    if root
        .canonicalize()
        .map_err(|_| FAILED)?
        .starts_with(&install)
    {
        return Err(FAILED.into());
    }
    let dir = worker_dir(&attempt);
    fs::create_dir(&dir).map_err(|_| FAILED)?;
    let mut spawn = || -> Result<Child, String> {
        pins.private_directory(&dir, &host.sid)?;
        let path = dir.join(WORKER);
        let mut copy = File::create_new(&path).map_err(|_| FAILED)?;
        io::copy(&mut source, &mut copy).map_err(|_| FAILED)?;
        drop(copy);
        let mut image = pins.image(&path, &host.sid)?;
        if security::digest(&mut image)? != security::digest(&mut source)? {
            return Err(FAILED.into());
        }
        Command::new(path)
            .arg(WORKER_ARG)
            .current_dir(&dir)
            .creation_flags(CREATE_NO_WINDOW.0)
            .stdin(Stdio::piped())
            .stdout(Stdio::piped())
            .stderr(Stdio::null())
            .spawn()
            .map_err(|_| FAILED.into())
    };
    let result = spawn();
    drop(pins);
    let child = result.inspect_err(|_| cleanup(&dir))?;
    let mut prepared = Prepared {
        child: Some(child),
        attempt,
        app,
        staged: false,
    };
    let child = prepared.child.as_mut().ok_or(FAILED)?;
    let pipe = child.stdin.as_mut().ok_or(FAILED)?;
    serde_json::to_writer(&mut *pipe, &prepared.attempt).map_err(|_| FAILED)?;
    pipe.write_all(b"\n").map_err(|_| FAILED)?;
    let output = child.stdout.take().ok_or(FAILED)?;
    expect_byte(output, READY)?;
    Ok(prepared)
}

fn expect_byte(mut input: impl Read + Send + 'static, expected: u8) -> Result<(), String> {
    let (tx, rx) = mpsc::channel();
    thread::spawn(move || {
        let mut byte = [0u8; 1];
        let _ = tx.send(input.read_exact(&mut byte).is_ok() && byte[0] == expected);
    });
    if rx.recv_timeout(Duration::from_secs(120)) != Ok(true) {
        return Err(FAILED.into());
    }
    Ok(())
}

fn committed(
    dir: &Path,
    attempt: &Attempt,
    input: impl Read + Send + 'static,
) -> Result<(), String> {
    expect_byte(input, COMMIT)?;
    if !read_record(dir).is_some_and(|pending| pending.attempt == *attempt) {
        return Err(FAILED.into());
    }
    Ok(())
}

fn lock_installer(attempt: &Attempt) -> Result<download::VerifiedInstaller, String> {
    download::lock_installer(
        &cache_dir(),
        &attempt.version,
        &attempt.build_id,
        &attempt.sha256,
    )
}

fn run_worker() -> Result<(), String> {
    let parent = identity::parent()?;
    let mut pins = Pins::default();
    let (host, mut original) = Host::bind(&mut pins, security::handle(&parent))?;
    let mut input = io::stdin().lock();
    let mut line = Vec::new();
    input
        .by_ref()
        .take(LIMIT)
        .read_until(b'\n', &mut line)
        .map_err(|_| FAILED)?;
    drop(input);
    let attempt: Attempt = serde_json::from_slice(&line).map_err(|_| FAILED)?;
    if !attempt.upgrade_from(&host.build) {
        return Err(FAILED.into());
    }
    let mut worker_pins = Pins::default();
    worker_pins.private_directory(&state_dir(), &host.sid)?;
    worker_pins.private_directory(&cache_dir(), &host.sid)?;
    let (mut image, _) = security::pin_executable(
        &mut worker_pins,
        identity::current(),
        &host.sid,
        &worker_dir(&attempt).join(WORKER),
    )?;
    let original_digest = security::digest(&mut original)?;
    if security::digest(&mut image)? != original_digest {
        return Err(FAILED.into());
    }
    let installer = lock_installer(&attempt)?;
    let guard = acquire(&state_dir())?;
    io::stdout()
        .write_all(&[READY])
        .and_then(|()| io::stdout().flush())
        .map_err(|_| FAILED)?;
    committed(&state_dir(), &attempt, io::stdin())?;
    if unsafe { WaitForSingleObject(security::handle(&parent), 120_000) } != WAIT_OBJECT_0 {
        return Err(FAILED.into());
    }
    host.unchanged()?;
    // Release the old installation image first. Keep the verified installer
    // pinned from preparation through the end of NSIS, and verify again after
    // exit so even a manifest change cannot authorize a different package.
    drop((original, pins));
    if let Ok(verified) = lock_installer(&attempt) {
        if let Ok(mut nsis) = Command::new(verified.path())
            .arg("/S")
            .current_dir(cache_dir())
            .creation_flags(CREATE_NO_WINDOW.0)
            .stdin(Stdio::null())
            .stdout(Stdio::null())
            .stderr(Stdio::null())
            .spawn()
        {
            // If we cannot prove the installer exited, do not race it. Its
            // transaction, not the process exit code, decides what may start.
            nsis.wait().map_err(|_| FAILED)?;
        }
    }
    drop(installer);
    let _image = host.restart_image(&mut worker_pins, &attempt, &original_digest)?;
    Command::new(&host.exe)
        .current_dir(host.exe.parent().ok_or(FAILED)?)
        .stdin(Stdio::null())
        .stdout(Stdio::null())
        .stderr(Stdio::null())
        .spawn()
        .map_err(|_| FAILED)?;
    drop(guard);
    Ok(())
}

fn window_intent(app: &AppHandle) -> Result<WindowIntent, String> {
    let chat = app.get_webview_window("chat").ok_or(FAILED)?;
    Ok(WindowIntent {
        pet: crate::pet_display_recovery::desired_visibility(app).ok_or(FAILED)?,
        chat: chat.is_visible().map_err(|_| FAILED)?,
        minimized: chat.is_minimized().map_err(|_| FAILED)?,
    })
}

// Load once on the primary instance. Window setup and service readiness can
// happen in either order, so consuming one must not discard the other.
fn startup() -> Option<&'static Pending> {
    static STARTUP: OnceLock<Option<Pending>> = OnceLock::new();
    STARTUP
        .get_or_init(|| {
            identity::production()?;
            let pending = read_record(&state_dir())?;
            let dir = worker_dir(&pending.attempt);
            thread::spawn(move || cleanup(&dir));
            Some(pending)
        })
        .as_ref()
}

pub(crate) fn is_relaunch() -> bool {
    startup().is_some()
}

pub(crate) fn restore_windows(app: &AppHandle) -> bool {
    let Some(intent) = startup().and_then(|pending| pending.windows) else {
        return false;
    };
    // App startup initializes the pet's desired state to visible. An initial
    // WTS lock observation may temporarily conceal it until the next unlock.
    if intent.pet {
        if let Some(hwnd) = app
            .get_webview_window("pet")
            .and_then(|pet| pet.hwnd().ok())
        {
            let _ = unsafe { ShowWindow(HWND(hwnd.0), SW_SHOWNA) };
        }
    } else if let Err(error) =
        crate::pet_display_recovery::set_desired_visibility(app, false, "app-update-restore")
    {
        log::warn!("could not restore hidden pet after update: {error}");
    }
    if intent.chat {
        if let Some(chat) = app.get_webview_window("chat") {
            if let Err(error) =
                crate::window_placement::place_window_before_show(&chat.as_ref().window())
            {
                log::warn!("could not restore chat placement after update: {error}");
            }
            if let Ok(hwnd) = chat.hwnd() {
                let mode = if intent.minimized {
                    SW_SHOWMINNOACTIVE
                } else {
                    SW_SHOWNA
                };
                let _ = unsafe { ShowWindow(HWND(hwnd.0), mode) };
            }
        }
    }
    true
}

pub(crate) fn take_result() -> Option<Outcome> {
    static TAKEN: OnceLock<()> = OnceLock::new();
    let pending = startup()?;
    TAKEN.set(()).ok()?;
    let target = &pending.attempt;
    let installed = Host::bind(&mut Pins::default(), identity::current())
        .is_ok_and(|(host, _)| host.running_target(target));
    Some(Outcome {
        version: target.version.clone(),
        build_id: target.build_id.clone(),
        installed,
    })
}

pub(crate) fn acknowledge_result() {
    if let Some(pending) = startup() {
        if read_record(&state_dir()).as_ref() == Some(pending) {
            let _ = fs::remove_file(state_dir().join(RECORD));
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn fixture() -> Pending {
        Pending {
            attempt: Attempt {
                nonce: "ab".repeat(16),
                version: "2.4.0".into(),
                build_id: "build-1".into(),
                sha256: "fa".repeat(32),
            },
            windows: None,
        }
    }

    #[test]
    fn child_requires_a_live_commit_even_with_a_persisted_attempt() {
        const DIRECTORY: &str = "AF_TEST_HANDOFF_DIRECTORY";
        const EXPECT: &str = "AF_TEST_HANDOFF_COMMITTED";
        const NAME: &str = "app_updates::handoff::worker::tests::child_requires_a_live_commit_even_with_a_persisted_attempt";
        let pending = fixture();
        if let Some(path) = std::env::var_os(DIRECTORY) {
            let dir = PathBuf::from(path);
            let _parent = identity::parent().unwrap();
            let _guard = acquire(&dir).unwrap();
            // libtest owns stdout. Keep the readiness byte on a separate pipe.
            io::stderr().write_all(&[READY]).unwrap();
            let accepted = committed(&dir, &pending.attempt, io::stdin()).is_ok();
            assert_eq!(accepted, std::env::var(EXPECT).unwrap() == "yes");
            return;
        }
        let dir = std::env::temp_dir().join(format!("af-handoff-{:032x}", rand::random::<u128>()));
        fs::create_dir(&dir).unwrap();
        persist(&dir, &pending).unwrap();
        for commit in [false, true] {
            let mut child = Command::new(std::env::current_exe().unwrap())
                .args(["--exact", NAME, "--nocapture"])
                .env(DIRECTORY, &dir)
                .env(EXPECT, if commit { "yes" } else { "no" })
                .creation_flags(CREATE_NO_WINDOW.0)
                .stdin(Stdio::piped())
                .stdout(Stdio::null())
                .stderr(Stdio::piped())
                .spawn()
                .unwrap();
            expect_byte(child.stderr.take().unwrap(), READY).unwrap();
            assert!(in_progress(&dir));
            let mut pipe = child.stdin.take().unwrap();
            if commit {
                pipe.write_all(&[COMMIT]).unwrap();
            }
            drop(pipe);
            assert!(child.wait().unwrap().success());
            assert!(!in_progress(&dir));
        }
        fs::remove_file(dir.join(RECORD)).unwrap();
        fs::remove_file(dir.join(GUARD)).unwrap();
        fs::remove_dir(dir).unwrap();
    }

    #[test]
    fn guard_blocks_duplicate_launch_only_for_the_lifetime_of_the_worker() {
        let dir = std::env::temp_dir().join(format!("af-handoff-{:032x}", rand::random::<u128>()));
        fs::create_dir(&dir).unwrap();
        assert!(!in_progress(&dir));
        let guard = acquire(&dir).unwrap();
        assert!(in_progress(&dir));
        assert!(acquire(&dir).is_err());
        drop(guard);
        assert!(!in_progress(&dir));
        fs::remove_file(dir.join(GUARD)).unwrap();
        fs::remove_dir(dir).unwrap();
    }

    #[test]
    fn durable_attempt_preserves_hidden_or_minimized_intent_and_rejects_corruption() {
        let dir = std::env::temp_dir().join(format!("af-handoff-{:032x}", rand::random::<u128>()));
        fs::create_dir(&dir).unwrap();
        let mut pending = fixture();
        persist(&dir, &pending).unwrap();
        assert_eq!(read_record(&dir).as_ref(), Some(&pending));
        // Dropping Prepared closes the pipe. Neither EOF nor a stale command
        // from another attempt may authorize an installation.
        assert!(committed(&dir, &pending.attempt, io::empty()).is_err());
        assert!(committed(&dir, &pending.attempt, io::Cursor::new([READY])).is_err());
        let mut stale = pending.attempt.clone();
        stale.nonce = "cd".repeat(16);
        assert!(committed(&dir, &stale, io::Cursor::new([COMMIT])).is_err());
        assert!(committed(&dir, &pending.attempt, io::Cursor::new([COMMIT])).is_ok());
        pending.windows = Some(WindowIntent {
            pet: false,
            chat: true,
            minimized: true,
        });
        persist(&dir, &pending).unwrap();
        assert_eq!(read_record(&dir).as_ref(), Some(&pending));
        fs::write(dir.join(RECORD), b"{").unwrap();
        assert!(read_record(&dir).is_none());
        fs::write(dir.join(RECORD), vec![0; LIMIT as usize + 1]).unwrap();
        assert!(read_record(&dir).is_none());
        fs::remove_file(dir.join(RECORD)).unwrap();
        fs::remove_dir(dir).unwrap();
    }
}
