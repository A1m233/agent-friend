//! Read the current user's WinINet settings. Use WinHTTP just for per-URL PAC/WPAD
//! resolution so all release bytes still pass through the same HTTPS transport.
use super::{endpoint, Route, Url, AUTH, PROXY};
use std::time::Duration;
use tokio::sync::Semaphore;
use windows::{
    core::{w, HRESULT, HSTRING, PCWSTR, PWSTR},
    Win32::{
        Foundation::{GlobalFree, ERROR_FILE_NOT_FOUND, HGLOBAL},
        Networking::WinHttp::*,
        UI::Shell::PathMatchSpecW,
    },
};

pub(super) async fn resolve(url: &Url) -> Result<Route, &'static str> {
    // Cancelling spawn_blocking cannot interrupt a synchronous WinHTTP call.
    // Hold a permit until the call itself finishes, even if the caller times out.
    static SLOTS: Semaphore = Semaphore::const_new(4);
    let slot = SLOTS.try_acquire().map_err(|_| PROXY)?;
    let url = url.clone();
    let job = tokio::task::spawn_blocking(move || {
        let _slot = slot;
        select(&url, current_user()?, automatic)
    });
    tokio::time::timeout(Duration::from_secs(10), job)
        .await
        .map_err(|_| PROXY)?
        .map_err(|_| PROXY)?
}

#[derive(Default)]
struct Settings {
    detect: bool,
    pac: Option<String>,
    proxy: Option<String>,
    bypass: Option<String>,
}

fn select(
    url: &Url,
    settings: Settings,
    lookup: impl FnOnce(&Url, Option<&str>) -> Result<Option<Route>, &'static str>,
) -> Result<Route, &'static str> {
    if settings.pac.is_some() || settings.detect {
        // Only "no WPAD discovered" permits using the static settings. A broken
        // PAC file or an unreachable proxy must not silently switch to direct.
        match lookup(url, settings.pac.as_deref())? {
            Some(route) => return Ok(route),
            None if settings.pac.is_some() => return Err(PROXY),
            None => {}
        }
    }
    match settings.proxy {
        Some(proxy) => named(url, &proxy, settings.bypass.as_deref()),
        None => Ok(Route::Direct),
    }
}

fn named(url: &Url, proxy: &str, bypass: Option<&str>) -> Result<Route, &'static str> {
    let host = HSTRING::from(url.host_str().ok_or(PROXY)?);
    for entry in bypass.unwrap_or_default().split([';', ' ']) {
        let pattern = entry.strip_suffix(":443").unwrap_or(entry);
        // None of the allowed release hosts is a single-label <local> name.
        if !pattern.is_empty()
            && unsafe { PathMatchSpecW(&host, &HSTRING::from(pattern)).as_bool() }
        {
            return Ok(Route::Direct);
        }
    }
    let mut unrelated_protocols_only = !proxy.trim_matches([';', ' ']).is_empty();
    for item in proxy.split([';', ' ']).filter(|v| !v.is_empty()) {
        let Some((scheme, value)) = item.split_once('=') else {
            return endpoint(item);
        };
        match scheme.to_ascii_lowercase().as_str() {
            "https" => return endpoint(value),
            "http" | "ftp" if !value.is_empty() => {}
            _ => unrelated_protocols_only = false,
        }
    }
    // Windows supports separate per-protocol proxy assignments.
    if unrelated_protocols_only {
        Ok(Route::Direct)
    } else {
        Err(PROXY)
    }
}

// SAFETY: the pointer must be null or an owned, NUL-terminated WinHTTP output
// string. All fields must be consumed before propagating a conversion error.
unsafe fn take(value: PWSTR) -> Result<Option<String>, &'static str> {
    if value.is_null() {
        return Ok(None);
    }
    let result = unsafe { value.to_string() };
    let _ = unsafe { GlobalFree(Some(HGLOBAL(value.as_ptr().cast()))) };
    result.map(Some).map_err(|_| PROXY)
}

fn current_user() -> Result<Settings, &'static str> {
    let mut raw = WINHTTP_CURRENT_USER_IE_PROXY_CONFIG::default();
    if let Err(error) = unsafe { WinHttpGetIEProxyConfigForCurrentUser(&mut raw) } {
        return if error.code() == ERROR_FILE_NOT_FOUND.to_hresult() {
            Ok(Settings::default())
        } else {
            Err(PROXY)
        };
    }
    let pac = unsafe { take(raw.lpszAutoConfigUrl) };
    let proxy = unsafe { take(raw.lpszProxy) };
    let bypass = unsafe { take(raw.lpszProxyBypass) };
    Ok(Settings {
        detect: raw.fAutoDetect.as_bool(),
        pac: pac?,
        proxy: proxy?,
        bypass: bypass?,
    })
}

fn automatic(url: &Url, pac: Option<&str>) -> Result<Option<Route>, &'static str> {
    let pac = pac.map(HSTRING::from);
    let mut options = WINHTTP_AUTOPROXY_OPTIONS::default();
    if let Some(script) = &pac {
        options.dwFlags = WINHTTP_AUTOPROXY_CONFIG_URL;
        options.lpszAutoConfigUrl = PCWSTR(script.as_ptr());
    } else {
        options.dwFlags = WINHTTP_AUTOPROXY_AUTO_DETECT;
        options.dwAutoDetectFlags = WINHTTP_AUTO_DETECT_TYPE_DHCP | WINHTTP_AUTO_DETECT_TYPE_DNS_A;
    }
    // No automatic credential submission if the PAC server challenges the user.
    let session = unsafe {
        WinHttpOpen(
            w!("agent-friend-updater"),
            WINHTTP_ACCESS_TYPE_NO_PROXY,
            PCWSTR::null(),
            PCWSTR::null(),
            0,
        )
    };
    if session.is_null() {
        return Err(PROXY);
    }
    let mut info = WINHTTP_PROXY_INFO::default();
    let result = unsafe {
        WinHttpSetTimeouts(session, 5000, 5000, 5000, 5000).and_then(|_| {
            WinHttpGetProxyForUrl(
                session,
                &HSTRING::from(url.as_str()),
                &mut options,
                &mut info,
            )
        })
    };
    let _ = unsafe { WinHttpCloseHandle(session) };
    if let Err(error) = result {
        return match error.code() {
            code if code == HRESULT::from_win32(ERROR_WINHTTP_AUTODETECTION_FAILED)
                && pac.is_none() =>
            {
                Ok(None)
            }
            code if code == HRESULT::from_win32(ERROR_WINHTTP_LOGIN_FAILURE) => Err(AUTH),
            _ => Err(PROXY),
        };
    }
    let proxy = unsafe { take(info.lpszProxy) };
    let bypass = unsafe { take(info.lpszProxyBypass) };
    match info.dwAccessType {
        WINHTTP_ACCESS_TYPE_NO_PROXY => Ok(Some(Route::Direct)),
        WINHTTP_ACCESS_TYPE_NAMED_PROXY => {
            named(url, &proxy?.ok_or(PROXY)?, bypass?.as_deref()).map(Some)
        }
        _ => Err(PROXY),
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn no_windows_proxy_or_no_wpad_is_direct_but_wpad_errors_fail_closed() {
        let url = Url::parse("https://github.com/").unwrap();
        let route = select(&url, Settings::default(), |_, _| panic!("unexpected WPAD"));
        assert!(matches!(route, Ok(Route::Direct)));
        let detect = || Settings {
            detect: true,
            ..Default::default()
        };
        assert!(matches!(
            select(&url, detect(), |_, _| Ok(None)),
            Ok(Route::Direct)
        ));
        assert!(matches!(
            select(&url, detect(), |_, _| Err(PROXY)),
            Err(PROXY)
        ));
        let settings = Settings {
            proxy: Some("proxy:3128".into()),
            ..detect()
        };
        assert!(matches!(
            select(&url, settings, |_, _| Ok(None)),
            Ok(Route::Proxy(_))
        ));
    }

    #[test]
    fn windows_bypass_patterns_and_pac_are_destination_specific() {
        let origin = Url::parse("https://github.com/").unwrap();
        let asset = Url::parse("https://release-assets.githubusercontent.com/").unwrap();
        let settings = || Settings {
            proxy: Some("http=web:80;https=tunnel:8888".into()),
            bypass: Some("<local>;*.githubusercontent.com;github.com:80".into()),
            ..Default::default()
        };
        let fixed = |url| select(url, settings(), |_, _| panic!("unexpected PAC"));
        assert!(
            matches!(fixed(&origin), Ok(Route::Proxy(url)) if url.host_str() == Some("tunnel"))
        );
        assert!(matches!(fixed(&asset), Ok(Route::Direct)));
        let explicit = || Settings {
            pac: Some("https://proxy/rules.pac".into()),
            ..settings()
        };
        let pac = |url| {
            select(url, explicit(), |target, script| {
                assert_eq!(script, Some("https://proxy/rules.pac"));
                if target == &origin {
                    Ok(Some(Route::Direct))
                } else {
                    endpoint("cdnproxy:8080").map(Some)
                }
            })
        };
        assert!(matches!(pac(&origin), Ok(Route::Direct)));
        assert!(matches!(pac(&asset), Ok(Route::Proxy(url)) if url.host_str() == Some("cdnproxy")));
        assert!(matches!(
            select(&asset, explicit(), |_, _| Err(AUTH)),
            Err(AUTH)
        ));
        assert!(matches!(
            select(&asset, explicit(), |_, _| Ok(None)),
            Err(PROXY)
        ));
        assert!(matches!(named(&origin, "https=", None), Err(PROXY)));
        assert!(matches!(
            named(&origin, "socks=proxy:1080;http=web:8080", None),
            Err(PROXY)
        ));
        assert!(matches!(
            named(&origin, "http=web:8080", None),
            Ok(Route::Direct)
        ));
    }
}
