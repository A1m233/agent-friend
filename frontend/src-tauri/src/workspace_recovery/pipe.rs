use super::image_security::{created_at, handle, wide, Check, LocalMemory};
use std::{
    ffi::OsStr,
    fs::{File, OpenOptions},
    io::{Read, Write},
    mem::size_of,
    os::windows::{fs::OpenOptionsExt, io::FromRawHandle},
    process::Child,
    thread,
    time::{Duration, Instant},
};
use windows::{
    core::PCWSTR,
    Win32::{
        Foundation::{ERROR_PIPE_CONNECTED, ERROR_PIPE_LISTENING},
        Security::{
            Authorization::{
                ConvertStringSecurityDescriptorToSecurityDescriptorW, SDDL_REVISION_1,
            },
            PSECURITY_DESCRIPTOR, SECURITY_ATTRIBUTES,
        },
        Storage::FileSystem::{
            FILE_FLAG_FIRST_PIPE_INSTANCE, PIPE_ACCESS_DUPLEX, SECURITY_IDENTIFICATION,
        },
        System::Pipes::{
            ConnectNamedPipe, CreateNamedPipeW, GetNamedPipeClientProcessId,
            GetNamedPipeServerProcessId, PeekNamedPipe, SetNamedPipeHandleState, PIPE_NOWAIT,
            PIPE_READMODE_BYTE, PIPE_REJECT_REMOTE_CLIENTS, PIPE_TYPE_BYTE,
        },
    },
};

const PIPE_ERROR: &str = "workspace_admin_pipe_unavailable";
const MAX_FRAME: usize = 32 * 1024;
pub(super) struct HostPipe(File);

impl HostPipe {
    pub fn create(request: &str, sid: &str) -> Check<Self> {
        Self::server(
            &format!(r"\\.\pipe\agent-friend.workspace-maintenance.host.{request}"),
            sid,
        )
    }

    pub fn for_coordinator(id: &str, sid: &str) -> Check<Self> {
        Self::server(&Self::coordinator_name(id)?, sid)
    }

    fn coordinator_name(id: &str) -> Check<String> {
        if !super::protocol::request_id(id) {
            return Err(PIPE_ERROR);
        }
        Ok(format!(
            r"\\.\pipe\agent-friend.workspace-maintenance.coordinator.{id}"
        ))
    }

    fn server(name: &str, sid: &str) -> Check<Self> {
        let sddl = format!("D:P(A;;GA;;;SY)(A;;GA;;;BA)(A;;GA;;;{sid})");
        let mut descriptor = PSECURITY_DESCRIPTOR::default();
        unsafe {
            ConvertStringSecurityDescriptorToSecurityDescriptorW(
                PCWSTR(wide(OsStr::new(&sddl)).as_ptr()),
                SDDL_REVISION_1,
                &mut descriptor,
                None,
            )
        }
        .map_err(|_| PIPE_ERROR)?;
        let _allocation = LocalMemory(descriptor.0);
        let attrs = SECURITY_ATTRIBUTES {
            nLength: size_of::<SECURITY_ATTRIBUTES>() as u32,
            lpSecurityDescriptor: descriptor.0,
            bInheritHandle: false.into(),
        };
        let raw = unsafe {
            CreateNamedPipeW(
                PCWSTR(wide(OsStr::new(name)).as_ptr()),
                PIPE_ACCESS_DUPLEX | FILE_FLAG_FIRST_PIPE_INSTANCE,
                PIPE_NOWAIT | PIPE_TYPE_BYTE | PIPE_READMODE_BYTE | PIPE_REJECT_REMOTE_CLIENTS,
                1,
                65536,
                65536,
                0,
                Some(&attrs),
            )
        };
        if raw.is_invalid() {
            return Err(PIPE_ERROR);
        }
        Ok(Self(unsafe { File::from_raw_handle(raw.0) }))
    }

    pub fn open_coordinator(id: &str) -> Check<Self> {
        // The GUI creates the only server before spawning this process.
        let file = OpenOptions::new()
            .access_mode(0x100103)
            .share_mode(0)
            .security_qos_flags(SECURITY_IDENTIFICATION.0)
            .open(Self::coordinator_name(id)?)
            .map_err(|_| PIPE_ERROR)?;
        unsafe { SetNamedPipeHandleState(handle(&file), Some(&PIPE_NOWAIT), None, None) }
            .map_err(|_| PIPE_ERROR)?;
        Ok(Self(file))
    }

    pub fn server_pid(&self) -> Check<u32> {
        let mut pid = 0;
        unsafe { GetNamedPipeServerProcessId(handle(&self.0), &mut pid) }
            .map_err(|_| PIPE_ERROR)?;
        if pid == 0 {
            Err(PIPE_ERROR)
        } else {
            Ok(pid)
        }
    }

    fn available(&self) -> Check<u32> {
        let mut bytes = 0;
        unsafe { PeekNamedPipe(handle(&self.0), None, 0, None, Some(&mut bytes), None) }
            .map_err(|_| PIPE_ERROR)?;
        Ok(bytes)
    }

    /// The caller already granted the original request's Windows prompt. Wait only for
    /// its peer's next bytes. Closing the pipe or exiting the bound process ends observation.
    pub fn wait_for_uac_outcome(&self, broker: &mut Child) -> Check<()> {
        while self.available()? == 0 {
            child_live(broker)?;
            thread::sleep(Duration::from_millis(100));
        }
        Ok(())
    }

    // There are no further commands on a single-use connection after dispatch.
    pub fn client_still_waiting(&self) -> bool {
        self.available() == Ok(0)
    }

    pub fn connect(&self, broker: &mut Child, born: u64, deadline: Instant) -> Check<()> {
        let mut pid = 0;
        loop {
            match unsafe { ConnectNamedPipe(handle(&self.0), None) } {
                Ok(()) => {
                    // A nonblocking pipe may first transition to listening.
                    if unsafe { GetNamedPipeClientProcessId(handle(&self.0), &mut pid) }.is_ok()
                        && pid != 0
                    {
                        break;
                    }
                    wait(broker, deadline)?;
                }
                Err(e) if e.code() == ERROR_PIPE_CONNECTED.to_hresult() => {
                    unsafe { GetNamedPipeClientProcessId(handle(&self.0), &mut pid) }
                        .map_err(|_| PIPE_ERROR)?;
                    break;
                }
                Err(e) if e.code() == ERROR_PIPE_LISTENING.to_hresult() => {
                    wait(broker, deadline)?;
                }
                _ => return Err(PIPE_ERROR),
            }
        }
        if pid != broker.id()
            || created_at(handle(broker))? != born
            || broker.try_wait().map_err(|_| PIPE_ERROR)?.is_some()
        {
            return Err("workspace_admin_untrusted_broker");
        }
        Ok(())
    }

    fn read_exact(
        &mut self,
        mut out: &mut [u8],
        deadline: Instant,
        peer_live: &mut impl FnMut() -> Check<()>,
    ) -> Check<()> {
        while !out.is_empty() {
            if Instant::now() >= deadline {
                return Err("workspace_admin_timeout");
            }
            let available = self.available()?;
            if available == 0 {
                peer_live()?;
                thread::sleep(Duration::from_millis(10));
                continue;
            }
            let n = (available as usize).min(out.len());
            self.0.read_exact(&mut out[..n]).map_err(|_| PIPE_ERROR)?;
            out = &mut out[n..];
        }
        Ok(())
    }

    pub fn receive<T: serde::de::DeserializeOwned>(
        &mut self,
        child: &mut Child,
        deadline: Instant,
    ) -> Check<T> {
        self.receive_while(deadline, || child_live(child))
    }

    pub fn receive_while<T: serde::de::DeserializeOwned>(
        &mut self,
        deadline: Instant,
        mut peer_live: impl FnMut() -> Check<()>,
    ) -> Check<T> {
        let mut header = [0; 4];
        self.read_exact(&mut header, deadline, &mut peer_live)?;
        let size = u32::from_le_bytes(header) as usize;
        if !(1..=MAX_FRAME).contains(&size) {
            return Err("workspace_admin_invalid_frame");
        }
        let mut body = vec![0; size];
        self.read_exact(&mut body, deadline, &mut peer_live)?;
        serde_json::from_slice(&body).map_err(|_| "workspace_admin_invalid_frame")
    }

    pub fn send(&mut self, value: &impl serde::Serialize) -> Check<()> {
        let body = serde_json::to_vec(value).map_err(|_| PIPE_ERROR)?;
        if body.len() > MAX_FRAME {
            return Err(PIPE_ERROR);
        }
        self.0
            .write_all(&(body.len() as u32).to_le_bytes())
            .map_err(|_| PIPE_ERROR)?;
        self.0.write_all(&body).map_err(|_| PIPE_ERROR)
    }
}

fn wait(child: &mut Child, deadline: Instant) -> Check<()> {
    if Instant::now() >= deadline {
        return Err("workspace_admin_timeout");
    }
    child_live(child)?;
    thread::sleep(Duration::from_millis(20));
    Ok(())
}

fn child_live(child: &mut Child) -> Check<()> {
    if child.try_wait().map_err(|_| PIPE_ERROR)?.is_some() {
        Err("workspace_admin_broker_exited")
    } else {
        Ok(())
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::{
        os::windows::process::CommandExt,
        process::{Command, Stdio},
    };
    use windows::Win32::System::Threading::GetCurrentProcess;

    #[test]
    fn coordinator_pipe_detects_closed_and_pipelined_clients() {
        let sid =
            crate::workspace_recovery::image_security::host_user(unsafe { GetCurrentProcess() })
                .unwrap();
        let id = format!("{:032x}", rand::random::<u128>());
        let mut server = HostPipe::for_coordinator(&id, &sid).unwrap();
        assert!(HostPipe::for_coordinator(&id, &sid).is_err());
        let mut client = HostPipe::open_coordinator(&id).unwrap();
        assert_eq!(client.server_pid().unwrap(), std::process::id());
        // Client is the coordinator end. The GUI sends exactly one command.
        assert!(client.client_still_waiting());
        server.send(&"additional command").unwrap();
        assert!(!client.client_still_waiting());
        let deadline = Instant::now() + Duration::from_secs(2);
        let _: String = client.receive_while(deadline, || Ok(())).unwrap();
        assert!(client.client_still_waiting());
        drop(server);
        assert!(!client.client_still_waiting());
    }

    #[test]
    fn coordinator_server_rejects_connected_process_other_than_its_spawned_child() {
        let sid =
            crate::workspace_recovery::image_security::host_user(unsafe { GetCurrentProcess() })
                .unwrap();
        let id = format!("{:032x}", rand::random::<u128>());
        let server = HostPipe::for_coordinator(&id, &sid).unwrap();
        let _wrong_client = HostPipe::open_coordinator(&id).unwrap();
        let mut expected = Command::new(std::env::current_exe().unwrap())
            .args([
                "--exact",
                "workspace_recovery::coordinator_peer::tests::hold_test_peer",
            ])
            .env("AF_WORKSPACE_TEST_PEER_STDIN", "1")
            .creation_flags(0x0800_0000)
            .stdin(Stdio::piped())
            .stdout(Stdio::null())
            .stderr(Stdio::null())
            .spawn()
            .unwrap();
        let born = created_at(handle(&expected)).unwrap();
        let result = server.connect(&mut expected, born, Instant::now() + Duration::from_secs(3));
        drop(expected.stdin.take());
        assert!(expected.wait().unwrap().success());
        assert_eq!(result, Err("workspace_admin_untrusted_broker"));
    }
}
