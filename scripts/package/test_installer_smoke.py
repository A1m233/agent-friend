from __future__ import annotations

import json
import subprocess
from contextlib import nullcontext
from dataclasses import replace
from pathlib import Path

import installer_smoke
import pytest
from install_contract import (
    INSTALLER_SMOKE_PROFILE,
    INSTALLER_VERIFICATION_SCHEMA_VERSION,
    INSTALLER_VERIFICATION_SCOPE,
    InstallerVerificationInputs,
    build_identity,
    write_payload_manifest,
)
from installer_smoke import (
    REQUIRED_SCENARIOS,
    verify_smoke_report,
    verify_smoke_report_for_reuse,
)


def _inputs(*, sha256: str = "a" * 64, protocol: str = "f" * 64) -> InstallerVerificationInputs:
    return InstallerVerificationInputs(
        schema_version=INSTALLER_VERIFICATION_SCHEMA_VERSION,
        scope=INSTALLER_VERIFICATION_SCOPE,
        package_input_sha256=sha256,
        verification_protocol_sha256=protocol,
        file_count=10,
        build_environment=(("rustc", "rustc 1"),),
    )


def _roots(tmp_path: Path) -> installer_smoke.PackageRoots:
    return installer_smoke.PackageRoots(
        repo_root=tmp_path / "repo",
        state_root=tmp_path / "state",
        cache_dir=tmp_path / "state" / "cache",
        work_root=tmp_path / "state" / "work",
        releases_root=tmp_path / "releases",
        repo_id="repo",
        worktree_id="worktree",
    )


def _manifest(installer: Path, inputs: InstallerVerificationInputs) -> None:
    manifest = {
        "schema_version": 2,
        "product": "agent-friend-installer-smoke",
        "profile_id": "installer-smoke",
        "version": "1.2.3",
        "platform": "windows-x64",
        "build_mode": "local-test",
        "distribution": "ordinary",
        "publishable": False,
        "sensitive": False,
        "created_at": "2026-01-01T00:00:00+00:00",
        "build_id": "candidate-build",
        "source": {},
        "toolchain": {},
        "installer": {
            "name": installer.name,
            "size": installer.stat().st_size,
            "sha256": installer_smoke.sha256(installer),
        },
        "installer_verification": inputs.to_json_dict(),
    }
    (installer.parent / "release.json").write_text(json.dumps(manifest), encoding="utf-8")


def _report(path: Path, installer: Path, *, failed: str | None = None) -> None:
    _manifest(installer, _inputs())
    scenarios = [
        {
            "name": name,
            "result": "failed" if name == failed else "passed",
            "details": {},
        }
        for name in sorted(REQUIRED_SCENARIOS)
    ]
    path.write_text(
        json.dumps(
            {
                "schemaVersion": installer_smoke.SMOKE_REPORT_SCHEMA,
                "kind": "installer-smoke",
                "profileId": "installer-smoke",
                "verificationInputs": _inputs().to_json_dict(),
                "productionCollisionPreflight": "passed",
                "candidate": {
                    "buildId": "candidate-build",
                    "version": "1.2.3",
                    "buildVerificationProtocolSha256": _inputs().verification_protocol_sha256,
                    "installerRelative": "candidate/candidate.exe",
                    "installerSha256": installer_smoke.sha256(installer),
                },
                "scenarios": scenarios,
            }
        ),
        encoding="utf-8",
    )


def test_verify_smoke_report_binds_build_id_hash_and_required_scenarios(
    tmp_path: Path,
) -> None:
    installer = tmp_path / "candidate.exe"
    installer.write_bytes(b"candidate")
    report = tmp_path / "report.json"
    _report(report, installer)

    verified = verify_smoke_report(
        report,
        candidate_build_id="candidate-build",
        candidate_installer=installer,
        expected_verification_inputs=_inputs(),
    )

    assert verified["productionCollisionPreflight"] == "passed"


def test_verify_smoke_report_rejects_failed_or_stale_evidence(tmp_path: Path) -> None:
    installer = tmp_path / "candidate.exe"
    installer.write_bytes(b"candidate")
    report = tmp_path / "report.json"
    _report(report, installer, failed="running_shell_upgrade")

    with pytest.raises(RuntimeError, match="not passing"):
        verify_smoke_report(
            report,
            candidate_build_id="candidate-build",
            candidate_installer=installer,
            expected_verification_inputs=_inputs(),
        )

    installer.write_bytes(b"tampering")
    with pytest.raises(RuntimeError, match="sha256 mismatch"):
        verify_smoke_report(
            report,
            candidate_build_id="candidate-build",
            candidate_installer=installer,
            expected_verification_inputs=_inputs(),
        )

    installer.write_bytes(b"candidate")
    with pytest.raises(RuntimeError, match="fingerprint does not match"):
        verify_smoke_report(
            report,
            candidate_build_id="candidate-build",
            candidate_installer=installer,
            expected_verification_inputs=_inputs(sha256="b" * 64),
        )


def test_installer_timeout_fails_scenario_and_blocks_verification(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    installer = tmp_path / "private-fixture.exe"
    installer.write_bytes(b"candidate")
    report = tmp_path / "report.json"
    _report(report, installer)

    def expire(command, *, timeout, **kwargs):
        assert timeout == 600
        raise subprocess.TimeoutExpired(command, timeout)

    monkeypatch.setattr(subprocess, "run", expire)
    name = "running_shell_upgrade"
    outcome = installer_smoke._scenario(name, lambda: installer_smoke._run_installer(installer))
    assert outcome["result"] == "failed"
    assert outcome["failureReason"].startswith("TimeoutExpired:")
    progress = capsys.readouterr().out
    assert f"{name} started" in progress and f"{name} failed" in progress
    assert installer.name not in progress

    value = json.loads(report.read_text(encoding="utf-8"))
    value["scenarios"] = [outcome if item["name"] == name else item for item in value["scenarios"]]
    report.write_text(json.dumps(value), encoding="utf-8")
    with pytest.raises(RuntimeError, match=r"not passing.*running_shell_upgrade"):
        verify_smoke_report(
            report,
            candidate_build_id="candidate-build",
            candidate_installer=installer,
            expected_verification_inputs=_inputs(),
        )


def test_run_smoke_cleans_isolated_state_on_keyboard_interrupt(tmp_path, monkeypatch) -> None:
    cleaned: list[bool] = []
    monkeypatch.setattr(installer_smoke, "verify_smoke_environment", lambda: None)
    monkeypatch.setattr(installer_smoke, "_windows_paths", lambda: {"local": tmp_path})
    monkeypatch.setattr(installer_smoke, "smoke_storage", lambda *a, **kw: nullcontext())
    monkeypatch.setattr(
        installer_smoke,
        "_resolve_build_report",
        lambda *_args, **_kw: (
            {"candidate": {"buildId": "candidate"}},
            tmp_path,
            tmp_path,
            tmp_path,
        ),
    )
    monkeypatch.setattr(
        installer_smoke,
        "_exercise_installation",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(KeyboardInterrupt()),
    )
    monkeypatch.setattr(installer_smoke, "cleanup_smoke_state", lambda: cleaned.append(True))

    with pytest.raises(KeyboardInterrupt):
        installer_smoke.run_smoke(
            _roots(tmp_path),
            build_report_path=Path("unused.json"),
            installed_smoke=None,
            expected_verification_inputs=_inputs(),
        )

    assert cleaned == [True]


def test_reuse_requires_explicit_report_path_and_matching_candidate_manifest(
    tmp_path: Path,
) -> None:
    roots = _roots(tmp_path)
    installer = roots.releases_root / "candidate" / "candidate.exe"
    installer.parent.mkdir(parents=True)
    installer.write_bytes(b"candidate")
    report = tmp_path / "report.json"
    _report(report, installer)
    value = json.loads(report.read_text(encoding="utf-8"))

    verified = verify_smoke_report_for_reuse(
        report,
        roots=roots,
        expected_verification_inputs=_inputs(),
    )

    assert verified["candidate"]["buildId"] == "candidate-build"

    with pytest.raises(RuntimeError, match="candidate installer package input fingerprint"):
        verify_smoke_report_for_reuse(
            report,
            roots=roots,
            expected_verification_inputs=_inputs(sha256="b" * 64),
        )
    value["candidate"]["version"] = "2.0.0"
    report.write_text(json.dumps(value), encoding="utf-8")
    with pytest.raises(RuntimeError, match="candidate version mismatch"):
        verify_smoke_report_for_reuse(report, roots=roots, expected_verification_inputs=_inputs())
    value["candidate"]["version"] = "1.2.3"
    value["candidate"]["buildId"] = "unrelated-build"
    report.write_text(json.dumps(value), encoding="utf-8")
    with pytest.raises(RuntimeError, match="candidate build id mismatch"):
        verify_smoke_report_for_reuse(
            report,
            roots=roots,
            expected_verification_inputs=_inputs(),
        )


def test_protocol_change_remeasures_retained_candidate_without_rebinding_old_reports(
    tmp_path: Path, monkeypatch
) -> None:
    roots = _roots(tmp_path)
    installer = roots.releases_root / "candidate" / "candidate.exe"
    installer.parent.mkdir(parents=True)
    installer.write_bytes(b"candidate")
    original, current = _inputs(), _inputs(protocol="e" * 64)
    _manifest(installer, original)
    build = installer_smoke.create_build_paths(roots, build_id="candidate-build")
    build.runtime_stage.mkdir(parents=True)
    (build.payload_stage / "runtime").mkdir(parents=True)
    runtime = build.payload_stage / "runtime" / "fixture.exe"
    runtime.write_bytes(b"fixture")
    identity = build_identity(
        product_version="1.2.3",
        build_id=build.build_id,
        source={"commit": "a" * 40, "dirty": False, "tree_sha256": "b" * 64},
        local_test=True,
        trusted_beta=False,
        profile=INSTALLER_SMOKE_PROFILE,
    )
    write_payload_manifest(build.payload_stage, identity)
    (build.build_dir / "smoke-baseline-shell.exe").write_bytes(b"shell")
    build_report = installer_smoke.write_build_report(
        roots,
        project_version="1.2.3",
        baseline_build_id=build.build_id,
        candidate_build_id=build.build_id,
        candidate_installer=installer,
    )
    original_build = build_report.read_bytes()
    monkeypatch.setattr(installer_smoke, "_windows_paths", lambda: {"local": tmp_path})
    monkeypatch.setattr(installer_smoke, "SMOKE_DISK_MARGIN_BYTES", 0)
    monkeypatch.setattr(installer_smoke, "smoke_storage", lambda *a, **kw: nullcontext())
    monkeypatch.setattr(installer_smoke, "cleanup_smoke_state", lambda: None)
    # Exercise the report lifecycle without executing any Windows installer scenario.
    monkeypatch.setattr(
        installer_smoke, "_scenario", lambda name, fn: {"name": name, "result": "passed"}
    )

    def measure(inputs: InstallerVerificationInputs) -> Path:
        return installer_smoke._run_smoke(
            roots,
            build_report_path=build_report,
            installed_smoke=None,
            expected_verification_inputs=inputs,
        )

    first = measure(original)
    old_result = first.read_bytes()
    with pytest.raises(RuntimeError, match="verification protocol fingerprint"):
        verify_smoke_report_for_reuse(first, roots=roots, expected_verification_inputs=current)
    with pytest.raises(RuntimeError, match="verification protocol fingerprint"):
        verify_smoke_report(
            first,
            candidate_build_id=build.build_id,
            candidate_installer=installer,
            expected_verification_inputs=current,
        )

    second = measure(current)
    assert first != second and first.read_bytes() == old_result
    assert build_report.read_bytes() == original_build
    verified = verify_smoke_report_for_reuse(
        second, roots=roots, expected_verification_inputs=current
    )
    assert verified["verificationInputs"] == current.to_json_dict()
    assert (
        verified["candidate"]["buildVerificationProtocolSha256"]
        == original.verification_protocol_sha256
    )
    assert verified["candidate"]["buildId"] == build.build_id

    with pytest.raises(RuntimeError, match="package input fingerprint"):
        measure(_inputs(sha256="b" * 64))
    _manifest(installer, current)
    with pytest.raises(RuntimeError, match="no longer match build report"):
        measure(current)
    with pytest.raises(RuntimeError, match="candidate build protocol fingerprint"):
        verify_smoke_report_for_reuse(second, roots=roots, expected_verification_inputs=current)
    _manifest(installer, original)
    runtime.write_bytes(b"changed")
    with pytest.raises(RuntimeError, match="payload file hash mismatch"):
        measure(current)
    runtime.write_bytes(b"fixture")
    (build.build_dir / "smoke-baseline-shell.exe").unlink()
    with pytest.raises(RuntimeError, match="fixtures are no longer available"):
        measure(current)
    verify_smoke_report_for_reuse(second, roots=roots, expected_verification_inputs=current)


def test_legacy_verification_inputs_only_support_archived_release_evidence(tmp_path: Path) -> None:
    installer = tmp_path / "candidate.exe"
    installer.write_bytes(b"candidate")
    report = tmp_path / "report.json"
    _report(report, installer)
    legacy = replace(
        _inputs(),
        schema_version=1,
        scope="windows-installer-shared-behavior-v1",
        verification_protocol_sha256=None,
    )
    _manifest(installer, legacy)
    value = json.loads(report.read_text(encoding="utf-8"))
    value["verificationInputs"] = legacy.to_json_dict()
    del value["candidate"]["buildVerificationProtocolSha256"]
    report.write_text(json.dumps(value), encoding="utf-8")
    archived = installer_smoke.smoke_evidence(value, legacy)
    assert archived["verificationInputs"] == legacy.to_json_dict()
    with pytest.raises(RuntimeError, match="lacks a separate verification protocol"):
        verify_smoke_report(
            report,
            candidate_build_id="candidate-build",
            candidate_installer=installer,
            expected_verification_inputs=legacy,
        )


def test_smoke_disk_preflight_fails_before_install_mutation(tmp_path: Path) -> None:
    baseline = tmp_path / "baseline"
    candidate = tmp_path / "candidate"
    baseline.mkdir()
    candidate.mkdir()
    (baseline / "runtime.bin").write_bytes(b"b" * 11)
    (candidate / "payload.bin").write_bytes(b"c" * 13)
    installer = tmp_path / "installer.exe"
    installer.write_bytes(b"i" * 17)
    required = 11 + 13 + 17 + installer_smoke.SMOKE_DISK_MARGIN_BYTES

    with pytest.raises(RuntimeError, match="before any install mutation"):
        installer_smoke._smoke_disk_preflight(
            baseline_runtime=baseline,
            candidate_payload=candidate,
            installer=installer,
            available_bytes=required - 1,
        )

    assert installer_smoke._smoke_disk_preflight(
        baseline_runtime=baseline,
        candidate_payload=candidate,
        installer=installer,
        available_bytes=required,
    ) == {"availableBytes": required, "requiredBytes": required}


def test_required_scenarios_cover_first_install_and_preinstall_diagnostics() -> None:
    assert "fresh_install" in REQUIRED_SCENARIOS
    assert "preinstall_launch_failure_diagnostics" in REQUIRED_SCENARIOS
    assert installer_smoke.SMOKE_REPORT_SCHEMA == 4


def test_installer_diagnostics_parser_preserves_repeated_phases_and_equals(
    tmp_path: Path,
) -> None:
    diagnostic = tmp_path / "installer.log"
    diagnostic.write_text(
        "schemaVersion=1\r\n"
        "phase=preinstall\r\n"
        'helperOutput={"error":"path=a"}\r\n'
        "phase=rollback\r\n",
        encoding="utf-16",
    )

    parsed = installer_smoke._read_installer_diagnostics(diagnostic)

    assert parsed["phase"] == ["preinstall", "rollback"]
    assert parsed["helperOutput"] == ['{"error":"path=a"}']


def test_environment_failure_never_enters_install_or_cleanup(monkeypatch) -> None:
    def blocked():
        raise RuntimeError("filesystem redirection")

    def unexpected(*args, **kwargs):
        pytest.fail("must not install or clean existing smoke state")

    monkeypatch.setattr(installer_smoke, "verify_smoke_environment", blocked)
    monkeypatch.setattr(installer_smoke, "_run_smoke", unexpected)
    monkeypatch.setattr(installer_smoke, "cleanup_smoke_state", unexpected)
    with pytest.raises(RuntimeError, match="filesystem redirection"):
        installer_smoke.run_smoke(
            object(),
            build_report_path=Path("unused"),
            installed_smoke=None,
            expected_verification_inputs=_inputs(),
        )


def test_shell_locations_do_not_follow_appdata_overrides(monkeypatch, tmp_path: Path) -> None:
    folders = {key: tmp_path / key for key in ("local", "roaming", "programs", "desktop")}
    monkeypatch.setattr(installer_smoke, "shell_paths", lambda: folders)
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "wrong-local"))
    monkeypatch.setenv("APPDATA", str(tmp_path / "wrong-roaming"))
    actual = installer_smoke._windows_paths()
    assert actual["install"].parent == folders["local"]
    assert actual["programs"] == folders["programs"]
    assert actual["desktop"] == folders["desktop"]
    # The failure fixture must exceed the shell's root-path limit itself;
    # resource extraction now supports long nested payload paths.
    assert len(str(actual["long_move_install"])) > 260
    assert len(actual["long_move_parent"].name) < 255
