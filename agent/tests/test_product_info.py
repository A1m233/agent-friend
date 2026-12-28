import json
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
from agent.product_info import ProductInfoService
from agent.product_info.releases import (
    API_URL,
    REPOSITORY_URL,
    GitHubProductReleases,
    summarize_user_changes,
)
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
    assert summarize_user_changes(result["changelog"]) is None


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


def marked(body: str) -> str:
    return (
        "<!-- af:users:start -->\n"
        + body
        + "\n<!-- af:users:end -->\n\n<details>\n<summary>安装包校验与技术信息</summary>"
        + "\n\n构建编号 123\n\n</details>\n"
    )


def test_history_and_available_queries_share_cache_and_user_text(tmp_path: Path) -> None:
    body = (
        "## 从 0.4.7 升级到 0.4.8\n\n重新打开长对话时，等待时间缩短了。\n\n"
        "- 修复了在高缩放屏幕上截图偏移的问题。"
    )
    value = {**facts(), "history_status": "first_install", "previous": None}
    value["current"]["version"] = "0.4.7"
    requests = []

    def network(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        assert request.extensions["timeout"]["read"] <= 5
        return httpx.Response(
            200,
            json=[
                release("0.4.8", 1, marked(body).replace("构建编号 123", "X" * 50_000)),
                release("0.4.7", 2, "上一版"),
                release("0.4.9", 3, "尚未提供的更新"),
            ],
        )

    query = service(
        tmp_path,
        network,
        value=value,
        clock=lambda: datetime(2026, 12, 27, tzinfo=UTC),
    )
    assert query.query("changes")["changelog"]["status"] == "not_applicable"
    assert query.available_changes("0.4.8")["source"] == "live"
    changes = query.available_changes("0.4.8")
    assert changes == {
        "status": "complete",
        "from_version": "0.4.7",
        "to_version": "0.4.8",
        "source": "cache",
        "fetched_at": "2026-12-27T00:00:00+00:00",
        "stale": False,
        "reasons": [],
        "releases": [
            {
                "release_id": 1,
                "version": "0.4.8",
                "url": f"{REPOSITORY_URL}/releases/tag/v0.4.8",
                "body": body,
                "published_at": None,
                "updated_at": None,
            }
        ],
    }
    value.update(history_status="known", previous=value["current"])
    value["current"] = {**value["current"], "version": "0.4.8"}
    assert query.query("changes")["changelog"] == changes
    assert len(requests) == 1


def test_skipped_public_release_preserves_only_applicable_sections(tmp_path: Path) -> None:
    recent = "## 从 0.4.3 升级到 0.4.4\n\n截图更准了。\n\n- 修复了窗口边缘的偏移。"
    earlier = "## 从 0.4.2 升级到 0.4.3\n\n聊天时能截图了。\n\n- 点击截图按钮框选。"
    catalog = [release("0.4.2"), release("0.4.4", 2, marked(recent + "\n\n" + earlier))]
    value = facts()
    query = service(tmp_path, lambda r: httpx.Response(200, json=catalog), value=value)
    full = query.available_changes("0.4.4")
    assert full["status"] == "complete"
    assert full["releases"][0]["body"] == recent + "\n\n" + earlier
    value["current"]["version"] = "0.4.3"
    partial = query.available_changes("0.4.4")
    assert partial["releases"][0]["body"] == recent
    assert partial["reasons"] == ["release_boundary_missing"]


def test_duplicate_supplement_and_unmarked_older_notes(tmp_path: Path) -> None:
    recent = "## 从 0.4.1 升级到 0.4.2\n\n修复截图偏移。\n\n- 放大显示后截图也能对准。"
    earlier = "## 从 0.4.0 升级到 0.4.1\n\n重复的内容。\n\n- 旧说明。"
    catalog = [
        release("0.4.0"),
        release("0.4.1", 2, "历史正文\n\n[下载](https://example.com)"),
        release("0.4.2", 3, marked(recent + "\n\n" + earlier).replace("\n", "\r\n")),
    ]
    query = service(tmp_path, lambda r: httpx.Response(200, json=catalog))
    result = query.query("changes")["changelog"]
    assert result["releases"][0]["body"] == catalog[1]["body"]
    assert result["releases"][1]["body"].splitlines() == recent.splitlines()


def test_explicit_range_exposes_missing_middle_even_with_both_boundary_tags(tmp_path: Path) -> None:
    recent = "## 从 0.4.1 升级到 0.4.2\n\n截图更准了。\n\n- 放大显示后截图也能对准。"
    catalog = [release("0.4.0"), release("0.4.2", 2, marked(recent))]
    query = service(tmp_path, lambda r: httpx.Response(200, json=catalog))
    result = query.query("changes")["changelog"]
    assert result["status"] == "partial"
    assert result["reasons"] == ["release_boundary_missing"]
    assert result["releases"][0]["body"] == recent
    assert summarize_user_changes(result) == (
        "截图更准了。\n\n部分版本的更新说明不完整。",
        False,
    )


@pytest.mark.parametrize(
    "bad",
    [
        "<!-- af:users:start -->没有结束标记",
        "<!-- af:users:end -->",
        marked(""),
        marked("## 从 0.4.1 升级到 0.4.3\n\n错版"),
        marked("## 从 0.4.1 升级到 0.4.2\n\n<details>技术信息</details>"),
        marked("## 从 0.4.1 升级到 0.4.2\n\n文字\n\n## 从 0.4.0 升级到 0.4.2\n\n重复"),
    ],
)
def test_bad_user_note_sections_never_expose_the_appendix(tmp_path: Path, bad: str) -> None:
    catalog = [release("0.4.0"), release("0.4.2", 2, bad)]
    query = service(tmp_path, lambda r: httpx.Response(200, json=catalog))
    result = query.query("changes")["changelog"]
    assert result["status"] == "partial"
    assert result["reasons"] == ["missing_release_body"]
    assert result["releases"][0]["body"] == ""


def test_available_checks_target_and_reports_partial_catalog(tmp_path: Path) -> None:
    value = facts()
    query = service(tmp_path, lambda r: pytest.fail("unexpected HTTP"), value=value)
    for invalid in ["0.4.2", "0.4.0", "0.4.3-beta", ""]:
        assert query.available_changes(invalid)["reason"] == "invalid_version_range"
    value["current"]["distribution"] = "trusted-beta"
    assert query.available_changes("0.4.3")["reason"] == "not_public_stable_build"

    def fail(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("private detail")

    failed = service(tmp_path, fail).available_changes("0.4.3")
    assert failed["status"] == "unavailable"
    assert failed["releases"] == []
    assert "release_fetch_failed" in failed["reasons"]
    assert "private detail" not in str(failed)


def test_installed_summary_covers_applied_sections_and_legacy_releases(tmp_path: Path) -> None:
    value = facts()
    value["current"]["version"] = "0.4.3"
    body = marked(
        "## 从 0.4.2 升级到 0.4.3\n\n缩放后也能截图。\n\n- 详细操作。\n\n"
        "## 从 0.4.1 升级到 0.4.2\n\n可在对话中截图。\n\n- 更多细节。\n\n"
        "## 从 0.4.0 升级到 0.4.1\n\n已有独立发布，不应重复。"
    )
    catalog = [
        release("0.4.4", 4, "未来版本"),
        release("0.4.3", 3, body.replace("\n", "\r\n")),
        release(
            "0.4.1",
            2,
            "## 从 0.4.0 升级到 0.4.1\n\n旧版说明。\n\n"
            "## 已知问题\n\n说明。\n\n## Windows x64 正式安装包\n\n校验信息。",
        ),
        release("0.4.0", 1, "已安装的旧版"),
    ]
    query = service(tmp_path, lambda _: httpx.Response(200, json=catalog), value=value)
    assert summarize_user_changes(query.query("changes")["changelog"]) == (
        "0.4.3 · 缩放后也能截图。\n\n0.4.2 · 可在对话中截图。\n\n0.4.1 · 旧版说明。",
        True,
    )


def test_installed_summary_flags_gaps_stale_cache_and_truncation(tmp_path: Path) -> None:
    now = [datetime(2026, 12, 27, tzinfo=UTC)]
    catalog = [
        release("0.4.0"),
        release("0.4.1", 2, "长" * 3000),
        release("0.4.2", 3, None),
    ]

    def fetch(request: httpx.Request) -> httpx.Response:
        if now[0].day == 27:
            return httpx.Response(200, json=catalog)
        raise httpx.ReadTimeout("private detail")

    query = service(tmp_path, fetch, clock=lambda: now[0])
    query.query("changes")
    now[0] += timedelta(days=2)
    summary = summarize_user_changes(query.query("changes")["changelog"])
    assert summary is not None
    notes, complete = summary
    assert not complete and len(notes) <= 2048
    assert notes.startswith("0.4.1 · 长")
    assert "截断" in notes and "过期缓存" in notes and "不完整" in notes
    assert "private detail" not in notes


def test_installed_summary_unavailable_without_usable_user_text(tmp_path: Path) -> None:
    query = service(tmp_path, lambda _: httpx.Response(503))
    assert summarize_user_changes(query.query("changes")["changelog"]) is None
    catalog = [release("0.4.0"), release("0.4.2", 2, marked(""))]
    query = service(tmp_path, lambda _: httpx.Response(200, json=catalog))
    assert summarize_user_changes(query.query("changes")["changelog"]) is None


@pytest.mark.parametrize(
    "body",
    [
        "<details><summary>安装包校验与技术信息</summary>构建编号 123</details>",
        "## 从 0.4.2 升级到 0.4.3\n\n不属于本机版本。",
    ],
)
def test_legacy_summary_skips_appendix_and_mismatched_version(tmp_path: Path, body: str) -> None:
    catalog = [release("0.4.0"), release("0.4.2", 2, body)]
    query = service(tmp_path, lambda _: httpx.Response(200, json=catalog))
    assert summarize_user_changes(query.query("changes")["changelog"]) is None
