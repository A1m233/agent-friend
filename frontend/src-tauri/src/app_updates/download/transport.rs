use super::super::network;
use super::{
    cache, key, partial, stable_version, Candidate, Installer, SignedManifest, INVALID,
    MANIFEST_LIMIT, PACKAGE, RELEASES, SIGNATURE, SIGNATURE_LIMIT,
};
use minisign_verify::PublicKey;
use reqwest::{
    header::{self, HeaderMap, HeaderName, HeaderValue},
    Response, StatusCode, Url,
};
use std::fs::File;
use std::future::Future;
use std::io::{BufWriter, Seek, SeekFrom, Write};
use std::path::{Path, PathBuf};
use std::time::Duration;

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

fn network_error(error: reqwest::Error) -> String {
    if error.is_timeout() {
        "update_timeout"
    } else {
        UNAVAILABLE
    }
    .into()
}

async fn metadata(name: &str, limit: usize) -> Result<String, String> {
    let url = format!("{RELEASES}/latest/download/{name}");
    let mut response = network::get(
        &url,
        headers(0),
        Some(Duration::from_secs(15)),
        allowed_redirect,
    )
    .await?;
    if response.status() != StatusCode::OK {
        return Err(UNAVAILABLE.into());
    }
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
    let (body, signature) = futures_util::future::try_join(
        metadata("latest.json", MANIFEST_LIMIT),
        metadata("latest.json.sig", SIGNATURE_LIMIT),
    )
    .await?;
    Ok(SignedManifest { body, signature })
}

async fn verify_on_disk(
    path: PathBuf,
    installer: Installer,
    key: &PublicKey,
) -> Result<File, String> {
    // The updater verifies large executable bytes on the blocking pool, not the UI or async reactor.
    let key = key.clone();
    tokio::task::spawn_blocking(move || cache::verify_file(&path, &installer, &key))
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

pub(super) fn headers(offset: u64) -> HeaderMap {
    let mut headers = HeaderMap::new();
    headers.insert(
        header::ACCEPT_ENCODING,
        HeaderValue::from_static("identity"),
    );
    if offset > 0 {
        let value = format!("bytes={offset}-")
            .parse()
            .expect("ASCII byte range");
        headers.insert(header::RANGE, value);
    }
    headers
}

fn single(headers: &HeaderMap, name: HeaderName) -> Result<Option<&str>, String> {
    let mut values = headers.get_all(name).iter();
    let value = values
        .next()
        .map(HeaderValue::to_str)
        .transpose()
        .map_err(|_| PACKAGE)?;
    if values.next().is_some() {
        return Err(PACKAGE.into());
    }
    Ok(value)
}

/// A full 200 must replace the prefix. Only a single, identity-encoded 206
/// covering exactly the requested suffix can be appended to the same file.
fn response_offset(response: &Response, requested: u64, total: u64) -> Result<u64, String> {
    let headers = response.headers();
    let offset = match response.status() {
        StatusCode::OK if !headers.contains_key(header::CONTENT_RANGE) => 0,
        StatusCode::PARTIAL_CONTENT if requested > 0 => {
            let expected = format!("bytes {requested}-{}/{total}", total - 1);
            if !single(headers, header::CONTENT_RANGE)?
                .is_some_and(|range| range.eq_ignore_ascii_case(&expected))
            {
                return Err(PACKAGE.into());
            }
            requested
        }
        StatusCode::OK | StatusCode::PARTIAL_CONTENT => return Err(PACKAGE.into()),
        _ => return Err(UNAVAILABLE.into()),
    };
    let remaining = total - offset;
    if single(headers, header::CONTENT_ENCODING)?
        .is_some_and(|v| !v.eq_ignore_ascii_case("identity"))
        || single(headers, header::TRANSFER_ENCODING)?.is_some_and(|v| {
            !v.eq_ignore_ascii_case("chunked") || headers.contains_key(header::CONTENT_LENGTH)
        })
        || single(headers, header::CONTENT_TYPE)?.is_some_and(|v| {
            v.trim_start()
                .to_ascii_lowercase()
                .starts_with("multipart/")
        })
        || single(headers, header::CONTENT_LENGTH)?.is_some_and(|v| {
            !v.bytes().all(|b| b.is_ascii_digit()) || v.parse::<u64>() != Ok(remaining)
        })
        || response
            .content_length()
            .is_some_and(|len| len != remaining)
    {
        return Err(PACKAGE.into());
    }
    Ok(offset)
}

async fn receive(
    mut response: Response,
    mut file: File,
    offset: u64,
    total: u64,
    progress: &mut (impl Fn(u64) -> bool + Send),
) -> Result<(), String> {
    if offset == 0 {
        file.set_len(0).map_err(cache::io_error)?;
    }
    file.seek(SeekFrom::Start(offset))
        .map_err(cache::io_error)?;
    // Buffer a bounded amount on our exclusive handle. Dropping this future
    // flushes accepted bytes without leaving a detached writer in the pool.
    let mut writer = BufWriter::with_capacity(256 * 1024, file);
    let result = async {
        let mut written = offset;
        while let Some(chunk) = response.chunk().await.map_err(network_error)? {
            written += chunk.len() as u64;
            can_continue(progress, written, total)?;
            writer.write_all(&chunk).map_err(cache::io_error)?;
        }
        if written != total {
            return Err(UNAVAILABLE.to_owned());
        }
        Ok(())
    }
    .await;
    writer.flush().map_err(cache::io_error)?;
    result?;
    writer.get_ref().sync_all().map_err(cache::io_error)
}

pub async fn prepare(
    dir: &Path,
    candidate: &Candidate,
    progress: impl Fn(u64) -> bool + Send,
) -> Result<(), String> {
    prepare_with(dir, candidate, progress, key()?, |url, offset| async move {
        network::get(&url, headers(offset), None, allowed_redirect).await
    })
    .await
}

pub(super) async fn prepare_with<F: Future<Output = Result<Response, String>>>(
    dir: &Path,
    candidate: &Candidate,
    mut progress: impl Fn(u64) -> bool + Send,
    key: PublicKey,
    mut fetch: impl FnMut(String, u64) -> F,
) -> Result<(), String> {
    let manifest = candidate.signed.authenticate(&key)?;
    if !manifest.matches(&candidate.version, &candidate.build_id, &candidate.sha256)
        || manifest.installer.size != candidate.size
    {
        return Err(INVALID.into());
    }
    let installer = manifest.installer;
    let _pins = cache::pin_cache(dir, true)?;
    let target = candidate.path(dir);
    if target.try_exists().map_err(cache::io_error)? {
        match verify_on_disk(target.clone(), installer.clone(), &key).await {
            Ok(_verified) => {
                can_continue(&progress, installer.size, installer.size)?;
                partial::forget_partial(dir)?;
                return candidate.commit(dir, &key);
            }
            Err(e) if e == PACKAGE || e == SIGNATURE => {}
            Err(e) => return Err(e),
        }
    }
    let (file, offset) = partial::open(dir, candidate)?;
    can_continue(&progress, offset, installer.size)?;
    let available = fs4::available_space(dir).map_err(cache::io_error)?;
    if available < installer.size - offset + 16 * 1024 * 1024 {
        return Err(cache::SPACE.into());
    }
    if offset < installer.size {
        let mut requested = offset;
        let mut response = fetch(installer.url.clone(), requested).await?;
        if requested > 0 && response.status() == StatusCode::RANGE_NOT_SATISFIABLE {
            // Retry the signed URL once without Range. Retain the old prefix
            // until the full response has passed all header checks.
            drop(response);
            can_continue(&progress, offset, installer.size)?;
            requested = 0;
            response = fetch(installer.url.clone(), requested).await?;
        }
        let start = response_offset(&response, requested, installer.size)?;
        can_continue(&progress, start, installer.size)?;
        let result = receive(response, file, start, installer.size, &mut progress).await;
        if matches!(&result, Err(e) if e == PACKAGE) {
            partial::forget_partial(dir)?;
        }
        result?;
    } else {
        drop(file);
    }
    // Even a full-length prefix restored on startup is only untrusted data.
    let verified = match verify_on_disk(partial::path(dir), installer, &key).await {
        Ok(file) => file,
        Err(e) => {
            if e == PACKAGE || e == SIGNATURE {
                partial::forget_partial(dir)?;
            }
            return Err(e);
        }
    };
    can_continue(&progress, candidate.size, candidate.size)?;
    // Windows disallows rename while the verification handle pins the path.
    // Release it only after the final callback, immediately before promotion.
    drop(verified);
    partial::promote(dir, &target)?;
    candidate.commit(dir, &key)
}
