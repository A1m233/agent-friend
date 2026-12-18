//! The public callback belongs to one dialing request. Service recovery
//! is local-only; only a current, consented user request may open a tunnel.
use super::*;

const VOICE: RuntimeServiceKind = RuntimeServiceKind::Voice;

pub(super) struct VoiceTunnel {
    pub(super) request_id: String,
    pub(super) public_url: String,
    pub(super) child: Child,
}

impl VoiceTunnel {
    fn is_live(&mut self) -> Result<bool, String> {
        self.child
            .try_wait()
            .map(|exit| exit.is_none())
            .map_err(|error| format!("voice_tunnel_unconfirmed: {error}"))
    }

    fn close(&mut self) -> Result<(), String> {
        if self.is_live()? {
            if let Err(error) = self.child.kill() {
                if self.is_live()? {
                    return Err(format!("voice_tunnel_unconfirmed: {error}"));
                }
            }
            self.child
                .wait()
                .map_err(|error| format!("voice_tunnel_unconfirmed: {error}"))?;
        }
        Ok(())
    }
}

impl Drop for VoiceTunnel {
    fn drop(&mut self) {
        if let Err(error) = self.close() {
            log::error!("failed to clean up voice callback: {error}");
        }
    }
}

impl RuntimeServiceSupervisor {
    pub(super) async fn retire_tunnel(&self, app: Option<&AppHandle>) -> Result<(), String> {
        let mut current = self.tunnel.lock().await;
        if let Some(tunnel) = current.as_mut() {
            if let Err(error) = tunnel.close() {
                // Do not lose the handle or launch local Voice behind a public
                // callback whose shutdown could not be established.
                drop(current);
                let slot_ref = self.slot(VOICE);
                let mut slot = slot_ref.lock().await;
                slot.fail(
                    RuntimeServicePhase::Blocked,
                    "voice_tunnel_unconfirmed",
                    error.clone(),
                );
                self.publish(app, &mut slot);
                return Err(error);
            }
        }
        *current = None;
        Ok(())
    }

    pub(in crate::runtime_services) async fn prepare_voice_runtime(
        &self,
        app: Option<&AppHandle>,
        request_id: &str,
        expected: &ExpectedService,
    ) -> Result<RuntimeServiceSnapshot, String> {
        let _admission = self.migration.read().await;
        crate::maintenance::check_open()?;
        crate::data_migration::journal::require_settled(&self.migration_work_dir)?;
        let operation = self.operation(VOICE);
        let _operation = operation.lock().await;
        self.discovery.check_open()?;
        if request_id.trim().is_empty() {
            return Err("missing_voice_request_id".into());
        }
        self.require_expected(VOICE, expected).await?;
        self.inspect_locked(app, VOICE, true).await;
        self.require_expected(VOICE, expected).await?;
        let slot_ref = self.slot(VOICE);
        {
            let slot = slot_ref.lock().await;
            if slot.recovery.manual_stop
                || !matches!(
                    slot.snapshot.phase,
                    RuntimeServicePhase::Ready | RuntimeServicePhase::Stopped
                )
            {
                return Err("voice_service_unavailable".into());
            }
        }
        let mut current = self.tunnel.lock().await;
        if let Some(tunnel) = current.as_mut() {
            if tunnel.is_live()? {
                let mut slot = slot_ref.lock().await;
                self.discovery.check_open()?;
                if slot.snapshot.phase != RuntimeServicePhase::Ready
                    || !expected.matches(&slot.snapshot)
                {
                    return Err("stale_service_control: Voice has changed".into());
                }
                if tunnel.request_id != request_id {
                    tunnel.request_id = request_id.to_owned();
                    self.publish(app, &mut slot);
                }
                return Ok(slot.snapshot.clone());
            }
        }
        drop(current);

        let launch_context = self.discovery.verified().await?;
        let cloudflared = Self::cloudflared_executable(&launch_context)?;
        let voice_port = launch_context.port(VOICE);
        let process_job = self.process_job.clone();
        self.stop_locked(app, VOICE, StopPurpose::Stop).await?;
        self.retire_tunnel(app).await?;
        let shutdown = self.discovery.shutdown_signal();
        let id = request_id.to_owned();
        let tunnel_result = tokio::task::spawn_blocking(move || {
            let (child, public_url) = spawn_quick_tunnel(
                &cloudflared,
                voice_port,
                process_job.as_deref(),
                &launch_context,
                &shutdown,
            )?;
            Ok::<_, String>(VoiceTunnel {
                child,
                public_url,
                request_id: id,
            })
        })
        .await
        .unwrap_or_else(|error| Err(format!("tunnel_task_failed: {error}")));

        let tunnel = match tunnel_result {
            Ok(tunnel) => tunnel,
            Err(error) => {
                let restore = self
                    .ensure_locked(app, VOICE, DEFAULT_RUNTIME_START_REASON, false)
                    .await;
                return Err(match restore {
                    Ok(_) => error,
                    Err(restore_error) => format!("{error}; voice_restore_failed: {restore_error}"),
                });
            }
        };

        {
            let mut current = self.tunnel.lock().await;
            self.discovery.check_open()?;
            *current = Some(tunnel);
        }
        match self
            .ensure_locked(app, VOICE, DEFAULT_RUNTIME_START_REASON, false)
            .await
        {
            Ok(snapshot) => Ok(snapshot),
            Err(error) => {
                self.retire_tunnel(app).await?;
                Err(error)
            }
        }
    }

    pub(in crate::runtime_services) async fn stop_voice_tunnel(
        &self,
        app: Option<&AppHandle>,
        request_id: &str,
    ) -> Result<RuntimeServiceSnapshot, String> {
        let _admission = self.migration.read().await;
        crate::maintenance::check_open()?;
        crate::data_migration::journal::require_settled(&self.migration_work_dir)?;
        let operation = self.operation(VOICE);
        let _operation = operation.lock().await;
        let owns_tunnel = self
            .tunnel
            .lock()
            .await
            .as_ref()
            .is_some_and(|current| current.request_id == request_id);
        if !owns_tunnel {
            return Ok(self.snapshot(VOICE).await);
        }
        // An active or pending call refuses shutdown. Leave its callback intact.
        let stopped = self.stop_locked(app, VOICE, StopPurpose::Stop).await?;
        self.retire_tunnel(app).await?;
        if stopped.desired {
            self.ensure_locked(app, VOICE, DEFAULT_RUNTIME_START_REASON, false)
                .await
        } else {
            Ok(stopped)
        }
    }
}
