use super::*;

struct State(PathBuf);

impl Drop for State {
    fn drop(&mut self) {
        for name in ["junction", "untrusted", "admin-results", "admin-code"] {
            let _ = fs::remove_dir(self.0.join(name));
        }
        let _ = fs::remove_file(self.0.join("admin-requests/ticket.json"));
        let _ = fs::remove_dir(self.0.join("admin-requests"));
        for name in ["workspace-recoveries.json", "workspace-recoveries.lock"] {
            let _ = fs::remove_file(self.0.join(name));
        }
        let _ = fs::remove_dir(&self.0);
    }
}

fn publish(state: &Path, previous: u32) {
    let repo = Path::new(env!("CARGO_MANIFEST_DIR")).join("../..");
    let output = Command::new(repo.join(".venv/Scripts/python.exe"))
        .args(["-I", "-B", "-c"])
        .arg(
            r#"
import sys
from pathlib import Path
from agent.command_runtime.lifecycle.windows import protect_directory
from agent.session_workspaces.recovery import _Journal

state, previous = Path(sys.argv[1]), int(sys.argv[2])
if not previous:
    protect_directory(state)
with _Journal(state).record() as index:
    op = index["operations"].setdefault("test", {"version": 0})
    assert op["version"] == previous
    op["version"] += 1
"#,
        )
        .arg(state)
        .arg(previous.to_string())
        .env("LITELLM_LOCAL_MODEL_COST_MAP", "True")
        .output()
        .expect("workspace Python is required for the Bridge journal test");
    assert!(
        output.status.success(),
        "{}",
        String::from_utf8_lossy(&output.stderr)
    );
}

#[test]
fn coordinator_allows_bridge_publication_while_pinning_private_state() {
    let sid = security::host_user(unsafe { GetCurrentProcess() }).unwrap();
    let path = std::env::temp_dir().join(format!("af-state-pin-{:032x}", rand::random::<u128>()));
    assert!(!path.exists());
    let state = State(path);
    publish(&state.0, 0);
    let mut pins = Pins::default();
    pins.workspace_state(&state.0, &sid).unwrap();
    let request = state.0.join("admin-requests");
    fs::create_dir(&request).unwrap();
    let ticket = request.join("ticket.json");
    fs::write(&ticket, b"fixture").unwrap();
    let _ticket = pins.image(&ticket, &sid).unwrap();
    let results = private_dir(&mut pins, &state.0, "admin-results", &sid, false).unwrap();
    private_dir(&mut pins, &state.0, "admin-code", &sid, false).unwrap();

    // Exercise the actual replacement after all stricter descendants have been pinned.
    publish(&state.0, 1);
    let index = fs::read(state.0.join("workspace-recoveries.json")).unwrap();
    let data: serde_json::Value = serde_json::from_slice(&index).unwrap();
    assert_eq!(data["operations"]["test"]["version"], 2);
    assert!(OpenOptions::new().write(true).open(&ticket).is_err());
    assert_eq!(
        fs::rename(&state.0, state.0.with_extension("moved"))
            .unwrap_err()
            .raw_os_error(),
        Some(32)
    );
    assert_eq!(
        OpenOptions::new()
            .access_mode(0x10000) // DELETE
            .share_mode(7)
            .custom_flags(windows::Win32::Storage::FileSystem::FILE_FLAG_BACKUP_SEMANTICS.0)
            .open(&state.0)
            .unwrap_err()
            .raw_os_error(),
        Some(32)
    );

    // A read-only grant passes the general ancestor check but violates the private ACL.
    let untrusted = state.0.join("untrusted");
    fs::create_dir(&untrusted).unwrap();
    let system = PathBuf::from(std::env::var_os("SYSTEMROOT").unwrap()).join("System32");
    let grant = Command::new(system.join("icacls.exe"))
        .arg(&untrusted)
        .args(["/grant", "*S-1-5-11:R"])
        .output()
        .unwrap();
    assert!(grant.status.success());
    let mut other = Pins::default();
    other.directory(&untrusted, &sid, false).unwrap();
    assert!(other.workspace_state(&untrusted, &sid).is_err());

    let link = state.0.join("junction");
    let junction = Command::new(system.join("WindowsPowerShell/v1.0/powershell.exe"))
        .args(["-NoProfile", "-NonInteractive", "-Command"])
        .arg("New-Item -ItemType Junction -Path $env:AF_LINK -Target $env:AF_TARGET -ErrorAction Stop | Out-Null")
        .env("AF_LINK", &link)
        .env("AF_TARGET", &results)
        .output()
        .unwrap();
    assert!(junction.status.success());
    other.workspace_state(&results, &sid).unwrap();
    assert!(other.workspace_state(&link, &sid).is_err());
}
