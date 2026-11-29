import json
from typing import Any

import pytest
from runtime_config.build_identity import BUILD_IDENTITY_ENV
from runtime_config.product_info import (
    VERSION_HISTORY_ENV,
    product_version_facts,
    runtime_product_info,
)


def identity(version: str = "0.4.2", build: str = "current") -> dict[str, Any]:
    return {
        "schemaVersion": 1,
        "productVersion": version,
        "buildId": build,
        "sourceCommit": "a" * 40,
        "profileId": "production",
        "distribution": "ordinary",
        "buildMode": "formal",
        "dirty": False,
    }


def history() -> dict[str, Any]:
    return {
        "schemaVersion": 1,
        "currentVersion": "0.4.2",
        "buildId": "current",
        "profileId": "production",
        "status": "known",
        "previous": identity("0.4.0", "old"),
    }


def test_runtime_facts_are_explicit_and_do_not_infer_previous_version(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(BUILD_IDENTITY_ENV, json.dumps(identity()))
    monkeypatch.delenv(VERSION_HISTORY_ENV, raising=False)
    assert runtime_product_info()["history_status"] == "unknown"
    monkeypatch.setenv(VERSION_HISTORY_ENV, json.dumps(history()))
    assert runtime_product_info()["previous"]["version"] == "0.4.0"


@pytest.mark.parametrize(
    "key,value",
    [
        ("schemaVersion", 2),
        ("buildId", "other"),
        ("profileId", "installer-smoke"),
        ("currentVersion", "0.4.3"),
        ("status", {}),
        ("previous", None),
    ],
)
def test_invalid_history_does_not_lose_current_identity(key: str, value: Any) -> None:
    record = history()
    record[key] = value
    facts = product_version_facts(identity(), record)
    assert facts["current"]["version"] == "0.4.2"
    assert facts["previous"] is None
    assert facts["history_status"] == "unknown"


@pytest.mark.parametrize("version", ["0.4.2", "0.4.3", "0.04.1", "0.4.1-beta.1"])
def test_history_rejects_non_older_or_unsupported_versions(version: str) -> None:
    record = history()
    record["previous"]["productVersion"] = version
    assert product_version_facts(identity(), record)["history_status"] == "unknown"


def test_first_install_is_explicit_and_development_has_no_installed_identity(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    record = {**history(), "status": "first_install", "previous": None}
    assert product_version_facts(identity(), record)["history_status"] == "first_install"
    monkeypatch.delenv(BUILD_IDENTITY_ENV, raising=False)
    monkeypatch.setenv(VERSION_HISTORY_ENV, json.dumps(history()))
    assert runtime_product_info() == {
        "runtime": "development",
        "current": None,
        "previous": None,
        "history_status": "unsupported",
    }


def test_corrupt_history_and_identity_fail_soft(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(BUILD_IDENTITY_ENV, json.dumps(identity()))
    monkeypatch.setenv(VERSION_HISTORY_ENV, "not json")
    assert runtime_product_info()["current"]["build_id"] == "current"
    monkeypatch.setenv(BUILD_IDENTITY_ENV, "not json")
    assert runtime_product_info()["runtime"] == "packaged"
    assert runtime_product_info()["current"] is None
