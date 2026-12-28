//! Bind privileged update requests to an owned service. The caller never sees
//! the lifecycle token and cannot supply a service URL.
use super::{
    RuntimeServiceKind, RuntimeServicePhase, RuntimeServiceSnapshot, RuntimeServiceSupervisor,
};
use crate::runtime_services::process::TreeStatus;
use serde::de::DeserializeOwned;
use serde_json::Value;
use std::{sync::OnceLock, time::Duration};

fn client() -> Result<&'static reqwest::Client, String> {
    static LOCAL: OnceLock<reqwest::Result<reqwest::Client>> = OnceLock::new();
    LOCAL
        .get_or_init(|| {
            reqwest::Client::builder()
                .no_proxy()
                .redirect(reqwest::redirect::Policy::none())
                .build()
        })
        .as_ref()
        .map_err(|_| "service_unavailable".to_string())
}

impl RuntimeServiceSupervisor {
    /// Exclude concurrent start, recovery, migration and restart operations.
    /// Exit still supersedes the reservation via discovery.shutdown().
    pub(crate) fn reserve_for_update(
        &self,
    ) -> Result<tokio::sync::OwnedRwLockWriteGuard<()>, String> {
        self.discovery.check_open()?;
        self.migration
            .clone()
            .try_write_owned()
            .map_err(|_| "service_busy".to_string())
    }

    async fn update_token(&self, expected: &RuntimeServiceSnapshot) -> Option<String> {
        let slot_ref = self.slot(expected.service);
        let mut slot = slot_ref.lock().await;
        self.discovery.check_open().ok()?;
        if slot.maintenance
            || slot.snapshot.phase != RuntimeServicePhase::Ready
            || slot.snapshot.host_id != expected.host_id
            || slot.snapshot.generation != expected.generation
            || slot.snapshot.boot_generation != expected.boot_generation
            || slot.snapshot.instance_id.as_deref()? != expected.instance_id.as_deref()?
            || !matches!(
                slot.child.as_mut()?.status(),
                Ok(TreeStatus::Running | TreeStatus::DescendantsOnly)
            )
        {
            return None;
        }
        slot.token.clone()
    }

    pub(crate) async fn update_post<T: DeserializeOwned>(
        &self,
        expected: &RuntimeServiceSnapshot,
        path: &'static str,
        payload: Value,
    ) -> Result<T, String> {
        self.update_post_with_timeout(expected, path, payload, Duration::from_secs(3))
            .await
    }

    pub(crate) async fn update_post_with_timeout<T: DeserializeOwned>(
        &self,
        expected: &RuntimeServiceSnapshot,
        path: &'static str,
        payload: Value,
        timeout: Duration,
    ) -> Result<T, String> {
        let error = match expected.service {
            RuntimeServiceKind::Bridge => "bridge_unavailable",
            RuntimeServiceKind::Voice => "voice_unavailable",
        };
        let token = self.update_token(expected).await.ok_or(error)?;
        let mut response = client()?
            .post(format!("{}{path}", self.lifecycle_url(expected.service)))
            .timeout(timeout)
            .header("X-Agent-Friend-Lifecycle-Token", &token)
            .json(&payload)
            .send()
            .await
            .map_err(|_| error)?;
        if response.status() != reqwest::StatusCode::OK {
            return Err(error.into());
        }
        // Keep both control replies and the optional notes summary bounded.
        let mut bytes = Vec::new();
        while let Some(chunk) = response.chunk().await.map_err(|_| error)? {
            if bytes.len() + chunk.len() > 16 * 1024 {
                return Err(error.into());
            }
            bytes.extend_from_slice(&chunk);
        }
        let body = serde_json::from_slice(&bytes).map_err(|_| error)?;
        // Never execute a claim or trust a reservation from a retired owner.
        if self.update_token(expected).await.as_ref() != Some(&token) {
            return Err(error.into());
        }
        Ok(body)
    }
}
