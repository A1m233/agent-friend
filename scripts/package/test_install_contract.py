from __future__ import annotations

import hashlib
import json
import subprocess
import sys
from pathlib import Path

import pytest

PACKAGE_DIR = Path(__file__).resolve().parent
if str(PACKAGE_DIR) not in sys.path:
    sys.path.insert(0, str(PACKAGE_DIR))

from install_contract import (  # noqa: E402
    DOWNGRADE_BLOCKED_ZH_CN,
    INSTALLER_SMOKE_PROFILE,
    INSTALLER_VERIFICATION_REQUIRED_FILES,
    PRODUCTION_PROFILE,
    WINDOWS_INSTALLER_MANUFACTURER,
    ActiveInstallReceipt,
    InstalledVersionState,
    InstallerVerificationInputs,
    InstallRootTransition,
    PackageVerificationLevel,
    PayloadFile,
    PayloadManifest,
    build_identity,
    build_installer_verification_inputs,
    canonical_json_bytes,
    capability_for_path,
    changed_repository_paths,
    classify_install_root_transition,
    classify_installed_version,
    classify_installer_impact,
    payload_install_relative_path,
    read_active_install_receipt,
    read_build_identity,
    resolve_install_profile,
    validate_payload_manifest,
    validate_profile_isolation,
    write_payload_manifest,
)


def _identity(*, profile_id: str = "production"):  # type: ignore[no-untyped-def]
    return build_identity(
        product_version="0.1.7",
        build_id="20260808T000000Z-abcdef123456-deadbeef",
        source={"commit": "a" * 40, "dirty": False, "tree_sha256": "b" * 64},
        local_test=True,
        trusted_beta=False,
        profile=resolve_install_profile(profile_id),
    )


def test_profiles_are_explicit_and_fully_isolated() -> None:
    validate_profile_isolation()
    assert PRODUCTION_PROFILE.profile_id == "production"
    assert WINDOWS_INSTALLER_MANUFACTURER == "agentfriend"
    assert INSTALLER_SMOKE_PROFILE.profile_id == "installer-smoke"
    assert PRODUCTION_PROFILE.instance_domain == "agent-friend-production"
    assert INSTALLER_SMOKE_PROFILE.instance_domain == "agent-friend-installer-smoke"
    assert PRODUCTION_PROFILE.to_json_dict()["keyringService"] == "agent-friend"
    assert (
        INSTALLER_SMOKE_PROFILE.to_json_dict()["keyringService"] == "agent-friend-installer-smoke"
    )


def test_unknown_profile_fails_closed() -> None:
    with pytest.raises(RuntimeError, match="unsupported install profile"):
        resolve_install_profile("custom")


@pytest.mark.parametrize(
    ("installed", "expected"),
    [
        (None, InstalledVersionState.ABSENT),
        ("0.1.6", InstalledVersionState.UPGRADE),
        ("0.1.7", InstalledVersionState.REPAIR),
        ("0.1.8", InstalledVersionState.DOWNGRADE_BLOCKED),
    ],
)
def test_installed_version_state_forbids_downgrades(
    installed: str | None,
    expected: InstalledVersionState,
) -> None:
    assert classify_installed_version(installed, "0.1.7") == expected
    assert DOWNGRADE_BLOCKED_ZH_CN == ("当前已安装的 agent-friend 是更新的版本，此安装包无法继续")


def _active_receipt() -> ActiveInstallReceipt:
    return ActiveInstallReceipt(
        schema_version=1,
        profile_id="production",
        build_identity_sha256="a" * 64,
        build_id="20260808T000000Z-abcdef123456-deadbeef",
        payload_relative_path=("packages/20260808T000000Z-abcdef123456-deadbeef"),
        payload_manifest_sha256="b" * 64,
        activated_at="2026-08-08T00:00:00+00:00",
        transaction_id="transaction-1",
    )


def test_active_install_receipt_round_trips_and_rejects_noncanonical_input(tmp_path: Path) -> None:
    receipt = _active_receipt()
    path = tmp_path / "active-install.json"
    path.write_text(json.dumps(receipt.to_json_dict()), encoding="utf-8")

    assert read_active_install_receipt(path) == receipt

    value = receipt.to_json_dict()
    value["unexpected"] = True
    path.write_text(json.dumps(value), encoding="utf-8")
    with pytest.raises(RuntimeError, match="not canonical"):
        read_active_install_receipt(path)


@pytest.mark.parametrize("status", [None, "first_install", "known", "unknown", "unsupported"])
def test_installed_receipt_with_optional_version_history(
    tmp_path: Path, status: str | None
) -> None:
    receipt = _active_receipt()
    history = None
    if status is not None:
        previous = _identity().to_json_dict() if status == "known" else None
        if previous is not None:
            previous["buildId"] = "previous-build"
        history = {
            "schemaVersion": 1,
            "buildId": receipt.build_id,
            "profileId": receipt.profile_id,
            "currentVersion": "0.1.8",
            "status": status,
            "previous": previous,
        }
    path = tmp_path / "active-install.json"
    path.write_text(
        json.dumps({**receipt.to_json_dict(), "versionHistory": history}), encoding="utf-8"
    )
    assert read_active_install_receipt(path) == receipt


@pytest.mark.parametrize(
    "invalid",
    [
        {"unexpected": True},
        {"schemaVersion": True},
        {"schemaVersion": 1.0},
        {"payloadManifestSha256": "invalid"},
    ],
)
def test_history_cannot_relax_install_identity(invalid: dict[str, object]) -> None:
    receipt = _active_receipt()
    value = {**receipt.to_json_dict(), "versionHistory": {"buildId": "different-build"}}
    with pytest.raises(RuntimeError):
        ActiveInstallReceipt.from_json_dict({**value, **invalid})


def test_history_does_not_select_or_supply_the_build_id() -> None:
    receipt = _active_receipt()
    value = {**receipt.to_json_dict(), "versionHistory": {"buildId": "different-build"}}
    assert ActiveInstallReceipt.from_json_dict(value) == receipt
    del value["buildId"]
    with pytest.raises(RuntimeError, match="invalid active install receipt"):
        ActiveInstallReceipt.from_json_dict(value)


def test_install_root_transition_requires_explicit_move_intent() -> None:
    assert (
        classify_install_root_transition(None, r"C:\Apps\agent-friend", move_intent=False)
        == InstallRootTransition.NEW_INSTALL
    )
    assert (
        classify_install_root_transition(
            "C:\\Apps\\agent-friend\\",
            r"c:/apps/agent-friend",
            move_intent=False,
        )
        == InstallRootTransition.IN_PLACE
    )
    with pytest.raises(RuntimeError, match="explicit_move"):
        classify_install_root_transition(
            r"D:\agent-friend",
            r"C:\Apps\agent-friend",
            move_intent=False,
        )
    assert (
        classify_install_root_transition(
            r"D:\agent-friend",
            r"C:\Apps\agent-friend",
            move_intent=True,
        )
        == InstallRootTransition.EXPLICIT_MOVE
    )


def test_build_identity_is_canonical_and_bound_to_profile() -> None:
    identity = _identity(profile_id="installer-smoke")
    payload = json.loads(canonical_json_bytes(identity.to_json_dict()))
    assert payload["profileId"] == "installer-smoke"
    assert payload["buildMode"] == "local-test"
    assert payload["sourceCommit"] == "a" * 40
    assert payload["sourceTreeSha256"] == "b" * 64


def test_build_identity_round_trips_from_disk(tmp_path: Path) -> None:
    identity = _identity(profile_id="installer-smoke")
    path = tmp_path / "build-identity.json"
    path.write_bytes(canonical_json_bytes(identity.to_json_dict()))

    assert read_build_identity(path) == identity


def test_payload_manifest_hashes_every_file_and_verifies_tamper(tmp_path: Path) -> None:
    runtime = tmp_path / "runtime" / "python"
    runtime.mkdir(parents=True)
    executable = runtime / "agent-friend-runtime.exe"
    executable.write_bytes(b"runtime")
    model = tmp_path / "runtime" / "models" / "model.onnx"
    model.parent.mkdir(parents=True)
    model.write_bytes(b"model")

    manifest = write_payload_manifest(tmp_path, _identity())

    assert [item.path for item in manifest.files] == [
        "build-identity.json",
        "runtime/models/model.onnx",
        "runtime/python/agent-friend-runtime.exe",
    ]
    validate_payload_manifest(tmp_path, manifest)

    executable.write_bytes(b"runtimf")
    with pytest.raises(RuntimeError, match="hash mismatch"):
        validate_payload_manifest(tmp_path, manifest)


def test_payload_manifest_rejects_case_folded_duplicates(tmp_path: Path) -> None:
    path = tmp_path / "A.txt"
    path.write_text("a", encoding="utf-8")
    digest = hashlib.sha256(b"a").hexdigest()
    manifest = PayloadManifest(
        schema_version=1,
        build_identity_sha256="0" * 64,
        profile_id="production",
        files=(
            PayloadFile(path="A.txt", size=1, sha256=digest, capability="support"),
            PayloadFile(path="a.txt", size=1, sha256=digest, capability="support"),
        ),
    )

    with pytest.raises(RuntimeError, match="duplicate path"):
        validate_payload_manifest(tmp_path, manifest)


def test_payload_relative_path_is_build_scoped() -> None:
    assert payload_install_relative_path("build-123") == "packages/build-123"
    with pytest.raises(RuntimeError, match="invalid build id"):
        payload_install_relative_path("../escape")


def _verification_repository(tmp_path: Path) -> set[str]:
    tmp_path.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "--quiet"], cwd=tmp_path, check=True)
    subprocess.run(
        ["git", "config", "core.autocrlf", "true"],
        cwd=tmp_path,
        check=True,
    )
    paths = set(INSTALLER_VERIFICATION_REQUIRED_FILES)
    for relative in paths:
        path = tmp_path / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(relative, encoding="utf-8")
    return paths


def test_package_impact_separates_package_trigger_from_verification_level() -> None:
    impact = classify_installer_impact(
        {
            "docs/requirements/077/example/progress.md",
            ".cursor/rules/example.mdc",
            "AGENTS.md",
            "scripts/package/test_package.py",
            "scripts/README.md",
        }
    )
    assert impact["classification"] == "standard"
    assert impact["minimumVerificationLevel"] == "standard"
    assert impact["packageRequired"] is False
    assert impact["installerSensitivePaths"] == []

    unknown = classify_installer_impact({"new_product_area/feature.py"})
    assert unknown["classification"] == "standard"
    assert unknown["packageRequired"] is False

    diagnostics = classify_installer_impact(
        {"frontend/src-tauri/src/webview_diagnostics/windows_display_power.rs"}
    )
    assert diagnostics["minimumVerificationLevel"] == "standard"
    assert diagnostics["packageRequired"] is False

    frozen = classify_installer_impact(
        {
            "agent/pyproject.toml",
            "agent/src/agent/prompts/default.txt",
            "agent/src/agent/session_context.py",
        }
    )
    assert frozen["minimumVerificationLevel"] == "package-sensitive"
    assert frozen["packageRequired"] is True
    assert frozen["packageSensitivePaths"] == [
        "agent/pyproject.toml",
        "agent/src/agent/prompts/default.txt",
    ]
    assert frozen["standardPaths"] == ["agent/src/agent/session_context.py"]

    builtin_skill_content = classify_installer_impact(
        {
            "agent/src/agent/skills/builtin_assets/agent-friend-guide/references/settings-reference.md",
            "agent/src/agent/skills/builtin_assets/manifest.json",
        }
    )
    assert builtin_skill_content["minimumVerificationLevel"] == "standard"
    assert builtin_skill_content["packageRequired"] is False
    assert builtin_skill_content["packageSensitivePaths"] == []

    builtin_skill_binary = classify_installer_impact(
        {"agent/src/agent/skills/builtin_assets/example/assets/model.bin"}
    )
    assert builtin_skill_binary["minimumVerificationLevel"] == "package-sensitive"
    assert builtin_skill_binary["packageRequired"] is True

    installer = classify_installer_impact(
        {"scripts/package/windows/nsis-hooks.nsh", "frontend/src/app.tsx"}
    )
    assert installer["minimumVerificationLevel"] == PackageVerificationLevel.FULL_MATRIX
    assert installer["packageRequired"] is True
    assert installer["fullMatrixPaths"] == ["scripts/package/windows/nsis-hooks.nsh"]


def test_desktop_install_handoff_and_result_checks_require_the_upgrade_matrix() -> None:
    paths = {
        f"frontend/src-tauri/src/app_updates/{path}"
        for path in (
            "install.rs",
            "mod.rs",
            "handoff.rs",
            "handoff/worker.rs",
            "handoff/identity.rs",
        )
    }
    impact = classify_installer_impact(paths | {"frontend/src-tauri/src/app_updates/download.rs"})
    assert impact["fullMatrixPaths"] == sorted(paths)
    assert impact["minimumVerificationLevel"] == PackageVerificationLevel.FULL_MATRIX


def test_changed_paths_include_committed_staged_deleted_and_untracked(tmp_path: Path) -> None:
    def git(*args: str) -> None:
        subprocess.run(["git", *args], cwd=tmp_path, check=True, capture_output=True)

    git("init", "-b", "main")
    git("config", "user.name", "Fixture")
    git("config", "user.email", "fixture@example.invalid")
    (tmp_path / "旧 file").touch()
    git("add", ".")
    git("commit", "-m", "base")
    git("switch", "-c", "fixture")
    git("mv", "旧 file", "renamed")
    git("commit", "-m", "rename")
    (tmp_path / "staged").touch()
    git("add", "staged")
    (tmp_path / "untracked").touch()
    assert changed_repository_paths(tmp_path, "main") == {
        "旧 file",
        "renamed",
        "staged",
        "untracked",
    }


def test_development_launch_policy_and_installed_supervision_have_distinct_gates() -> None:
    directory = "frontend/src-tauri/src/runtime_services/"
    source = directory + "source.rs"
    supervisor = directory + "supervisor.rs"
    assert classify_installer_impact({source})["packageRequired"] is False
    mixed = classify_installer_impact({source, supervisor})
    assert mixed["fullMatrixPaths"] == [supervisor]
    assert mixed["packageRequired"] is True


def test_installer_verification_fingerprint_ignores_docs_but_binds_code_and_environment(
    tmp_path: Path,
) -> None:
    paths = _verification_repository(tmp_path)
    docs = tmp_path / "docs" / "requirements" / "077" / "progress.md"
    docs.parent.mkdir(parents=True)
    docs.write_text("before", encoding="utf-8")
    paths.add("docs/requirements/077/progress.md")
    environment = {"rustc": "rustc 1", "pnpm": "10"}

    baseline = build_installer_verification_inputs(
        tmp_path,
        repository_paths=paths,
        build_environment=environment,
    )
    docs.write_text("after", encoding="utf-8")
    docs_only = build_installer_verification_inputs(
        tmp_path,
        repository_paths=paths,
        build_environment=environment,
    )
    assert docs_only == baseline

    code = tmp_path / "scripts" / "package" / "run.py"
    code.write_text("changed", encoding="utf-8")
    code_changed = build_installer_verification_inputs(
        tmp_path,
        repository_paths=paths,
        build_environment=environment,
    )
    assert code_changed.package_input_sha256 != baseline.package_input_sha256

    environment_changed = build_installer_verification_inputs(
        tmp_path,
        repository_paths=paths,
        build_environment={"rustc": "rustc 2", "pnpm": "10"},
    )
    assert environment_changed.package_input_sha256 != code_changed.package_input_sha256


def test_installer_verification_fingerprint_ignores_dev_runtime_operations(
    tmp_path: Path,
) -> None:
    paths = _verification_repository(tmp_path)
    runtime_guard = tmp_path / "scripts" / "dev" / "runtime_guard.py"
    runtime_guard.parent.mkdir(parents=True)
    runtime_guard.write_text("before", encoding="utf-8")
    paths.add("scripts/dev/runtime_guard.py")
    environment = {"rustc": "rustc 1", "pnpm": "10"}

    baseline = build_installer_verification_inputs(
        tmp_path,
        repository_paths=paths,
        build_environment=environment,
    )
    runtime_guard.write_text("after", encoding="utf-8")
    dev_operation_changed = build_installer_verification_inputs(
        tmp_path,
        repository_paths=paths,
        build_environment=environment,
    )

    assert dev_operation_changed == baseline
    impact = classify_installer_impact({"scripts/dev/runtime_guard.py"})
    assert impact["packageRequired"] is False
    assert impact["verificationExcludedPaths"] == ["scripts/dev/runtime_guard.py"]


def test_script_only_changes_do_not_rebuild_the_installer(tmp_path: Path) -> None:
    paths = _verification_repository(tmp_path)
    probe = "scripts/command-runtime/workspace_probe/workflow.py"
    shell = "scripts/package/run.sh"
    powershell = "scripts/command-runtime/run.ps1"
    paths.update({probe, shell, powershell})
    (tmp_path / probe).parent.mkdir(parents=True)
    (tmp_path / probe).write_text("probe", encoding="utf-8")
    (tmp_path / shell).write_bytes(b"#!/usr/bin/env bash\nset -euo pipefail\n\nexec run\n")
    (tmp_path / powershell).write_bytes(b'$ErrorActionPreference = "Stop"\n& runner\n')

    def inputs() -> InstallerVerificationInputs:
        return build_installer_verification_inputs(
            tmp_path, repository_paths=paths, build_environment={"python": "3.12"}
        )

    baseline = inputs()
    profile = "scripts/startup-profile/first_chat.py"
    paths.add(profile)
    (tmp_path / profile).parent.mkdir(parents=True)
    (tmp_path / profile).write_text("new external measurement", encoding="utf-8")
    (tmp_path / probe).write_text("revised external probe", encoding="utf-8")
    (tmp_path / shell).write_bytes(b"#!/usr/bin/env bash\nset -euo pipefail\n\n# usage\nexec run\n")
    (tmp_path / powershell).write_bytes(b'$ErrorActionPreference = "Stop"\n# usage\n& runner\n')
    assert inputs() == baseline
    driver = tmp_path / "scripts/package/installer_smoke.py"
    driver.write_text("timeout = 600", encoding="utf-8")
    updated = inputs()
    assert updated.verification_protocol_sha256 != baseline.verification_protocol_sha256
    assert updated.same_package_as(baseline)
    assert InstallerVerificationInputs.from_json_dict(updated.to_json_dict()) == updated
    for bad in (None, "", "a" * 63):
        invalid = updated.to_json_dict()
        invalid["verificationProtocolSha256"] = bad
        with pytest.raises(RuntimeError, match="protocol SHA-256"):
            InstallerVerificationInputs.from_json_dict(invalid)
    (tmp_path / shell).write_bytes(b"#!/usr/bin/env bash\nset -euo pipefail\nexec changed\n")
    assert not inputs().same_package_as(updated)
    driver.unlink()
    with pytest.raises(RuntimeError, match="required installer verification input is missing"):
        inputs()


def test_installer_verification_fingerprint_normalizes_utf8_checkout_line_endings(
    tmp_path: Path,
) -> None:
    lf_root = tmp_path / "lf-worktree"
    crlf_root = tmp_path / "crlf-worktree"
    lf_paths = _verification_repository(lf_root)
    crlf_paths = _verification_repository(crlf_root)
    lf_code = lf_root / "scripts" / "package" / "run.py"
    crlf_code = crlf_root / "scripts" / "package" / "run.py"
    environment = {"rustc": "rustc 1", "pnpm": "10"}

    lf_code.write_bytes(b"first\nsecond\n")
    crlf_code.write_bytes(b"first\r\nsecond\r\n")
    lf = build_installer_verification_inputs(
        lf_root,
        repository_paths=lf_paths,
        build_environment=environment,
    )
    crlf = build_installer_verification_inputs(
        crlf_root,
        repository_paths=crlf_paths,
        build_environment=environment,
    )
    assert crlf == lf

    crlf_code.write_bytes(b"first\r\nchanged\r\n")
    changed = build_installer_verification_inputs(
        crlf_root,
        repository_paths=crlf_paths,
        build_environment=environment,
    )
    assert changed.package_input_sha256 != lf.package_input_sha256


def test_installer_verification_fingerprint_keeps_binary_line_endings_exact(
    tmp_path: Path,
) -> None:
    paths = _verification_repository(tmp_path)
    code = tmp_path / "scripts" / "package" / "run.py"
    environment = {"rustc": "rustc 1", "pnpm": "10"}

    code.write_bytes(b"\x00first\r\nsecond")
    crlf = build_installer_verification_inputs(
        tmp_path,
        repository_paths=paths,
        build_environment=environment,
    )
    code.write_bytes(b"\x00first\nsecond")
    lf = build_installer_verification_inputs(
        tmp_path,
        repository_paths=paths,
        build_environment=environment,
    )
    assert lf.package_input_sha256 != crlf.package_input_sha256


def test_managed_python_payload_has_dedicated_install_capability() -> None:
    assert (
        capability_for_path("runtime/execution-environments/python/base/python.exe")
        == "runtime-managed-execution-python"
    )
    assert (
        capability_for_path("runtime/execution-environments/python/bin/uv.exe")
        == "runtime-managed-execution-python"
    )
