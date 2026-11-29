import json
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
from agent.product_info import ProductInfoService
from agent.product_info.releases import API_URL, REPOSITORY_URL, GitHubProductReleases
from agent.tools import ToolRegistry, make_default_registry
from agent.tools.builtin.product_info import GetProductInfoTool


def facts() -> dict[str, Any]:
    current = {
        "version": "0.4.2",
        "build_id": "current",
        "profile_id": "production",
        "distribution": "ordinary",
        "build_mode": "formal",
        "dirty": False,
    }
    return {
        "runtime": "packaged",
        "current": current,
        "history_status": "known",
        "previous": {**current, "version": "0.4.0", "build_id": "old"},
    }


def release(version: str, number: int = 1, body: str | None = "Changes") -> dict[str, Any]:
    return {
        "id": number,
        "tag_name": f"v{version}",
        "body": body,
        "draft": False,
        "prerelease": False,
        "html_url": f"{REPOSITORY_URL}/releases/tag/v{version}",
    }


def service(
    tmp_path: Path,
    handler: Callable[[httpx.Request], httpx.Response],
    *,
    value: dict[str, Any] | None = None,
    clock: Callable[[], datetime] = lambda: datetime.now(UTC),
) -> ProductInfoService:
    return ProductInfoService(
        cache_path=tmp_path / "releases.json",
        facts=lambda: value or facts(),
        client=GitHubProductReleases(transport=httpx.MockTransport(handler)),
        clock=clock,
    )


def test_versions_never_calls_network_and_registry_validates_arguments(tmp_path: Path) -> None:

    def network(request: httpx.Request) -> httpx.Response:
        raise AssertionError("local query must not use HTTP")

    registry = ToolRegistry([GetProductInfoTool(service(tmp_path, network))])
    result = registry.invoke("get_product_info", {"operation": "versions"})
    assert not result.is_error
    assert json.loads(result.text)["previous"]["version"] == "0.4.0"
    invalid = registry.validate("get_product_info", {"operation": "versions", "version": "0.1.0"})
    assert invalid is not None


def test_skipped_versions_use_full_pagination_and_semver_not_response_order(tmp_path: Path) -> None:
    seen = []

    def network(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        assert "authorization" not in request.headers
        if request.url.params["page"] == "1":
            return httpx.Response(
                200,
                json=[release("0.4.3"), release("0.4.2", 2)],
                headers={"Link": f'<{API_URL}?page=2>; rel="next"'},
            )
        return httpx.Response(
            200,
            json=[release("0.4.0", 3), release("0.4.1", 4), {**release("0.4.1", 5), "draft": True}],
        )

    result = service(tmp_path, network).query("changes")["changelog"]
    assert result["status"] == "complete"
    assert [r["version"] for r in result["releases"]] == ["0.4.1", "0.4.2"]
    assert len(seen) == 2
    assert json.loads((tmp_path / "releases.json").read_text())["etag"] is None


def test_cache_etag_refresh_offline_fallback_and_versions_survive(tmp_path: Path) -> None:
    now = [datetime(2026, 11, 29, tzinfo=UTC)]
    mode = ["success"]
    requests = []

    def network(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if mode[0] == "failure":
            return httpx.Response(429)
        if mode[0] == "unchanged":
            assert request.headers["if-none-match"] == '"catalog"'
            return httpx.Response(304)
        return httpx.Response(
            200,
            json=[release("0.4.0"), release("0.4.1", 2), release("0.4.2", 3)],
            headers={"ETag": '"catalog"'},
        )

    query = service(tmp_path, network, clock=lambda: now[0])
    assert query.query("changes")["changelog"]["source"] == "live"
    assert query.query("changes")["changelog"]["source"] == "cache"
    assert len(requests) == 1
    now[0] += timedelta(days=2)
    mode[0] = "unchanged"
    assert query.query("changes")["changelog"]["status"] == "complete"
    now[0] += timedelta(days=2)
    mode[0] = "failure"
    result = query.query("changes")
    assert result["current"]["version"] == "0.4.2"
    assert result["changelog"]["source"] == "stale_cache"
    assert result["changelog"]["stale"] is True
    assert "release_rate_limited" in result["changelog"]["reasons"]


@pytest.mark.parametrize("state", ["first_install", "unknown", "unsupported"])
def test_missing_history_never_uses_latest_release(tmp_path: Path, state: str) -> None:
    value = {**facts(), "previous": None, "history_status": state}

    def network(request: httpx.Request) -> httpx.Response:
        raise AssertionError("no known comparison range")

    result = service(tmp_path, network, value=value).query("changes")
    assert result["changelog"]["reason"] == state


@pytest.mark.parametrize(
    "overrides",
    [
        {"build_mode": "local-test"},
        {"distribution": "trusted-beta"},
        {"profile_id": "installer-smoke"},
        {"dirty": True},
    ],
)
def test_non_public_build_cannot_claim_stable_changelog(
    tmp_path: Path, overrides: dict[str, Any]
) -> None:
    value = facts()
    value["current"].update(overrides)
    result = service(tmp_path, lambda r: pytest.fail("unexpected HTTP"), value=value).query(
        "changes"
    )
    assert result["changelog"]["reason"] == "not_public_stable_build"


def test_missing_body_or_boundary_is_partial_and_failure_is_visible(tmp_path: Path) -> None:
    query = service(tmp_path, lambda r: httpx.Response(200, json=[release("0.4.2", body=None)]))
    result = GetProductInfoTool(query).invoke({"operation": "changes"})
    assert result.is_error
    payload = json.loads(result.text)
    assert payload["current"]["version"] == "0.4.2"
    assert set(payload["changelog"]["reasons"]) == {
        "missing_release_body",
        "release_boundary_missing",
    }


def test_bad_cache_and_network_leave_local_facts_available(tmp_path: Path) -> None:
    (tmp_path / "releases.json").write_text('{"corrupt":', encoding="utf-8")
    query = service(tmp_path, lambda r: httpx.Response(503))
    result = query.query("changes")
    assert result["changelog"]["status"] == "unavailable"
    assert query.query("versions")["previous"]["version"] == "0.4.0"


def test_external_urls_and_oversized_results_are_not_silently_accepted(tmp_path: Path) -> None:
    bad = service(
        tmp_path,
        lambda r: httpx.Response(
            200, json=[{**release("0.4.2"), "html_url": "https://example.com"}]
        ),
    )
    assert "release_source_mismatch" in bad.query("changes")["changelog"]["reasons"]
    large = service(
        tmp_path,
        lambda r: httpx.Response(200, json=[release("0.4.0"), release("0.4.2", 2, "x" * 50000)]),
    )
    result = large.query("changes")["changelog"]
    assert result["status"] == "partial"
    assert result["releases"][0]["truncated"]


def test_factory_exposes_tool_without_host_version_context(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("AGENT_FRIEND_DATA_DIR", str(tmp_path))
    registry = make_default_registry(stderr_warn=False)
    assert "get_product_info" in registry
    assert registry.identity("get_product_info").namespace == "product_info"
    assert not (tmp_path / "product-info").exists()
