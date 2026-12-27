use super::*;

fn with_env(url: &str, pairs: &[(&str, &str)]) -> Result<Option<Route>, &'static str> {
    environment(&Url::parse(url).unwrap(), |key| {
        pairs
            .iter()
            .find(|(name, _)| *name == key)
            .map(|(_, value)| value.to_string())
            .ok_or(VarError::NotPresent)
    })
}

const ORIGIN: &str = "https://github.com/releases";
const CDN: &str = "https://release-assets.githubusercontent.com/github-production-release-asset";

#[tokio::test]
async fn only_validated_redirects_reach_proxy_lookup() {
    let mut direct = Vec::new();
    let result = follow(
        ORIGIN,
        |_, target| target.as_str() == CDN,
        |target| {
            let route = with_env(
                target.as_str(),
                &[("NO_PROXY", "github.com"), ("HTTPS_PROXY", "proxy:8123")],
            )
            .unwrap()
            .unwrap();
            direct.push(matches!(route, Route::Direct));
            let next = if target.as_str() == ORIGIN {
                CDN
            } else {
                "https://untrusted.invalid/"
            };
            let response = tauri::http::Response::builder()
                .status(302)
                .header(LOCATION, next)
                .body(reqwest::Body::from(""))
                .unwrap();
            std::future::ready(Ok(response.into()))
        },
    )
    .await;
    assert_eq!(result.unwrap_err(), UNAVAILABLE);
    assert_eq!(direct, [true, false]);
}

#[test]
fn rechecks_environment_exceptions_for_each_destination() {
    let vars = [
        ("NO_PROXY", "localhost, .githubusercontent.com:443"),
        ("HTTPS_PROXY", "127.0.0.1:8080"),
        ("ALL_PROXY", "http://elsewhere:8888"),
    ];
    assert!(
        matches!(with_env(ORIGIN, &vars), Ok(Some(Route::Proxy(url))) if url.port() == Some(8080))
    );
    assert!(matches!(with_env(CDN, &vars), Ok(Some(Route::Direct))));
    assert!(matches!(with_env(ORIGIN, &[]), Ok(None)));
    assert!(matches!(
        with_env(ORIGIN, &[("all_proxy", "https://proxy:8123"), ("no_proxy", "hub.com,github.com:80")]),
        Ok(Some(Route::Proxy(url))) if url.scheme() == "https"
    ));
    assert!(matches!(
        with_env(CDN, &[("NO_PROXY", "*")]),
        Ok(Some(Route::Direct))
    ));
}

#[test]
fn invalid_explicit_proxy_never_falls_through_to_another_route() {
    for endpoint in [
        "",
        "https://",
        "https://proxy:invalid",
        "http://proxy:0/",
        "http://bad name",
        "http://proxy/prefix",
        "socks5://localhost:8080",
        "http://proxy?token=private",
    ] {
        let vars = [("HTTPS_PROXY", endpoint), ("ALL_PROXY", "localhost:8080")];
        assert!(matches!(with_env(ORIGIN, &vars), Err(PROXY)));
    }
}

#[tokio::test]
async fn connect_authentication_failure_is_reported_without_credentials() {
    use tokio::{
        io::{AsyncBufReadExt, AsyncWriteExt, BufReader},
        net::TcpListener,
    };

    // Both addresses are loopback. Only the proxy should receive a connection.
    let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
    let proxy = endpoint(&format!(
        "http://user:private@{}",
        listener.local_addr().unwrap()
    ))
    .unwrap();
    let server = async {
        let (socket, _) = listener.accept().await.unwrap();
        let mut reader = BufReader::new(socket);
        let mut line = String::new();
        reader.read_line(&mut line).await.unwrap();
        assert!(line.starts_with("CONNECT 127.0.0.1:443 "));
        while line != "\r\n" {
            line.clear();
            assert!(reader.read_line(&mut line).await.unwrap() > 0);
        }
        reader
            .get_mut()
            .write_all(b"HTTP/1.1 407 Proxy Authentication Required\r\nContent-Length: 0\r\n\r\n")
            .await
            .unwrap();
    };
    let target = Url::parse("https://127.0.0.1/path?token=private").unwrap();
    let request = send(target.clone(), proxy, HeaderMap::new(), None);
    let (result, ()) = tokio::time::timeout(
        Duration::from_secs(5),
        futures_util::future::join(request, server),
    )
    .await
    .unwrap();
    assert!(matches!(result, Err(AUTH)));

    let refused = endpoint(&listener.local_addr().unwrap().to_string()).unwrap();
    drop(listener);
    assert!(matches!(
        send(target, refused, HeaderMap::new(), None).await,
        Err(PROXY)
    ));
}
