//! Routing for public release traffic only. Resolve each validated hop independently:
//! GitHub and the short-lived asset URL can have different PAC or bypass rules.
#[cfg(windows)]
mod system;
#[cfg(test)]
mod tests;

use reqwest::{
    header::{HeaderMap, LOCATION},
    redirect::Policy,
    Client, Proxy, Response, StatusCode, Url,
};
use std::{env::VarError, error::Error, time::Duration};

const UNAVAILABLE: &str = "update_unavailable";
const PROXY: &str = "update_proxy_unavailable";
const AUTH: &str = "update_proxy_auth";
const TIMEOUT: &str = "update_timeout";

// Never log a route, a reqwest error, or a redirect URL: each can contain credentials.
enum Route {
    Direct,
    Proxy(Url),
}

fn endpoint(value: &str) -> Result<Route, &'static str> {
    let value = value.trim();
    let (scheme, authority) = value.split_once("://").unwrap_or(("http", value));
    let authority = authority.strip_suffix('/').unwrap_or(authority);
    if authority.is_empty()
        || authority.contains(['/', '\\', '?', '#'])
        || authority.ends_with(':')
        || value.chars().any(|c| c.is_whitespace() || c.is_control())
    {
        return Err(PROXY);
    }
    let url = Url::parse(&format!("{scheme}://{authority}")).map_err(|_| PROXY)?;
    // reqwest's proxy matcher silently skips addresses its HTTP URI parser rejects.
    if !matches!(url.scheme(), "http" | "https")
        || url.host_str().is_none()
        || url.port() == Some(0)
        || url.as_str().parse::<tauri::http::Uri>().is_err()
    {
        return Err(PROXY);
    }
    Ok(Route::Proxy(url))
}

fn bypassed(url: &Url, exceptions: &str) -> bool {
    // The release allowlist only contains DNS names on HTTPS port 443.
    let host = url.host_str().unwrap_or_default();
    exceptions.split(',').any(|entry| {
        let entry = entry.trim().to_ascii_lowercase();
        let name = entry.strip_suffix(":443").unwrap_or(&entry);
        let domain = name.trim_start_matches('.');
        name == "*"
            || host == domain
            || host
                .strip_suffix(domain)
                .is_some_and(|prefix| prefix.ends_with('.'))
            || name.strip_prefix("*.").is_some_and(|suffix| {
                host.strip_suffix(suffix)
                    .is_some_and(|prefix| prefix.ends_with('.'))
            })
    })
}

fn environment(
    url: &Url,
    read: impl Fn(&str) -> Result<String, VarError>,
) -> Result<Option<Route>, &'static str> {
    for key in ["NO_PROXY", "HTTPS_PROXY", "ALL_PROXY"] {
        let value = match read(key).or_else(|err| match err {
            VarError::NotPresent => read(&key.to_ascii_lowercase()),
            other => Err(other),
        }) {
            Ok(value) => value,
            Err(VarError::NotPresent) => continue,
            Err(VarError::NotUnicode(_)) => return Err(PROXY),
        };
        if key == "NO_PROXY" {
            if bypassed(url, &value) {
                return Ok(Some(Route::Direct));
            }
        } else {
            return endpoint(&value).map(Some);
        }
    }
    Ok(None)
}

async fn resolve(url: &Url) -> Result<Route, &'static str> {
    if let Some(route) = environment(url, |name| std::env::var(name))? {
        return Ok(route);
    }
    #[cfg(windows)]
    return system::resolve(url).await;
    #[cfg(not(windows))]
    Ok(Route::Direct)
}

fn request_error(error: reqwest::Error, proxied: bool) -> &'static str {
    if proxied {
        // HTTPS CONNECT 407 is a private hyper-util TunnelError, not a Response.
        let mut source = error.source();
        while let Some(cause) = source {
            if cause.to_string() == "tunnel error: proxy authorization required" {
                return AUTH;
            }
            source = cause.source();
        }
        if error.is_connect() {
            return PROXY;
        }
    }
    if error.is_timeout() {
        TIMEOUT
    } else {
        UNAVAILABLE
    }
}

async fn send(
    url: Url,
    route: Route,
    headers: HeaderMap,
    timeout: Option<Duration>,
) -> Result<Response, &'static str> {
    let mut client = Client::builder()
        .user_agent("agent-friend-updater")
        .https_only(true)
        .referer(false)
        .no_proxy()
        .no_gzip()
        .no_deflate()
        .no_brotli()
        .no_zstd()
        .connect_timeout(Duration::from_secs(10))
        .read_timeout(Duration::from_secs(30))
        .redirect(Policy::none());
    let proxied = matches!(route, Route::Proxy(_));
    if let Route::Proxy(endpoint) = route {
        client = client.proxy(Proxy::https(endpoint).map_err(|_| PROXY)?);
    }
    let mut request = client
        .build()
        .map_err(|_| UNAVAILABLE)?
        .get(url)
        .headers(headers);
    if let Some(timeout) = timeout {
        request = request.timeout(timeout);
    }
    request
        .send()
        .await
        .map_err(|error| request_error(error, proxied))
}

pub(super) async fn get(
    url: &str,
    headers: HeaderMap,
    timeout: Option<Duration>,
    allowed_redirect: fn(&Url, &Url) -> bool,
) -> Result<Response, String> {
    let start = std::time::Instant::now();
    follow(url, allowed_redirect, |target| {
        let headers = headers.clone();
        async move {
            let route = resolve(&target).await?;
            let remaining = timeout
                .map(|budget| budget.checked_sub(start.elapsed()).ok_or(TIMEOUT))
                .transpose()?;
            send(target, route, headers, remaining).await
        }
    })
    .await
}

// Callers construct the initial URL from release constants or a verified manifest.
// No redirect may reach proxy discovery or send until it passes that caller's policy.
async fn follow<F: std::future::Future<Output = Result<Response, &'static str>>>(
    url: &str,
    allowed_redirect: fn(&Url, &Url) -> bool,
    mut fetch: impl FnMut(Url) -> F,
) -> Result<Response, String> {
    let initial = Url::parse(url).map_err(|_| UNAVAILABLE)?;
    let mut target = initial.clone();
    for hop in 0..=3 {
        let response = fetch(target.clone()).await?;
        match response.status() {
            StatusCode::PROXY_AUTHENTICATION_REQUIRED => return Err(AUTH.into()),
            StatusCode::MOVED_PERMANENTLY
            | StatusCode::FOUND
            | StatusCode::SEE_OTHER
            | StatusCode::TEMPORARY_REDIRECT
            | StatusCode::PERMANENT_REDIRECT
                if hop < 3 =>
            {
                target = response
                    .headers()
                    .get(LOCATION)
                    .and_then(|value| value.to_str().ok())
                    .and_then(|location| target.join(location).ok())
                    .filter(|next| allowed_redirect(&initial, next))
                    .ok_or(UNAVAILABLE)?;
            }
            status if status.is_redirection() => return Err(UNAVAILABLE.into()),
            _ => return Ok(response),
        }
    }
    Err(UNAVAILABLE.into())
}
