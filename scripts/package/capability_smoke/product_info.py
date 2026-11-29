"""Offline frozen coverage of host version parsing -> tool -> release cache."""

from __future__ import annotations

import json
import tempfile
from pathlib import Path


def run_product_info_smoke() -> dict[str, object]:
    import httpx
    from agent.product_info import ProductInfoService
    from agent.product_info.releases import REPOSITORY_URL, GitHubProductReleases
    from agent.tools import ToolRegistry
    from agent.tools.builtin.product_info import GetProductInfoTool
    from runtime_config.product_info import product_version_facts

    current = {
        "schemaVersion": 1,
        "productVersion": "0.4.2",
        "buildId": "new",
        "profileId": "production",
        "sourceCommit": "a" * 40,
        "distribution": "ordinary",
        "buildMode": "formal",
        "dirty": False,
    }
    previous = {**current, "productVersion": "0.4.1", "buildId": "old"}
    history = {
        "schemaVersion": 1,
        "buildId": "new",
        "profileId": "production",
        "currentVersion": "0.4.2",
        "status": "known",
        "previous": previous,
    }
    calls = []

    def respond(request: httpx.Request) -> httpx.Response:
        calls.append(request.url)
        return httpx.Response(
            200,
            json=[
                {
                    "id": index,
                    "tag_name": f"v{version}",
                    "draft": False,
                    "prerelease": False,
                    "body": "Frozen offline fixture",
                    "html_url": f"{REPOSITORY_URL}/releases/tag/v{version}",
                }
                for index, version in enumerate(["0.4.1", "0.4.2"], start=1)
            ],
        )

    with tempfile.TemporaryDirectory(prefix="product-info-smoke-") as directory:
        path = Path(directory) / "releases.json"
        service = ProductInfoService(
            cache_path=path,
            facts=lambda: product_version_facts(current, history),
            client=GitHubProductReleases(transport=httpx.MockTransport(respond)),
        )
        registry = ToolRegistry([GetProductInfoTool(service)])
        local = registry.invoke("get_product_info", {"operation": "versions"})
        assert not calls and json.loads(local.text)["previous"]["version"] == "0.4.1"
        changes = registry.invoke("get_product_info", {"operation": "changes"})
        assert not changes.is_error
        assert json.loads(changes.text)["changelog"]["status"] == "complete"
        assert len(calls) == 1
        restored = ProductInfoService(
            cache_path=path,
            facts=lambda: product_version_facts(current, history),
            client=GitHubProductReleases(transport=httpx.MockTransport(respond)),
        )
        assert restored.query("changes")["changelog"]["source"] == "cache"
        assert len(calls) == 1
    return {"local_versions": True, "bounded_release_query": True, "cache_restored": True}
