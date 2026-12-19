"""Exercise placement and resume without compiling or using live package storage."""

from __future__ import annotations

import json
import subprocess
from dataclasses import replace

import dispatch
import installer_smoke
import paths
import pytest
import storage_governance as governance
import windows_host
import workspace_gc
from build_storage import Storage
from build_storage.files import GIB, MARKER
from install_contract import build_identity, resolve_install_profile, write_canonical_json


@pytest.fixture
def setup(tmp_path, monkeypatch):
    import build_storage

    repo = tmp_path / "repo"
    subprocess.run(["git", "init", str(repo)], check=True, capture_output=True)
    storage = Storage(repo, control=tmp_path / "control")
    second = tmp_path / "second"
    storage.configure({"fallbackRoots": [str(second)]})
    monkeypatch.setattr(paths, "control_root", lambda: storage.control)
    monkeypatch.setattr(governance, "Storage", lambda _: storage)
    monkeypatch.setattr(build_storage, "Storage", lambda _: storage)
    roots = paths.resolve_package_roots(
        repo, home=tmp_path / "home", local_appdata=tmp_path / "local", environ={}
    )
    volumes = {"first": 44 * GIB, "second": 68 * GIB}

    def capacity(path):
        name = "second" if path.is_relative_to(second) else "first"
        return name, volumes[name]

    monkeypatch.setattr("build_storage.policy.volume", capacity)
    monkeypatch.setattr("build_storage.store.volume", capacity)
    return roots, roots.at_state(second / "package"), storage, volumes


def _fixture(storage, roots, build_id, *, smoke=True):
    build = paths.create_build_paths(roots, build_id=build_id)
    identity = build_identity(
        product_version="1.0.0",
        build_id=build_id,
        source={"commit": "a" * 40, "dirty": False, "tree_sha256": "b" * 64},
        local_test=True,
        trusted_beta=False,
        profile=resolve_install_profile("installer-smoke" if smoke else "production"),
    )
    with storage.use(build.build_dir, "package-build", retain=True):
        write_canonical_json(
            build.generated_config_dir / "build-identity.json", identity.to_json_dict()
        )
    return build


def test_fallback_preserves_fixed_writes_and_reaches_dispatch(setup, monkeypatch):
    first, second, storage, _ = setup
    plan = governance.package_plan(first)
    assert plan["allowed"] and not first.work_root.exists()
    assert plan["paths"]["state"] == str(second.state_root)
    assert [item["allowed"] for item in plan["storage"]["locations"]] == [False, True]
    assert {v["volumeId"]: v["requiredBytes"] for v in plan["space"]["volumes"]} == {
        "first": 8 * GIB,
        "second": 40 * GIB,
    }
    monkeypatch.setattr(dispatch, "resolve_package_roots", lambda *_a, **_kw: first)
    argv = dispatch._select_build_roots(["all", "--trusted-beta"])
    assert argv[-4:] == [
        "--state-dir",
        str(second.state_root),
        "--releases-dir",
        str(first.releases_root),
    ]
    assert storage.config["buildRoot"] is None
    assert not first.work_root.exists() and not second.work_root.exists()


def test_deficit_on_fixed_volume_and_explicit_override(setup):
    first, second, _, volumes = setup
    for pinned in (
        paths.resolve_package_roots(first.repo_root, state_dir=first.state_root),
        paths.resolve_package_roots(
            first.repo_root, environ={paths.STATE_ENV: str(first.state_root)}
        ),
    ):
        assert pinned.state_pinned
        report = governance.package_plan(pinned)
        assert not report["allowed"]
        assert len(report["storage"]["locations"]) == 1
    volumes["first"] = 7 * GIB
    with pytest.raises(RuntimeError, match="blocked after safe cleanup") as exc:
        governance.preflight(first)
    assert first.state_root.name in str(exc.value)
    assert second.state_root.name in str(exc.value)
    assert not second.work_root.exists()


def test_clearing_preferred_volume_avoids_switching(setup, monkeypatch):
    first, _, storage, volumes = setup
    cache = first.work_root / "build-cache"
    with storage.use(cache, "package-cache"):
        (cache / "data").write_bytes(b"old")
    delete = storage.delete

    def recover(record):
        result = delete(record)
        volumes["first"] = 82 * GIB
        return result

    monkeypatch.setattr(storage, "delete", recover)
    report = governance.preflight(first)
    assert report["paths"]["state"] == str(first.state_root)
    assert len(report["storage"]["locations"]) == 1
    assert len(report["storage"]["cleanupResult"]["deleted"]) == 1


def test_unowned_cargo_target_never_gains_new_build_files(setup):
    first, _, _, volumes = setup
    volumes["first"] = 100 * GIB
    legacy = first.work_root / "build-cache" / "cargo-target"
    legacy.mkdir(parents=True)
    (legacy / "keep").write_bytes(b"untouched")
    build = paths.create_build_paths(first, build_id="managed")
    assert build.cargo_target_dir.parent == first.work_root / "build-cache-managed"
    with governance.build_storage(build, purpose="runtime", retain=True):
        assert (build.cargo_target_dir.parent / MARKER).is_file()
    assert list(legacy.parent.iterdir()) == [legacy]
    assert (legacy / "keep").read_bytes() == b"untouched"


def test_package_does_not_accept_a_replaced_target_after_planning(setup):
    first, _, _, volumes = setup
    volumes["first"] = 100 * GIB
    build = paths.create_build_paths(first, build_id="changed")
    build.cargo_target_dir.mkdir(parents=True)
    unexpected = build.cargo_target_dir / "unknown"
    unexpected.write_bytes(b"unrelated")
    with (
        pytest.raises(ValueError, match="explicit adoption"),
        governance.build_storage(build, purpose="runtime", retain=True),
    ):
        pytest.fail("must not continue in an unowned cache")
    assert unexpected.read_bytes() == b"unrelated"
    assert not (build.cargo_target_dir.parent / MARKER).exists()


def test_resume_follows_exact_id_and_rejects_duplicate_or_lost_identity(setup):
    first, second, storage, volumes = setup
    prior = _fixture(storage, second, "runtime-test", smoke=False)
    volumes["first"] = 200 * GIB
    report = governance.preflight(first, purpose="installer", reuse_build_id=prior.build_id)
    assert report["paths"]["state"] == str(second.state_root)
    assert report["paths"]["protectedBuilds"] == [str(prior.build_dir)]
    assert report["storage"]["protected"][0]["reason"] == "current-operation"
    with pytest.raises(RuntimeError, match="another package state root"):
        governance.locate_build(replace(first, state_pinned=True), prior.build_id)
    with pytest.raises(RuntimeError, match="unavailable"):
        governance.locate_build(first, "not-present")
    with pytest.raises(RuntimeError, match="unavailable"):
        governance.locate_build(replace(first, repo_root=first.repo_root / "other"), prior.build_id)
    _fixture(storage, first, prior.build_id, smoke=False)
    with pytest.raises(RuntimeError, match="ambiguous"):
        governance.locate_build(first, prior.build_id)


def test_baseline_and_candidate_keep_independent_roots_for_use_and_cleanup(setup, tmp_path):
    first, second, storage, volumes = setup
    baseline = _fixture(storage, first, "baseline")
    candidate = _fixture(storage, second, "candidate")
    report = tmp_path / "report.json"
    report.write_text(
        json.dumps(
            {
                "kind": "installer-smoke-build",
                "baseline": {"buildId": baseline.build_id},
                "candidate": {"buildId": candidate.build_id},
            }
        ),
        encoding="utf-8",
    )
    resolved = governance.smoke_fixtures(first, report)
    assert resolved == (candidate, baseline)
    with governance.protect_baseline(second, baseline.build_id) as original:
        assert original == first
    volumes["first"] = 2 * GIB
    assignments = {baseline.build_dir, candidate.build_dir}
    with (
        pytest.raises(RuntimeError, match="blocked after safe cleanup"),
        governance.smoke_storage(
            second, install_volume=tmp_path, install_bytes=3 * GIB, fixtures=assignments
        ),
    ):
        pytest.fail("fixed installation volume cannot be redirected")
    assert not storage.inventory()["reservations"]
    assert baseline.build_dir.exists() and candidate.build_dir.exists()
    volumes["first"] = 8 * GIB
    with governance.smoke_storage(
        second, install_volume=tmp_path, install_bytes=3 * GIB, fixtures=assignments
    ):
        assert len(storage.inventory()["reservations"]) == 1
    assert not storage.inventory()["reservations"]
    assert workspace_gc.cleanup_smoke_builds_after_success(*resolved) == ["candidate", "baseline"]
    assert not candidate.build_dir.exists() and not baseline.build_dir.exists()


def test_rejected_matrix_admission_never_touches_isolated_install(setup, tmp_path, monkeypatch):
    first, _, _, volumes = setup
    volumes["first"] = 1
    monkeypatch.setattr(installer_smoke, "verify_smoke_environment", lambda: None)
    monkeypatch.setattr(installer_smoke, "_windows_paths", lambda: {"local": tmp_path})
    monkeypatch.setattr(
        installer_smoke,
        "_resolve_build_report",
        lambda *a, **kw: ({"candidate": {"buildId": "test"}}, tmp_path, tmp_path, tmp_path),
    )

    def unexpected(*args, **kwargs):
        pytest.fail("must not clean or launch an installer on rejected capacity")

    monkeypatch.setattr(installer_smoke, "_exercise_installation", unexpected)
    monkeypatch.setattr(installer_smoke, "cleanup_smoke_state", unexpected)
    with pytest.raises(RuntimeError, match="blocked after safe cleanup"):
        installer_smoke.run_smoke(
            first,
            build_report_path=tmp_path / "build.json",
            installed_smoke=unexpected,
            expected_verification_inputs=None,
        )


def test_relay_does_not_turn_the_default_into_an_override(tmp_path, monkeypatch):
    monkeypatch.setattr(windows_host, "verify_smoke_environment", lambda: None)
    monkeypatch.setattr(windows_host.subprocess, "CREATE_NO_WINDOW", 0, raising=False)
    monkeypatch.setenv(paths.STATE_ENV, "stale-host-path")
    request = tmp_path / "request.json"
    request.write_text(
        json.dumps(
            {
                "token": "test",
                "args": ["all", "--local-test"],
                "state": "automatic",
                "statePinned": False,
                "releases": "fixed",
            }
        ),
        encoding="utf-8",
    )
    observed = {}

    def invoke(*args, **kwargs):
        observed.update(kwargs["env"])
        return 0

    monkeypatch.setattr(windows_host.subprocess, "call", invoke)
    assert windows_host.worker(request) == 0
    assert paths.STATE_ENV not in observed
    assert observed[paths.RELEASES_ENV] == "fixed"
