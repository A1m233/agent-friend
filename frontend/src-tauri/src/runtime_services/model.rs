use crate::install_contract;
use serde::{Deserialize, Serialize};

#[derive(Clone, Copy, Debug, Deserialize, Eq, Hash, PartialEq, Serialize)]
#[serde(rename_all = "camelCase")]
pub enum RuntimeServiceKind {
    Bridge,
    Voice,
}

impl RuntimeServiceKind {
    pub fn command(self) -> &'static str {
        match self {
            Self::Bridge => "bridge",
            Self::Voice => "voice",
        }
    }

    pub fn module(self) -> &'static str {
        match self {
            Self::Bridge => "agent_bridge",
            Self::Voice => "voice_bridge",
        }
    }

    pub fn base_url(self) -> String {
        format!("http://127.0.0.1:{}", self.port())
    }

    pub fn port(self) -> u16 {
        let profile =
            install_contract::embedded_profile().expect("embedded install profile must be valid");
        match self {
            Self::Bridge => profile.bridge_port,
            Self::Voice => profile.voice_port,
        }
    }
}

#[derive(Clone, Copy, Debug, Eq, PartialEq, Serialize)]
#[serde(rename_all = "camelCase")]
pub enum RuntimeServicePhase {
    Stopped,
    Starting,
    Ready,
    Quiescing,
    Stopping,
    Blocked,
    Unavailable,
    Failed,
}

#[derive(Clone, Debug, Serialize)]
#[serde(rename_all = "camelCase")]
pub struct RuntimeServiceError {
    pub code: String,
    pub message: String,
    pub retryable: bool,
}

#[derive(Clone, Debug, Serialize)]
#[serde(rename_all = "camelCase")]
pub struct RuntimeServiceSnapshot {
    pub service: RuntimeServiceKind,
    pub host_id: String,
    pub instance_id: Option<String>,
    pub boot_generation: u64,
    pub revision: u64,
    pub desired: bool,
    pub recovering: bool,
    pub phase: RuntimeServicePhase,
    pub generation: u64,
    pub operation_id: Option<String>,
    pub error: Option<RuntimeServiceError>,
    pub last_error: Option<RuntimeServiceError>,
}

/// Compare the caller's original snapshot after admission, before changing anything.
#[derive(Clone, Debug, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct ExpectedService {
    pub service: RuntimeServiceKind,
    pub host_id: String,
    pub instance_id: Option<String>,
    pub revision: u64,
    pub generation: u64,
}

impl ExpectedService {
    pub(super) fn matches(&self, snapshot: &RuntimeServiceSnapshot) -> bool {
        self.service == snapshot.service
            && self.host_id == snapshot.host_id
            && self.instance_id == snapshot.instance_id
            && self.generation == snapshot.generation
            && self.revision == snapshot.revision
    }
}

#[derive(Clone, Debug, Deserialize, Eq, PartialEq)]
#[serde(rename_all = "camelCase")]
pub struct AgentTaskDemand {
    pub active: bool,
    pub queued: usize,
    pub running: usize,
}

#[derive(Clone, Debug, Deserialize, Eq, PartialEq)]
#[serde(rename_all = "camelCase")]
pub struct ImOnlineDemand {
    pub active: bool,
    pub binding_count: usize,
}

#[derive(Clone, Debug, Deserialize, Eq, PartialEq)]
#[serde(rename_all = "camelCase")]
pub struct BackgroundDemandSnapshot {
    pub agent_task: AgentTaskDemand,
    pub im_online: ImOnlineDemand,
}

impl RuntimeServiceSnapshot {
    pub fn stopped(service: RuntimeServiceKind) -> Self {
        Self {
            service,
            host_id: String::new(),
            instance_id: None,
            boot_generation: 0,
            revision: 0,
            desired: false,
            recovering: false,
            phase: RuntimeServicePhase::Stopped,
            generation: 0,
            operation_id: None,
            error: None,
            last_error: None,
        }
    }
}
