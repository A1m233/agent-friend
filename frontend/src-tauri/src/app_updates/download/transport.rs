use super::{
    cache, key, stable_version, Candidate, Installer, SignedManifest, INVALID, MANIFEST_LIMIT,
    PACKAGE, RELEASES, SIGNATURE_LIMIT,
};
use minisign_verify::PublicKey;
use reqwest::{redirect::Policy, Client, Response, StatusCode, Url};
use std::future::Future;
use std::path::{Path, PathBuf};
use std::time::Duration;
use tokio::io::{AsyncWriteExt, BufWriter};

const UNAVAILABLE: &str = "update_unavailable";
const CANCELLED: &str = "update_cancelled";

// GitHub can redirect a latest alias to a tag and then to a short-lived CDN URL.
// Don't forward a request to arbitrary github.com paths or wildcard subdomains.
pub(super) fn allowed_redirect(initial: &Url, target: &Url) -> bool {
    if target.scheme() != "https"
        || target.port().is_some()
        || !target.username().is_empty()
        || target.password().is_some()
        || target.fragment().is_some()
    {
        return false;
    }
    match target.host_str() {
        Some("release-assets.githubusercontent.com" | "objects.githubusercontent.com") => target
            .path()
            .starts_with("/github-production-release-asset"),
        Some("github.com") => {
            let Some(name) = initial
                .path()
                .strip_prefix("/A1m233/agent-friend/releases/latest/download/")
            else {
                return false;
            };
            let Some((version, asset)) = target
                .path()
                .strip_prefix("/A1m233/agent-friend/releases/download/v")
                .and_then(|value| value.split_once('/'))
            else {
                return false;
            };
            target.query().is_none() && stable_version(version).is_some() && asset == name
        }
        _ => false,
    }
}

fn client() -> Result<Client, String> {
    Client::builder()
        .user_agent("agent-friend-updater")
        .https_only(true)
        .referer(false)
        .connect_timeout(Duration::from_secs(10))
        .read_timeout(Duration::from_secs(30))
        .redirect(Policy::custom(|attempt| {
            let hops = attempt.previous();
            if hops.len() <= 3
                && hops
                    .first()
                    .is_some_and(|first| allowed_redirect(first, attempt.url()))
            {
                attempt.follow()
            } else {
                attempt.stop()
            }
        }))
        .build()
        .map_err(network_error)
}

fn network_error(error: reqwest::Error) -> String {
    if error.is_timeout() {
        "update_timeout"
    } else {
        UNAVAILABLE
    }
    .into()
}

async fn get(client: &Client, url: &str, timeout: Duration) -> Result<Response, String> {
    let response = client
        .get(url)
        .timeout(timeout)
        .send()
        .await
        .map_err(network_error)?;
    if response.status() != StatusCode::OK {
        return Err(UNAVAILABLE.into());
    }
    Ok(response)
}

async fn metadata(client: &Client, name: &str, limit: usize) -> Result<String, String> {
    let url = format!("{RELEASES}/latest/download/{name}");
    let mut response = get(client, &url, Duration::from_secs(15)).await?;
    if response
        .content_length()
        .is_some_and(|len| len > limit as u64)
    {
        return Err(INVALID.into());
    }
    let mut data = Vec::new();
    while let Some(chunk) = response.chunk().await.map_err(network_error)? {
        if chunk.len() > limit - data.len() {
            return Err(INVALID.into());
        }
        data.extend_from_slice(&chunk);
    }
    String::from_utf8(data).map_err(|_| INVALID.into())
}

pub(super) async fn latest() -> Result<SignedManifest, String> {
    let client = client()?;
    let (body, signature) = futures_util::future::try_join(
        metadata(&client, "latest.json", MANIFEST_LIMIT),
        metadata(&client, "latest.json.sig", SIGNATURE_LIMIT),
    )
    .await?;
    Ok(SignedManifest { body, signature })
}

async fn verify_on_disk(
    path: PathBuf,
    installer: Installer,
    key: &PublicKey,
) -> Result<(), String> {
    // The updater verifies large executable bytes on the blocking pool, not the UI or async reactor.
    let key = key.clone();
    tokio::task::spawn_blocking(move || cache::verify_file(&path, &installer, &key).map(drop))
        .await
        .map_err(|_| cache::CACHE)?
}

fn can_continue(progress: &impl Fn(u64) -> bool, total: u64, expected: u64) -> Result<(), String> {
    if total > expected {
        return Err(PACKAGE.into());
    }
    if !progress(total) {
        return Err(CANCELLED.into());
    }
    Ok(())
}

pub async fn prepare(
    dir: &Path,
    candidate: &Candidate,
    progress: impl Fn(u64) -> bool + Send,
) -> Result<(), String> {
    prepare_with(dir, candidate, progress, key()?, |url| async move {
        get(&client()?, &url, Duration::from_secs(3600)).await
    })
    .await
}

pub(super) async fn prepare_with<F: Future<Output = Result<Response, String>>>(
    dir: &Path,
    candidate: &Candidate,
    progress: impl Fn(u64) -> bool + Send,
    key: PublicKey,
    fetch: impl FnOnce(String) -> F,
) -> Result<(), String> {
    let manifest = candidate.signed.authenticate(&key)?;
    if !manifest.matches(&candidate.version, &candidate.build_id, &candidate.sha256)
        || manifest.installer.size != candidate.size
    {
        return Err(INVALID.into());
    }
    let installer = manifest.installer;
    can_continue(&progress, 0, installer.size)?;
    let _pins = cache::pin_cache(dir, true)?;
    let target = candidate.path(dir);
    if target.try_exists().map_err(cache::io_error)? {
        if verify_on_disk(target.clone(), installer.clone(), &key)
            .await
            .is_ok()
        {
            can_continue(&progress, installer.size, installer.size)?;
            return candidate.commit(dir, &key);
        }
        can_continue(&progress, 0, installer.size)?;
    }
    let available = fs4::available_space(dir).map_err(cache::io_error)?;
    if available < installer.size + 16 * 1024 * 1024 {
        return Err(cache::SPACE.into());
    }

    let mut response = fetch(installer.url.clone()).await?;
    if response
        .content_length()
        .is_some_and(|len| len != installer.size)
    {
        return Err(PACKAGE.into());
    }
    let (temp, file) = cache::Temporary::create(dir)?;
    let mut file = BufWriter::with_capacity(256 * 1024, tokio::fs::File::from_std(file));
    let mut written = 0;
    while let Some(chunk) = response.chunk().await.map_err(network_error)? {
        written += chunk.len() as u64;
        can_continue(&progress, written, installer.size)?;
        file.write_all(&chunk).await.map_err(cache::io_error)?;
    }
    if written != installer.size {
        return Err(PACKAGE.into());
    }
    file.flush().await.map_err(cache::io_error)?;
    file.get_ref().sync_all().await.map_err(cache::io_error)?;
    drop(file);
    verify_on_disk(temp.0.clone(), installer, &key).await?;
    can_continue(&progress, written, candidate.size)?;
    temp.promote(&target)?;
    candidate.commit(dir, &key)
}
