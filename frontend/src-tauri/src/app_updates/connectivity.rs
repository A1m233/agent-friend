//! Passive signals for the download scheduler. A change is a hint to sample
//! again, never proof that a particular route or even the Internet works.

use std::sync::OnceLock;
use tokio::sync::watch;

#[derive(Clone, Copy, Debug, Eq, PartialEq)]
#[cfg_attr(not(windows), allow(dead_code))]
pub(super) enum Status {
    Offline,
    Metered,
    Unrestricted,
    Unknown,
}

fn changes() -> &'static watch::Sender<u64> {
    // Keep the channel open even if the OS cannot deliver notifications.
    // The scheduler can still resample on its normal retry timer.
    static CHANGES: OnceLock<watch::Sender<u64>> = OnceLock::new();
    CHANGES.get_or_init(|| watch::channel(0).0)
}

pub(super) fn subscribe() -> watch::Receiver<u64> {
    changes().subscribe()
}

pub(super) async fn current() -> Status {
    #[cfg(windows)]
    return native::current().await;
    #[cfg(not(windows))]
    Status::Unknown
}

#[cfg(windows)]
mod native {
    use super::{changes, Status};
    use std::time::Duration;
    use tokio::sync::Mutex;
    use windows::{
        core::{Error, Result},
        Networking::Connectivity::{
            ConnectionProfile, NetworkConnectivityLevel as Level, NetworkCostType as Cost,
            NetworkInformation, NetworkStatusChangedEventHandler,
        },
        Win32::System::WinRT::{RoInitialize, RoUninitialize, RO_INIT_MULTITHREADED},
    };

    pub(super) async fn current() -> Status {
        // Hold the lock in the worker even if its caller times out. A stuck
        // Windows service must not accumulate more blocking jobs on retries.
        static SUBSCRIPTION: Mutex<Option<i64>> = Mutex::const_new(None);
        let query = async {
            let mut subscription = SUBSCRIPTION.lock().await;
            tokio::task::spawn_blocking(move || sample(&mut subscription))
                .await
                .ok()
                .and_then(Result::ok)
        };
        tokio::time::timeout(Duration::from_secs(3), query)
            .await
            .ok()
            .flatten()
            .unwrap_or(Status::Unknown)
    }

    fn sample(subscription: &mut Option<i64>) -> Result<Status> {
        struct Apartment;
        impl Drop for Apartment {
            fn drop(&mut self) {
                // SAFETY: a successful RoInitialize, including S_FALSE, must
                // be balanced on this same blocking thread.
                unsafe { RoUninitialize() };
            }
        }
        // SAFETY: all WinRT calls and object drops stay on this thread.
        unsafe { RoInitialize(RO_INIT_MULTITHREADED)? };
        let _apartment = Apartment;
        if subscription.is_none() {
            // One process-lifetime registration, retried on the next sample
            // if unavailable. Retain no addresses, names, or profile IDs.
            let handler = NetworkStatusChangedEventHandler::new(|_| {
                changes().send_modify(|n| *n = n.wrapping_add(1));
                Ok(())
            });
            *subscription = NetworkInformation::NetworkStatusChanged(&handler).ok();
        }
        profile_status(NetworkInformation::GetInternetConnectionProfile())
    }

    fn profile_status(profile: Result<ConnectionProfile>) -> Result<Status> {
        let profile = match profile {
            Ok(profile) => profile,
            // windows-rs represents a successful null interface as Error::empty().
            Err(err) if err == Error::empty() => return Ok(Status::Offline),
            Err(err) => return Err(err),
        };
        classify(profile.GetNetworkConnectivityLevel()?, || {
            let cost = profile.GetConnectionCost()?;
            Ok((
                cost.NetworkCostType()?,
                [
                    cost.Roaming()?,
                    cost.OverDataLimit()?,
                    cost.ApproachingDataLimit()?,
                    cost.BackgroundDataUsageRestricted()?,
                ],
            ))
        })
    }

    fn classify(level: Level, cost: impl FnOnce() -> Result<(Cost, [bool; 4])>) -> Result<Status> {
        match level {
            Level::None | Level::LocalAccess | Level::ConstrainedInternetAccess => {
                return Ok(Status::Offline)
            }
            Level::InternetAccess => {}
            _ => return Ok(Status::Unknown),
        }
        let (cost, restrictions) = cost()?;
        Ok(
            if restrictions.contains(&true) || matches!(cost, Cost::Fixed | Cost::Variable) {
                Status::Metered
            } else if cost == Cost::Unrestricted {
                Status::Unrestricted
            } else {
                Status::Unknown
            },
        )
    }

    #[cfg(test)]
    mod tests {
        use super::*;

        #[test]
        fn disconnected_profiles_do_not_require_cost_information() {
            assert_eq!(profile_status(Err(Error::empty())), Ok(Status::Offline));
            for level in [
                Level::None,
                Level::LocalAccess,
                Level::ConstrainedInternetAccess,
            ] {
                assert_eq!(
                    classify(level, || panic!("no cost needed")),
                    Ok(Status::Offline)
                );
            }
        }

        #[test]
        fn only_explicitly_unrestricted_internet_is_safe_for_background_downloads() {
            let status = |kind, flags| classify(Level::InternetAccess, || Ok((kind, flags)));
            assert_eq!(
                status(Cost::Unrestricted, [false; 4]),
                Ok(Status::Unrestricted)
            );
            for kind in [Cost::Fixed, Cost::Variable] {
                assert_eq!(status(kind, [false; 4]), Ok(Status::Metered));
            }
            for index in 0..4 {
                let mut flags = [false; 4];
                flags[index] = true;
                assert_eq!(status(Cost::Unrestricted, flags), Ok(Status::Metered));
            }
            for kind in [Cost::Unknown, Cost(99)] {
                assert_eq!(status(kind, [false; 4]), Ok(Status::Unknown));
            }
            assert!(classify(Level::InternetAccess, || Err(Error::empty())).is_err());
        }
    }
}

#[cfg(test)]
mod tests {
    #[test]
    fn subscription_stays_open_without_a_native_listener() {
        assert!(super::subscribe().has_changed().is_ok());
    }
}
