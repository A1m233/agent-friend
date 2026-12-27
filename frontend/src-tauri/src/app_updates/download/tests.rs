use super::*;
use std::{fs, path::PathBuf};

// Real, non-production `tauri signer sign` output shared with the release tests.
const PUBLIC: &str = include_str!("../../../../../scripts/package/tests/fixtures/updates/test.pub");
const BODY: &str =
    include_str!("../../../../../scripts/package/tests/fixtures/updates/latest.json");
const SIGNED: &str =
    include_str!("../../../../../scripts/package/tests/fixtures/updates/latest.json.sig");
const PAYLOAD: &[u8] = b"AF test fixture\n";

fn test_key() -> PublicKey {
    parse_key(Some(PUBLIC)).unwrap()
}

fn metadata() -> SignedManifest {
    SignedManifest {
        body: BODY.into(),
        signature: SIGNED.into(),
    }
}

pub(super) fn candidate() -> Candidate {
    metadata().candidate(&test_key(), "0.4.7").unwrap().unwrap()
}

struct Scratch(PathBuf);

impl Scratch {
    fn new() -> Self {
        let dir =
            std::env::temp_dir().join(format!("af-update-cache-{:032x}", rand::random::<u128>()));
        fs::create_dir(&dir).unwrap();
        Self(fs::canonicalize(dir).unwrap())
    }
}

impl Drop for Scratch {
    fn drop(&mut self) {
        let _ = fs::remove_dir_all(&self.0);
    }
}

#[test]
fn only_signed_strictly_newer_stable_releases_are_candidates() {
    assert!(parse_key(None).is_err());
    assert!(parse_key(Some("")).is_err());
    assert!(parse_key(Some("bm90LWEta2V5")).is_err());
    assert!(metadata().candidate(&test_key(), "0.4.8-beta.2").is_err());
    for current in ["0.4.8", "0.4.10", "1.0.0"] {
        assert!(metadata()
            .candidate(&test_key(), current)
            .unwrap()
            .is_none());
    }
    let verified = candidate();
    assert_eq!(verified.version, "0.4.8");
    assert_eq!(verified.url, format!("{RELEASES}/tag/v0.4.8"));
    assert_eq!(verified.size, PAYLOAD.len() as u64);
    let mut changed = metadata();
    changed.body = changed.body.replace("0.4.8", "0.4.9");
    assert_eq!(
        changed.candidate(&test_key(), "0.4.7").unwrap_err(),
        SIGNATURE
    );
    let mut changed = metadata();
    changed.signature = String::new();
    assert!(changed.authenticate(&test_key()).is_err());
}

#[test]
fn reject_wrong_product_channel_file_identity_and_size_even_if_signed() {
    let raw: serde_json::Value = serde_json::from_str(BODY).unwrap();
    for (field, value) in [
        ("/schemaVersion", serde_json::json!(2)),
        ("/product", serde_json::json!("other")),
        ("/channel", serde_json::json!("trusted-beta")),
        ("/platform", serde_json::json!("windows-arm64")),
        ("/version", serde_json::json!("0.4.8-beta")),
        ("/buildId", serde_json::json!("../../bad")),
        ("/notes", serde_json::json!("")),
        ("/notes", serde_json::json!("更新\n正文")),
        ("/notes", serde_json::json!("更".repeat(501))),
        ("/installer/name", serde_json::json!("../app.exe")),
        ("/installer/size", serde_json::json!(0)),
        ("/installer/size", serde_json::json!(INSTALLER_LIMIT + 1)),
        (
            "/installer/url",
            serde_json::json!("https://github.com/other/release.exe"),
        ),
        ("/installer/sha256", serde_json::json!("0".repeat(63))),
    ] {
        let mut raw = raw.clone();
        *raw.pointer_mut(field).unwrap() = value;
        let manifest: Manifest = serde_json::from_value(raw).unwrap();
        assert!(manifest.validate().is_err(), "{field}");
    }
}

#[test]
fn only_product_tag_or_github_release_asset_redirects() {
    let source = reqwest::Url::parse(&format!("{RELEASES}/latest/download/latest.json")).unwrap();
    let allowed =
        |url: &str| transport::allowed_redirect(&source, &reqwest::Url::parse(url).unwrap());
    assert!(allowed(&format!("{RELEASES}/download/v0.4.8/latest.json")));
    assert!(allowed("https://release-assets.githubusercontent.com/github-production-release-asset/1/2?signature=test"));
    for target in [
        "http://release-assets.githubusercontent.com/github-production-release-asset/1/2",
        "https://release-assets.githubusercontent.com:999/github-production-release-asset/1/2",
        "https://other@release-assets.githubusercontent.com/github-production-release-asset/1/2",
        "https://release-assets.githubusercontent.com.example.org/github-production-release-asset/1/2",
        "https://github.com/A1m233/agent-friend/releases/download/v0.4.8/other.json",
        "https://github.com/A1m233/agent-friend-guide/releases/download/v0.4.8/latest.json",
        "https://github.com/A1m233/agent-friend/releases/download/v0.4.8-beta/latest.json",
        "https://127.0.0.1/file",
    ] {
        assert!(!allowed(target), "{target}");
    }
}

fn response(data: &'static [u8]) -> reqwest::Response {
    let chunks = futures_util::stream::iter(data.chunks(4).map(Ok::<_, std::io::Error>));
    tauri::http::Response::new(reqwest::Body::wrap_stream(chunks)).into()
}

#[tokio::test]
async fn interruptions_keep_only_a_bounded_prefix_and_never_publish_ready() {
    let target = candidate();
    for (data, cancel, reason, retained) in [
        (PAYLOAD, true, "update_cancelled", 4),
        (&PAYLOAD[..12], false, "update_unavailable", 12),
        (b"AF test fixture\n+", false, PACKAGE, 0),
        (b"AF test fixturE\n", false, PACKAGE, 0),
    ] {
        let dir = Scratch::new();
        let result = transport::prepare_with(
            &dir.0,
            &target,
            |n| !cancel || n < 8,
            test_key(),
            |_, _| async move { Ok(response(data)) },
        )
        .await;
        assert_eq!(result.unwrap_err(), reason);
        assert_eq!(partial_size(&dir.0, &target).unwrap(), retained);
        assert!(!target.path(&dir.0).exists());
        assert!(cached(&dir.0, "0.4.7").unwrap().is_none());
    }
}

fn seed(dir: &Scratch, prefix: &[u8]) {
    use std::io::Write;
    let (mut file, offset) = partial::open(&dir.0, &candidate()).unwrap();
    assert_eq!(offset, 0);
    file.write_all(prefix).unwrap();
}

fn suffix() -> reqwest::Response {
    tauri::http::Response::builder()
        .status(206)
        .header("Content-Range", "bytes 4-15/16")
        .header("Content-Length", "12")
        .body(reqwest::Body::from(&PAYLOAD[4..]))
        .unwrap()
        .into()
}

#[tokio::test]
async fn dropping_a_stalled_transfer_resumes_on_the_original_signed_url() {
    use futures_util::{stream, FutureExt, StreamExt};
    let dir = Scratch::new();
    let target = candidate();
    let pending = transport::prepare_with(
        &dir.0,
        &target,
        |_| true,
        test_key(),
        |_, offset| async move {
            assert_eq!(offset, 0);
            assert!(!transport::headers(offset).contains_key("Range"));
            let chunks =
                stream::iter([Ok::<_, std::io::Error>(&PAYLOAD[..4])]).chain(stream::pending());
            Ok(tauri::http::Response::new(reqwest::Body::wrap_stream(chunks)).into())
        },
    );
    assert!(pending.now_or_never().is_none());
    assert_eq!(partial_size(&dir.0, &candidate()).unwrap(), 4);

    let failed = transport::prepare_with(
        &dir.0,
        &target,
        |_| true,
        test_key(),
        |_, _| async { Err("update_timeout".into()) },
    )
    .await;
    assert_eq!(failed.unwrap_err(), "update_timeout");
    assert_eq!(partial_size(&dir.0, &candidate()).unwrap(), 4);
    transport::prepare_with(
        &dir.0,
        &target,
        |_| true,
        test_key(),
        |url, offset| async move {
            assert_eq!(
                url,
                format!("{RELEASES}/download/v0.4.8/agent-friend_0.4.8_windows_x64-setup.exe")
            );
            assert_eq!(offset, 4);
            assert_eq!(transport::headers(offset)["Range"], "bytes=4-");
            assert_eq!(transport::headers(offset)["Accept-Encoding"], "identity");
            Ok(suffix())
        },
    )
    .await
    .unwrap();
    assert_eq!(fs::read(target.path(&dir.0)).unwrap(), PAYLOAD);
    assert_eq!(partial_size(&dir.0, &target).unwrap(), 0);
}

#[tokio::test]
async fn reject_mixed_or_ambiguous_ranges_before_touching_the_prefix() {
    let dir = Scratch::new();
    let target = candidate();
    seed(&dir, &PAYLOAD[..4]);
    for (name, value) in [
        ("Content-Range", "bytes 5-15/16"),
        ("Content-Range", "bytes 4-14/16"),
        ("Content-Range", "bytes 4-15/17"),
        ("Content-Range", "bytes 4-15/*"),
        ("Content-Encoding", "gzip"),
        ("Transfer-Encoding", "gzip"),
        ("Transfer-Encoding", "chunked"),
        ("Content-Type", "multipart/byteranges"),
        ("Content-Length", "13"),
        ("Content-Length", "bad"),
        ("duplicate", "bytes 4-15/16"),
        ("missing", ""),
    ] {
        let result = transport::prepare_with(
            &dir.0,
            &target,
            |_| true,
            test_key(),
            |_, _| async move {
                let mut response = suffix();
                let headers = response.headers_mut();
                match name {
                    "missing" => {
                        headers.remove("Content-Range");
                    }
                    "duplicate" => {
                        headers.append("Content-Range", value.parse().unwrap());
                    }
                    _ => {
                        headers.insert(name, value.parse().unwrap());
                    }
                }
                Ok(response)
            },
        )
        .await;
        assert_eq!(result.unwrap_err(), PACKAGE, "{name}: {value}");
        assert_eq!(fs::read(partial::path(&dir.0)).unwrap(), &PAYLOAD[..4]);
        assert!(!target.path(&dir.0).exists());
    }
}

#[tokio::test]
async fn ignored_range_replaces_old_bytes_and_416_retries_once_without_range() {
    for failures in 0..=2 {
        let dir = Scratch::new();
        let target = candidate();
        seed(&dir, b"xxxx");
        let mut requests = Vec::new();
        let result = transport::prepare_with(
            &dir.0,
            &target,
            |_| true,
            test_key(),
            |_, offset| {
                requests.push(offset);
                let reject = requests.len() <= failures;
                async move {
                    if reject {
                        return Ok(tauri::http::Response::builder()
                            .status(416)
                            .body(reqwest::Body::from(&PAYLOAD[..]))
                            .unwrap()
                            .into());
                    }
                    Ok(response(PAYLOAD))
                }
            },
        )
        .await;
        assert_eq!(requests, if failures == 0 { vec![4] } else { vec![4, 0] });
        if failures == 2 {
            assert_eq!(result.unwrap_err(), "update_unavailable");
            assert_eq!(fs::read(partial::path(&dir.0)).unwrap(), b"xxxx");
        } else {
            result.unwrap();
            assert_eq!(fs::read(target.path(&dir.0)).unwrap(), PAYLOAD);
        }
    }
}

#[tokio::test]
async fn full_prefix_is_verified_locally_and_corruption_cannot_be_promoted() {
    for valid in [true, false] {
        let dir = Scratch::new();
        let target = candidate();
        seed(&dir, if valid { PAYLOAD } else { b"AF test fixturE\n" });
        let result = transport::prepare_with(
            &dir.0,
            &target,
            |_| true,
            test_key(),
            |_, _| async { panic!("a complete prefix needs no new request") },
        )
        .await;
        assert_eq!(partial_size(&dir.0, &target).unwrap(), 0);
        assert_eq!(target.path(&dir.0).exists(), valid);
        assert_eq!(dir.0.join("ready.json").exists(), valid);
        if !valid {
            assert_eq!(result.unwrap_err(), PACKAGE);
        } else {
            result.unwrap();
        }
    }
}

#[tokio::test]
async fn valid_range_headers_cannot_make_a_mixed_payload_installable() {
    let dir = Scratch::new();
    let target = candidate();
    seed(&dir, b"xxxx");
    let result = transport::prepare_with(
        &dir.0,
        &target,
        |_| true,
        test_key(),
        |_, _| async { Ok(suffix()) },
    )
    .await;
    assert_eq!(result.unwrap_err(), PACKAGE);
    assert_eq!(partial_size(&dir.0, &target).unwrap(), 0);
    assert!(!target.path(&dir.0).exists());
    assert!(!dir.0.join("ready.json").exists());
}

#[test]
fn prefix_requires_matching_signed_bytes_length_and_file_identity() {
    let dir = Scratch::new();
    let target = candidate();
    assert_eq!(partial_size(&dir.0.join("absent"), &target).unwrap(), 0);
    seed(&dir, &PAYLOAD[..4]);
    let mut other = target.clone();
    other.signed.body.push(' ');
    assert_eq!(partial_size(&dir.0, &other).unwrap(), 0);
    assert_eq!(partial_size(&dir.0, &target).unwrap(), 4);
    let path = partial::path(&dir.0);
    let unrelated = dir.0.join("unrelated");
    fs::rename(&path, &unrelated).unwrap();
    fs::write(&path, b"ABCD").unwrap();
    assert_eq!(partial_size(&dir.0, &target).unwrap(), 0);
    seed(&dir, b"larger than the installer");
    assert_eq!(partial_size(&dir.0, &target).unwrap(), 0);
    forget_partial(&dir.0).unwrap();
    forget_partial(&dir.0).unwrap();
    assert_eq!(fs::read(unrelated).unwrap(), &PAYLOAD[..4]);
    assert_eq!(dir.0.read_dir().unwrap().count(), 1);
}

#[test]
fn never_write_through_hard_links_or_non_files() {
    let dir = Scratch::new();
    seed(&dir, &PAYLOAD[..4]);
    let path = partial::path(&dir.0);
    let other = dir.0.join("other");
    fs::hard_link(&path, &other).unwrap();
    assert!(partial::open(&dir.0, &candidate()).is_err());
    assert!(forget_partial(&dir.0).is_err());
    assert_eq!(fs::read(&other).unwrap(), &PAYLOAD[..4]);
    fs::remove_file(&path).unwrap();
    fs::create_dir(&path).unwrap();
    assert!(partial::open(&dir.0, &candidate()).is_err());
    assert!(forget_partial(&dir.0).is_err());
    assert!(path.is_dir());
}

#[tokio::test]
async fn cached_payload_is_reused_only_after_authentication() {
    let dir = Scratch::new();
    let target = candidate();
    let path = target.path(&dir.0);
    let fetch = |url: String, _| async move {
        assert_eq!(
            url,
            format!("{RELEASES}/download/v0.4.8/agent-friend_0.4.8_windows_x64-setup.exe")
        );
        Ok(response(PAYLOAD))
    };
    let offline = |_, _| async { Err("update_unavailable".into()) };
    transport::prepare_with(&dir.0, &target, |_| true, test_key(), fetch)
        .await
        .unwrap();
    transport::prepare_with(&dir.0, &target, |_| true, test_key(), offline)
        .await
        .unwrap();
    fs::write(&path, b"AF test fixturE\n").unwrap();
    let missing = transport::prepare_with(&dir.0, &target, |_| true, test_key(), offline).await;
    assert_eq!(missing.unwrap_err(), "update_unavailable");
    transport::prepare_with(&dir.0, &target, |_| true, test_key(), fetch)
        .await
        .unwrap();
    assert_eq!(fs::read(path).unwrap(), PAYLOAD);
    assert!(cache::lock_with_key(
        &dir.0,
        &target.version,
        &target.build_id,
        &target.sha256,
        &test_key()
    )
    .is_ok());
}

#[test]
fn forgetting_ready_revokes_startup_without_trusting_cached_paths() {
    let dir = Scratch::new();
    forget_ready(&dir.0.join("absent")).unwrap();
    let target = candidate();
    fs::write(target.path(&dir.0), PAYLOAD).unwrap();
    target.commit(&dir.0, &test_key()).unwrap();
    forget_ready(&dir.0).unwrap();
    forget_ready(&dir.0).unwrap();
    assert!(cached(&dir.0, "0.4.7").unwrap().is_none());

    let marker = dir.0.join("ready.json");
    let other = dir.0.join(format!("{}.exe", "a".repeat(64)));
    fs::write(&other, b"unrelated").unwrap();
    let mut tampered = metadata();
    tampered.body = tampered.body.replace(&target.sha256, &"a".repeat(64));
    fs::write(&marker, serde_json::to_vec(&tampered).unwrap()).unwrap();
    forget_ready(&dir.0).unwrap();
    assert!(!marker.exists());
    assert_eq!(fs::read(&other).unwrap(), b"unrelated");
    fs::create_dir(&marker).unwrap();
    assert!(forget_ready(&dir.0).is_err());
    assert!(marker.is_dir());
}

#[test]
fn handoff_pins_exact_verified_bytes_and_rejects_replacement() {
    let dir = Scratch::new();
    let tested = candidate();
    let path = tested.path(&dir.0);
    fs::write(&path, PAYLOAD).unwrap();
    tested.commit(&dir.0, &test_key()).unwrap();
    let lock = |version, id, hash| cache::lock_with_key(&dir.0, version, id, hash, &test_key());
    assert!(lock("0.4.9", &tested.build_id, &tested.sha256).is_err());
    assert!(lock(&tested.version, "other", &tested.sha256).is_err());
    assert!(lock(&tested.version, &tested.build_id, "other").is_err());
    let open = || lock(&tested.version, &tested.build_id, &tested.sha256);
    let guard = open().unwrap();
    assert_eq!(guard.path(), path);
    #[cfg(windows)]
    {
        assert!(fs::write(&path, b"replacement").is_err());
        assert!(fs::rename(&path, dir.0.join("moved.exe")).is_err());
        assert!(fs::rename(&dir.0, dir.0.with_extension("moved")).is_err());
    }
    drop(guard);
    fs::write(&path, b"AF test fixturE\n").unwrap();
    assert!(open().is_err());
    fs::write(&path, PAYLOAD).unwrap();
    let mut manifest = metadata().authenticate(&test_key()).unwrap();
    // Even if the SHA matches, an unrelated but well-formed signature must fail.
    manifest.installer.signature = SIGNED.into();
    assert_eq!(
        cache::verify_file(&path, &manifest.installer, &test_key()).unwrap_err(),
        SIGNATURE
    );
    fs::write(dir.0.join("ready.json"), b"{}").unwrap();
    assert!(open().is_err());
}
