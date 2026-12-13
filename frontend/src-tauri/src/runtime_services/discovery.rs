use super::supervisor::RuntimeLaunchContext;
use std::sync::{Arc, Mutex};
use tokio::sync::watch;

type Outcome = Result<Arc<RuntimeLaunchContext>, String>;
type Verify = dyn Fn(&watch::Receiver<bool>) -> Result<RuntimeLaunchContext, String> + Send + Sync;

/// Each attempt has its own result channel. Dropping a caller never cancels a shared check.
pub(super) struct Discovery {
    verify: Arc<Verify>,
    attempt: Mutex<Option<watch::Sender<Option<Outcome>>>>,
    shutdown: watch::Sender<bool>,
    retry: watch::Sender<()>,
}

impl Discovery {
    pub(super) fn new(
        verify: impl Fn(&watch::Receiver<bool>) -> Result<RuntimeLaunchContext, String>
            + Send
            + Sync
            + 'static,
    ) -> Self {
        Self {
            verify: Arc::new(verify),
            attempt: Mutex::new(None),
            shutdown: watch::channel(false).0,
            retry: watch::channel(()).0,
        }
    }

    pub(super) fn check_open(&self) -> Result<(), String> {
        Self::check_cancelled(&self.shutdown.subscribe())
    }

    pub(super) fn shutdown_signal(&self) -> watch::Receiver<bool> {
        self.shutdown.subscribe()
    }

    pub(super) fn retry_signal(&self) -> watch::Receiver<()> {
        self.retry.subscribe()
    }

    /// Serialize the short process creation boundary with an irrevocable shutdown.
    pub(super) fn while_open<T>(
        shutdown: &watch::Receiver<bool>,
        work: impl FnOnce() -> Result<T, String>,
    ) -> Result<T, String> {
        let closed = shutdown.borrow();
        if *closed {
            return Err("runtime_startup_cancelled".into());
        }
        work()
    }

    pub(super) fn check_cancelled(shutdown: &watch::Receiver<bool>) -> Result<(), String> {
        if *shutdown.borrow() {
            Err("runtime_startup_cancelled".into())
        } else {
            Ok(())
        }
    }

    fn subscribe(&self) -> Result<watch::Receiver<Option<Outcome>>, String> {
        let mut attempt = self.attempt.lock().expect("runtime discovery lock");
        self.check_open()?;
        if let Some(sender) = &*attempt {
            return Ok(sender.subscribe());
        }
        let (sender, receiver) = watch::channel(None);
        let verify = Arc::clone(&self.verify);
        let shutdown = self.shutdown.subscribe();
        *attempt = Some(sender.clone());
        tauri::async_runtime::spawn(async move {
            let result = tauri::async_runtime::spawn_blocking(move || {
                Self::check_cancelled(&shutdown)?;
                let context = verify(&shutdown)?;
                context.validate_activation()?;
                Self::check_cancelled(&shutdown)?;
                Ok(Arc::new(context))
            })
            .await
            .unwrap_or_else(|error| Err(format!("runtime_verification_task_failed: {error}")));
            sender.send_replace(Some(result));
        });
        Ok(receiver)
    }

    pub(super) fn begin(&self) {
        let _ = self.subscribe();
    }

    pub(super) async fn verified(&self) -> Outcome {
        let mut shutdown = self.shutdown.subscribe();
        let mut attempt = self.subscribe()?;
        loop {
            Self::check_cancelled(&shutdown)?;
            if let Some(result) = attempt.borrow_and_update().clone() {
                let context = result?;
                context.validate_activation()?;
                return Ok(context);
            }
            tokio::select! {
                changed = attempt.changed() => changed.map_err(|_| "runtime_verification_interrupted")?,
                _ = shutdown.changed() => return Err("runtime_startup_cancelled".into()),
            }
        }
    }

    pub(super) fn retry_if_invalid(&self) {
        let mut attempt = self.attempt.lock().expect("runtime discovery lock");
        let completed = attempt.as_ref().and_then(|tx| tx.borrow().clone());
        if let Some(result) = completed {
            if result
                .and_then(|context| context.validate_activation())
                .is_err()
            {
                *attempt = None;
                self.retry.send_replace(());
            }
        }
    }

    pub(super) fn shutdown(&self) {
        self.shutdown.send_replace(true);
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::sync::atomic::{AtomicUsize, Ordering};

    #[tokio::test]
    async fn concurrent_consumers_share_failure_and_one_explicit_retry() {
        let count = Arc::new(AtomicUsize::new(0));
        let calls = count.clone();
        let discovery = Discovery::new(move |_| {
            if calls.fetch_add(1, Ordering::SeqCst) == 0 {
                Err("fixture verification failure".into())
            } else {
                Ok(RuntimeLaunchContext::Source("repo".into()))
            }
        });
        let mut recovery = discovery.retry_signal();
        discovery.begin();
        let (service, avatar) = tokio::join!(discovery.verified(), discovery.verified());
        assert_eq!(service.unwrap_err(), "fixture verification failure");
        assert_eq!(avatar.unwrap_err(), "fixture verification failure");
        assert_eq!(count.load(Ordering::SeqCst), 1);
        discovery.retry_if_invalid();
        recovery.changed().await.unwrap();
        let (service, avatar) = tokio::join!(discovery.verified(), discovery.verified());
        assert!(Arc::ptr_eq(&service.unwrap(), &avatar.unwrap()));
        discovery.retry_if_invalid();
        assert!(!recovery.has_changed().unwrap());
        discovery.verified().await.unwrap();
        assert_eq!(count.load(Ordering::SeqCst), 2);
    }

    #[tokio::test]
    async fn exiting_during_verification_wakes_waiters_and_rejects_late_success() {
        let (entered, mut running) = tokio::sync::mpsc::unbounded_channel();
        let (release, wait) = std::sync::mpsc::channel();
        let wait = Mutex::new(wait);
        let discovery = Discovery::new(move |_| {
            entered.send(()).unwrap();
            wait.lock().unwrap().recv().unwrap();
            Ok(RuntimeLaunchContext::Source("repo".into()))
        });
        discovery.begin();
        running.recv().await.unwrap();
        let waiter = discovery.verified();
        tokio::pin!(waiter);
        tokio::select! {
            biased;
            result = &mut waiter => panic!("premature result: {result:?}"),
            _ = std::future::ready(()) => {}
        }
        discovery.shutdown();
        assert_eq!(waiter.await.unwrap_err(), "runtime_startup_cancelled");
        release.send(()).unwrap();
        discovery.retry_if_invalid();
        assert!(discovery.verified().await.is_err());
        let action =
            Discovery::while_open(&discovery.shutdown_signal(), || -> Result<(), String> {
                panic!("a late callback was allowed to spawn")
            });
        assert!(action.is_err());
    }
}
