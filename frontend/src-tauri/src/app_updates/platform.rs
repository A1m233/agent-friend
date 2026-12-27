//! Fresh OS evidence for unattended updates. Never request a sleep inhibitor.

#[cfg(any(windows, test))]
use crate::power_policy::model::PowerSource;

#[cfg(any(windows, test))]
fn require_ac(source: Option<PowerSource>) -> Result<(), String> {
    match source {
        Some(PowerSource::Ac) => Ok(()),
        Some(PowerSource::Battery) => Err("on_battery".into()),
        Some(PowerSource::Unknown) | None => Err("power_unknown".into()),
    }
}

pub(super) fn eligible() -> Result<(), String> {
    #[cfg(windows)]
    return require_ac(crate::power_policy::current_power_source().ok());
    #[cfg(not(windows))]
    Err("not_supported".into())
}

pub(super) fn locked() -> Result<bool, String> {
    #[cfg(windows)]
    return crate::windows_display_state::locked_for_updates().map_err(|_| "lock_unknown".into());
    #[cfg(not(windows))]
    Err("not_supported".into())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn only_confirmed_external_power_permits_unattended_install() {
        assert_eq!(require_ac(Some(PowerSource::Ac)), Ok(()));
        assert_eq!(
            require_ac(Some(PowerSource::Battery)),
            Err("on_battery".into())
        );
        for source in [None, Some(PowerSource::Unknown)] {
            assert_eq!(require_ac(source), Err("power_unknown".into()));
        }
    }

    #[cfg(not(windows))]
    #[test]
    fn other_platforms_do_not_assume_safe_conditions() {
        assert_eq!(eligible(), Err("not_supported".into()));
        assert_eq!(locked(), Err("not_supported".into()));
    }
}
