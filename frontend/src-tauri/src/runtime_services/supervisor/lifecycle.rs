//! Authenticated, generation-bound control of a single owned service.
use super::{
    validate_readiness_identity, RuntimeLaunchContext, RuntimeServiceKind, RuntimeServiceSupervisor,
};
use serde_json::{json, Value};
use std::time::Duration;

const CONTROL_TIMEOUT: Duration = Duration::from_secs(2);
// The two 5s waits in the desktop shutdown protocol share one HTTP deadline.
const SHUTDOWN_TIMEOUT: Duration = Duration::from_secs(12);

#[derive(Clone, PartialEq, Eq)]
pub(super) struct BridgeBoot {
    pub(super) id: String,
    pub(super) generation: u64,
    pub(super) maintenance: bool,
}

pub(super) struct Readiness {
    pub(super) instance_id: String,
    pub(super) bridge_boot: Option<BridgeBoot>,
}

impl Readiness {
    pub(super) fn verify(
        body: &Value,
        service: RuntimeServiceKind,
        context: &RuntimeLaunchContext,
        generation: u64,
        maintenance: bool,
    ) -> Result<Option<Self>, String> {
        if body["status"] == "not_ready" {
            return Ok(None);
        }
        let expected = if maintenance { "maintenance" } else { "ready" };
        if body["status"] != expected || body["accepting"] != !maintenance {
            return Err("runtime_identity_mismatch: unexpected admission state".into());
        }
        validate_readiness_identity(body, service, context)?;
        if service == RuntimeServiceKind::Bridge {
            let runtime = &body["runtime"];
            let id = runtime["bridgeInstanceId"]
                .as_str()
                .filter(|id| !id.is_empty())
                .ok_or("runtime_identity_mismatch: missing Bridge instance")?;
            if runtime["supervisorGeneration"] != generation {
                return Err("runtime_identity_mismatch: unexpected Bridge generation".into());
            }
            let boot = BridgeBoot {
                id: id.to_owned(),
                generation,
                maintenance,
            };
            Ok(Some(Self {
                instance_id: boot.id.clone(),
                bridge_boot: Some(boot),
            }))
        } else {
            if body["supportsTargetedCalls"] != true || body["supervisorGeneration"] != generation {
                return Err("runtime_identity_mismatch: unsupported Voice call ownership".into());
            }
            let id = body["voiceInstanceId"]
                .as_str()
                .filter(|id| !id.is_empty())
                .ok_or("runtime_identity_mismatch: missing Voice instance")?;
            Ok(Some(Self {
                instance_id: id.to_owned(),
                bridge_boot: None,
            }))
        }
    }
}

#[derive(Copy, Clone, PartialEq, Eq, serde::Serialize)]
#[serde(rename_all = "snake_case")]
pub(super) enum StopPurpose {
    ConfigRestart,
    Stop,
    Exit,
    Migration,
}

impl StopPurpose {
    pub(super) fn for_restart(reason: &str) -> Self {
        match reason {
            "default_model_changed" | "model_provider_changed" | "request_settings_changed" => {
                Self::ConfigRestart
            }
            _ => Self::Stop,
        }
    }
}

pub(super) struct StopRequest {
    pub(super) service: RuntimeServiceKind,
    pub(super) purpose: StopPurpose,
    pub(super) generation: u64,
    pub(super) boot_generation: u64,
    pub(super) instance_id: Option<String>,
    pub(super) bridge_boot: Option<BridgeBoot>,
    pub(super) token: String,
}

impl StopRequest {
    fn payload(&self, purpose: StopPurpose, generation: u64) -> Value {
        match &self.bridge_boot {
            Some(boot) => json!({
                "purpose": purpose,
                "bridgeInstanceId": boot.id,
                "supervisorGeneration": boot.generation,
                "operationGeneration": generation
            }),
            // A service still starting may not have supplied its boot identity.
            // Its owner token permits an ordinary shutdown, never a resume.
            None => json!({}),
        }
    }
}

pub(super) enum Shutdown {
    Accepted,
    ActivityBlocked,
}

pub(super) struct ControlError {
    pub(super) code: &'static str,
    pub(super) message: String,
    pub(super) uncertain: bool,
}

impl ControlError {
    fn uncertain(error: impl ToString) -> Self {
        Self {
            code: "control_request_failed",
            message: error.to_string(),
            uncertain: true,
        }
    }
}

impl RuntimeServiceSupervisor {
    pub(super) async fn request_shutdown(
        &self,
        request: &StopRequest,
    ) -> Result<Shutdown, ControlError> {
        let service = request.service;
        let mut post = self
            .client
            .post(format!(
                "{}/internal/lifecycle/shutdown",
                self.lifecycle_url(service)
            ))
            .timeout(SHUTDOWN_TIMEOUT)
            .header("X-Agent-Friend-Lifecycle-Token", &request.token);
        if service == RuntimeServiceKind::Bridge {
            let mut payload = request.payload(request.purpose, request.generation);
            payload["grace_timeout"] = json!(5.0);
            payload["cancel_timeout"] = json!(5.0);
            post = post.json(&payload);
        }
        let response = post.send().await.map_err(ControlError::uncertain)?;
        let status = response.status();
        let body: Value = response.json().await.map_err(ControlError::uncertain)?;
        if status.is_success() && body["status"] == "shutting_down" {
            return Ok(Shutdown::Accepted);
        }
        if status == reqwest::StatusCode::CONFLICT {
            let code = body["detail"]["code"].as_str();
            match (service, code) {
                (RuntimeServiceKind::Bridge, Some("drain_timeout")) => {
                    if request.purpose != StopPurpose::ConfigRestart
                        || !request
                            .bridge_boot
                            .as_ref()
                            .is_some_and(|boot| !boot.maintenance)
                    {
                        return Err(ControlError {
                            code: "drain_timeout",
                            message: "bridge drain timed out".into(),
                            uncertain: false,
                        });
                    }
                }
                (RuntimeServiceKind::Voice, Some("voice_activity_blocked"))
                    if ["pendingCallIds", "activeCallIds"].iter().any(|key| {
                        body["detail"][*key]
                            .as_array()
                            .is_some_and(|calls| !calls.is_empty())
                    }) => {}
                _ => return Err(ControlError::uncertain("unrecognized shutdown conflict")),
            }
            let mut shutdown = self.discovery.shutdown_signal();
            self.discovery
                .check_open()
                .map_err(ControlError::uncertain)?;
            tokio::select! {
                biased;
                _ = shutdown.changed() => return Err(ControlError::uncertain("exit superseded restart")),
                result = self.verify_blocked_service(request) => result.map_err(ControlError::uncertain)?,
            }
            return Ok(Shutdown::ActivityBlocked);
        }
        Err(ControlError {
            code: "shutdown_rejected",
            message: format!("unexpected lifecycle shutdown response (HTTP {status})"),
            uncertain: true,
        })
    }

    async fn verify_blocked_service(&self, request: &StopRequest) -> Result<(), String> {
        let context = self.discovery.verified().await?;
        let service = request.service;
        let generation = if let Some(boot) = &request.bridge_boot {
            self.discovery.check_open()?;
            let response = self
                .client
                .post(format!(
                    "{}/internal/lifecycle/resume",
                    self.lifecycle_url(service)
                ))
                .timeout(CONTROL_TIMEOUT)
                .header("X-Agent-Friend-Lifecycle-Token", &request.token)
                .json(&request.payload(request.purpose, request.generation))
                .send()
                .await
                .map_err(|error| error.to_string())?;
            if !response.status().is_success() {
                return Err(format!(
                    "bridge resume rejected: HTTP {}",
                    response.status()
                ));
            }
            let body: Value = response.json().await.map_err(|error| error.to_string())?;
            let ready = Readiness::verify(&body, service, &context, boot.generation, false)?;
            if ready.and_then(|ready| ready.bridge_boot).as_ref() != Some(boot) {
                return Err("bridge resume identity unconfirmed".into());
            }
            boot.generation
        } else {
            // Voice refuses before quiescing when a call is active. It has no
            // resume operation. Check actual readiness separately from Bridge.
            request.boot_generation
        };
        self.discovery.check_open()?;
        let ready = tokio::time::timeout(
            CONTROL_TIMEOUT,
            self.readiness(service, &request.token, &context, generation, false),
        )
        .await
        .map_err(|_| "readiness probe timed out")??
        .ok_or("service did not confirm admission")?;
        if ready.bridge_boot != request.bridge_boot
            || request.instance_id.as_ref() != Some(&ready.instance_id)
        {
            return Err("service instance changed during resume".into());
        }
        context.validate_activation()
    }

    pub(super) async fn revoke_resume(
        &self,
        request: &StopRequest,
        generation: u64,
    ) -> Result<(), String> {
        let response = self
            .client
            .post(format!(
                "{}/internal/lifecycle/quiesce",
                self.lifecycle_url(request.service)
            ))
            .header("X-Agent-Friend-Lifecycle-Token", &request.token)
            .timeout(CONTROL_TIMEOUT)
            .json(&request.payload(StopPurpose::Stop, generation))
            .send()
            .await
            .map_err(|error| error.to_string())?;
        if !response.status().is_success() {
            return Err(format!("HTTP {}", response.status()));
        }
        let body: Value = response.json().await.map_err(|error| error.to_string())?;
        if body["accepting"] != false {
            return Err("admission closure unconfirmed".into());
        }
        Ok(())
    }
}
