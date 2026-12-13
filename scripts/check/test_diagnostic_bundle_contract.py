from __future__ import annotations

import fnmatch
import hashlib
import importlib.util
import json
import zipfile
from pathlib import Path
from types import ModuleType

import pytest

ROOT = Path(__file__).resolve().parents[2]
CONTRACT_PATH = ROOT / "frontend" / "src-tauri" / "src" / "diagnostics" / "bundle-contract-v1.json"
INSPECTOR_PATH = (
    ROOT
    / ".cursor"
    / "skills"
    / "inspect-agent-friend-diagnostics"
    / "scripts"
    / "inspect_bundle.py"
)


def _load_inspector() -> ModuleType:
    spec = importlib.util.spec_from_file_location(
        "agent_friend_diagnostic_inspector", INSPECTOR_PATH
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


INSPECTOR = _load_inspector()


def _native_crash_entries(*, include_raw: bool) -> dict[str, object]:
    prefix = "diagnostics/native-crash/"
    content = b"MDMPprivate-memory-DO-NOT-PRINT"
    incident = {
        "schemaVersion": 1,
        "incidentId": "12-123-abc-000001",
        "sessionId": "12-123-abc",
        "processId": 12,
        "processCreatedTicks": 123,
        "kind": "native-exception",
        "exceptionCode": "0xc000001d",
        "exitCode": 3221225501,
        "buildIdentity": {
            "buildId": "old-build-123",
            "sourceCommit": "a" * 40,
            "dirty": True,
            "sourceTreeSha256": "b" * 64,
            "profileId": "production",
        },
        "services": [{"role": "bridge", "order": "shell-first"}],
        "dump": {
            "status": "included" if include_raw else "excluded",
            "archiveEntry": prefix + "dumps/12-123-abc-000001.dmp" if include_raw else None,
            "sizeBytes": len(content),
            "sha256": hashlib.sha256(content).hexdigest(),
        },
        "unknownPrivatePayload": "DO-NOT-PRINT",
    }
    entries: dict[str, object] = {
        prefix + "coverage.json": {
            "schemaVersion": 1,
            "captureStatus": "per-session",
            "rawDumpsRequested": include_raw,
            "incidentCount": 1,
            "rawDumpCount": int(include_raw),
            "sessions": [{"captureStatus": "ready"}],
            "failures": [],
        },
        prefix + "incidents/12-123-abc-000001.json": incident,
    }
    if include_raw:
        entries[prefix + "dumps/12-123-abc-000001.dmp"] = content
    return entries


def _inspect_native_crash(
    path: Path, entries: dict[str, object], *, declared: bool = True, version: int = 1
) -> tuple[dict[str, object], list[str]]:
    with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        for name, value in entries.items():
            archive.writestr(name, value if isinstance(value, bytes) else json.dumps(value))
    manifest = {"capabilities": [f"native-crash-evidence-v{version}"] if declared else []}
    warnings: list[str] = []
    with zipfile.ZipFile(path) as archive:
        summary = INSPECTOR.summarize_native_crash(archive, manifest, warnings)
    return summary, warnings


def test_native_crash_default_inventory_is_content_free_and_keeps_historical_build(
    tmp_path: Path,
) -> None:
    summary, warnings = _inspect_native_crash(
        tmp_path / "native.zip", _native_crash_entries(include_raw=False)
    )
    assert warnings == []
    assert summary["evidence"] == "collected"
    assert summary["rawDumpsRequested"] is False
    assert summary["rawDumpCount"] == 0
    assert summary["dumpStatuses"] == {"excluded": 1}
    assert summary["exceptionCodes"] == {"0xc000001d": 1}
    assert summary["serviceExitOrders"] == {"shell-first": 1}
    assert summary["builds"] == [
        {
            "buildId": "old-build-123",
            "sourceCommit": "a" * 40,
            "dirty": True,
            "sourceTreeSha256": "b" * 64,
            "profileId": "production",
        }
    ]
    assert "DO-NOT-PRINT" not in json.dumps(summary)


def test_native_crash_opt_in_verifies_streamed_dump_hash_and_size(tmp_path: Path) -> None:
    summary, warnings = _inspect_native_crash(
        tmp_path / "native.zip", _native_crash_entries(include_raw=True)
    )
    assert warnings == []
    assert summary["rawDumpCount"] == summary["verifiedDumpCount"] == 1
    assert "private-memory" not in json.dumps(summary)


@pytest.mark.parametrize("mode", ["formal", "local-test"])
def test_native_crash_preserves_real_installed_build_modes(tmp_path: Path, mode: str) -> None:
    entries = _native_crash_entries(include_raw=False)
    incident = entries["diagnostics/native-crash/incidents/12-123-abc-000001.json"]
    assert isinstance(incident, dict)
    incident["buildIdentity"]["buildMode"] = mode
    summary, warnings = _inspect_native_crash(tmp_path / "native.zip", entries)
    assert warnings == []
    assert summary["builds"][0]["buildMode"] == mode


def test_native_crash_service_exit_and_panic_are_separate_observations(tmp_path: Path) -> None:
    entries = _native_crash_entries(include_raw=False)
    name = "diagnostics/native-crash/incidents/12-123-abc-000001.json"
    event = entries[name]
    assert isinstance(event, dict)
    event["kind"] = "service-exit"
    event["exceptionCode"] = None
    event["exitCode"] = None
    event["services"] = [{"role": "bridge", "order": "service-first"}]
    summary, warnings = _inspect_native_crash(tmp_path / "native.zip", entries)
    assert warnings == []
    assert summary["kinds"] == {"service-exit": 1}
    assert summary["exitCodes"] == {}
    assert summary["serviceExitOrders"] == {"service-first": 1}
    event["kind"] = "rust-panic"
    summary, warnings = _inspect_native_crash(tmp_path / "panic.zip", entries)
    assert warnings == []
    assert summary["kinds"] == {"rust-panic": 1}
    assert summary["exitCodes"] == {}


def test_native_crash_normal_exit_remains_explicit_and_preserves_exit_only_coverage(
    tmp_path: Path,
) -> None:
    entries = _native_crash_entries(include_raw=False)
    coverage = entries["diagnostics/native-crash/coverage.json"]
    event = entries["diagnostics/native-crash/incidents/12-123-abc-000001.json"]
    assert isinstance(coverage, dict) and isinstance(event, dict)
    coverage["fastFailCapture"] = "exit-only"
    coverage["forcedTerminationCapture"] = "exit-only"
    event["kind"] = "process-exit"
    event["exceptionCode"] = None
    event["exitCode"] = 0
    event["orderlyReason"] = "normal-return"
    event["services"] = [{"order": "shell-first", "generation": n} for n in range(20)]
    summary, warnings = _inspect_native_crash(tmp_path / "normal.zip", entries)
    assert warnings == []
    assert summary["kinds"] == {"process-exit": 1}
    assert summary["orderlyExitReasons"] == {"normal-return": 1}
    assert summary["serviceExitOrders"] == {"shell-first": 20}
    assert summary["fastFailCapture"] == summary["forcedTerminationCapture"] == "exit-only"


@pytest.mark.parametrize("fault", ["missing", "size", "hash", "reference", "format", "consent"])
def test_native_crash_reports_raw_artifact_contract_failures(tmp_path: Path, fault: str) -> None:
    entries = _native_crash_entries(include_raw=True)
    dump_name = "diagnostics/native-crash/dumps/12-123-abc-000001.dmp"
    coverage = entries["diagnostics/native-crash/coverage.json"]
    incident = entries["diagnostics/native-crash/incidents/12-123-abc-000001.json"]
    assert isinstance(coverage, dict) and isinstance(incident, dict)
    if fault == "missing":
        entries.pop(dump_name)
    elif fault == "size":
        incident["dump"]["sizeBytes"] = 100
    elif fault == "hash":
        incident["dump"]["sha256"] = "f" * 64
    elif fault == "reference":
        incident["dump"]["archiveEntry"] = "logs/private-memory.txt"
    elif fault == "format":
        entries[dump_name] = b"FAILprivate-memory-DO-NOT-PRINT"
    elif fault == "consent":
        coverage["rawDumpsRequested"] = False
    summary, warnings = _inspect_native_crash(tmp_path / "native.zip", entries)
    assert summary["evidence"] == "partial"
    assert warnings
    if fault == "consent":
        assert "privacy-contract-violation" in summary["gaps"]
    else:
        assert summary["verifiedDumpCount"] == 0
    assert "DO-NOT-PRINT" not in json.dumps((summary, warnings))


def test_native_crash_legacy_missing_coverage_and_invalid_values_are_distinct(
    tmp_path: Path,
) -> None:
    old, warnings = _inspect_native_crash(tmp_path / "old.zip", {}, declared=False)
    assert old == {"evidence": "not-collected"}
    assert warnings == []
    missing, warnings = _inspect_native_crash(tmp_path / "missing.zip", {})
    assert missing["gaps"] == ["missing-coverage"]
    entries = _native_crash_entries(include_raw=False)
    incident = entries["diagnostics/native-crash/incidents/12-123-abc-000001.json"]
    assert isinstance(incident, dict)
    incident["exceptionCode"] = {"private": "DO-NOT-PRINT"}
    invalid, warnings = _inspect_native_crash(tmp_path / "invalid.zip", entries)
    assert "invalid-incident" in invalid["gaps"]
    assert "DO-NOT-PRINT" not in json.dumps((invalid, warnings))


def test_native_crash_retention_and_collection_gaps_do_not_leak_error_text(tmp_path: Path) -> None:
    entries = _native_crash_entries(include_raw=False)
    coverage = entries["diagnostics/native-crash/coverage.json"]
    incident = entries["diagnostics/native-crash/incidents/12-123-abc-000001.json"]
    assert isinstance(coverage, dict) and isinstance(incident, dict)
    coverage["failures"] = ["private-path-DO-NOT-PRINT"]
    coverage["sessions"] = [{"captureStatus": "degraded", "failures": ["DO-NOT-PRINT"]}]
    incident["dump"]["status"] = "expired"
    summary, warnings = _inspect_native_crash(tmp_path / "native.zip", entries)
    assert summary["failureCount"] == 1
    assert summary["dumpStatuses"] == {"expired": 1}
    assert summary["sessionCaptureStatuses"] == {"degraded": 1}
    assert set(summary["gaps"]) == {"capture-degraded", "collection-failures"}
    assert "DO-NOT-PRINT" not in json.dumps((summary, warnings))


def test_native_crash_export_budget_exclusion_is_not_claimed_as_verified(tmp_path: Path) -> None:
    entries = _native_crash_entries(include_raw=False)
    coverage = entries["diagnostics/native-crash/coverage.json"]
    incident = entries["diagnostics/native-crash/incidents/12-123-abc-000001.json"]
    assert isinstance(coverage, dict) and isinstance(incident, dict)
    coverage["failures"] = ["export-budget-exceeded"]
    incident["dump"]["errorCode"] = "export-budget-exceeded"
    summary, warnings = _inspect_native_crash(tmp_path / "native.zip", entries)
    assert summary["evidence"] == "partial"
    assert summary["verifiedDumpCount"] == 0
    assert summary["dumpStatuses"] == {"excluded": 1}
    assert "export-budget-exceeded" in summary["gaps"]
    assert warnings


def test_startup_timeline_retains_failed_and_interrupted_processes(tmp_path: Path) -> None:
    bundle = tmp_path / "startup.zip"
    _build_bundle(bundle, _load_contract())
    events = []
    for session, kind, status, elapsed in [
        ("10-100", "phase-started", "running", 1),
        ("10-100", "phase-finished", "error", 12),
        ("11-200", "phase-started", "running", 1),
    ]:
        events.append(
            {
                "processSessionId": session,
                "source": "startup",
                "kind": kind,
                "details": {
                    "phaseId": 1,
                    "phase": "payload-verification",
                    "status": status,
                    "elapsedMs": elapsed,
                    "startElapsedMs": 1,
                    "durationMs": elapsed - 1,
                    "context": {"path": "DO_NOT_PRINT"},
                },
            }
        )
    with zipfile.ZipFile(bundle, "a") as archive:
        archive.writestr("logs/tauri.log.runtime", "\n".join(json.dumps(event) for event in events))
    result = INSPECTOR.inspect_bundle(bundle, verify_crc=True)["startupTimeline"]
    assert result["processes"][0]["failedPhases"] == [1]
    assert result["processes"][1]["unfinishedPhases"] == [1]
    assert result["firstInteractionVerified"] is False
    assert "DO_NOT_PRINT" not in json.dumps(result)


def test_startup_timeline_legacy_and_invalid_records(tmp_path: Path) -> None:
    path = tmp_path / "timeline.zip"
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr("logs/tauri.log.runtime", "broken\n{}")
    with zipfile.ZipFile(path) as archive:
        result = INSPECTOR.summarize_startup_timeline(archive, [])
    assert result["evidence"] == "not-collected"
    assert result["gaps"] == ["invalid-json-line"]


def _verification_zip(
    path: Path, samples: list[tuple[dict[str, object], bool, str]], *, legacy: bool = False
) -> dict:
    contract = _load_contract()
    if legacy:
        contract["schemaRevision"] = 26
        for capability in contract["capabilities"]:
            if capability["id"] == "startup-timeline-v2":
                capability["id"] = "startup-timeline-v1"
    _build_bundle(path, contract)
    events = []
    for index, (metrics, applicable, finish_status) in enumerate(samples, 1):
        for kind, status, elapsed, context in (
            ("phase-started", "running", 0, {}),
            (
                "phase-finished",
                finish_status,
                12,
                {"verification": metrics, "applicable": applicable},
            ),
        ):
            events.append(
                json.dumps(
                    {
                        "processSessionId": f"{index}-100",
                        "source": "startup",
                        "kind": kind,
                        "details": {
                            "phaseId": 1,
                            "phase": "payload-verification",
                            "status": status,
                            "startElapsedMs": 0,
                            "elapsedMs": elapsed,
                            "durationMs": elapsed,
                            "context": context,
                        },
                    }
                )
            )
    with zipfile.ZipFile(path, "a") as archive:
        archive.writestr("logs/tauri.log.runtime", "\n".join(events))
    summary = INSPECTOR.inspect_bundle(path, verify_crc=True)
    assert summary["manifest"]["unhandledCapabilities"] == []
    return summary["startupTimeline"]


def _legacy_verification() -> dict[str, object]:
    return {
        "totalMs": 12,
        "metadataMs": 2,
        "readMs": 12,
        "hashMs": 1,
        "manifestFiles": 2,
        "metadataChecked": 2,
        "filesVerified": 1,
        "bytesRead": 10,
    }


def _detailed_verification() -> dict[str, object]:
    return {
        **_legacy_verification(),
        "manifestReadMs": 0.5,
        "manifestParseMs": 0.3,
        "manifestHashMs": 0.1,
        "pathMs": 0.1,
        "fileScanWallMs": 10,
        "otherWallMs": 1,
        "workerCount": 2,
        "openAttempts": 2,
        "openMs": 3,
        "closeMs": 0.01,
        "otherFileWorkMs": 0.09,
        "byCapability": {
            "runtime-python": {
                "manifestFiles": 2,
                "filesVerified": 1,
                "openAttempts": 2,
                "bytesRead": 10,
            },
        },
    }


def test_startup_verification_reports_work_separately_from_elapsed_and_keeps_old_rows(
    tmp_path: Path,
) -> None:
    old = _legacy_verification()
    current = _detailed_verification()
    timeline = _verification_zip(
        tmp_path / "mixed.zip", [(old, True, "ok"), (current, True, "error")]
    )
    assert timeline["gaps"] == []
    legacy_phase, failed_phase = [process["phases"][0] for process in timeline["processes"]]
    assert legacy_phase["verification"] == old
    assert failed_phase["verification"] == current
    assert failed_phase["verification"]["readMs"] > failed_phase["verification"]["fileScanWallMs"]
    assert timeline["processes"][1]["failedPhases"] == [1]
    basis = timeline["verificationTimeBasis"]
    assert (
        "pathMs" in basis["wallClockWithinTotalMs"]
        and "fileScanWallMs" in basis["wallClockWithinTotalMs"]
    )
    assert "readMs" in basis["cumulativeFileWorkWithinScan"]
    assert set(basis["wallClockWithinTotalMs"]).isdisjoint(basis["cumulativeFileWorkWithinScan"])
    old_bundle = _verification_zip(tmp_path / "old.zip", [(old, True, "ok")], legacy=True)
    assert old_bundle["gaps"] == []
    assert old_bundle["processes"][0]["phases"][0]["verification"] == old
    assert "verificationTimeBasis" not in old_bundle


def test_startup_verification_zero_counts_are_distinct_from_invalid_or_unknown_fields(
    tmp_path: Path,
) -> None:
    skipped = dict.fromkeys(_detailed_verification(), 0)
    skipped["byCapability"] = {}
    invalid = dict(_detailed_verification(), openAttempts=True)
    categories = {
        "other": {
            "manifestFiles": 2,
            "openAttempts": 1,
            "filesVerified": 1,
            "bytesRead": 1,
            "path": "DO_NOT_PRINT",
        },
        "identity": {"manifestFiles": 1, "openAttempts": 0.5, "filesVerified": 1, "bytesRead": 1},
        "DO_NOT_PRINT": {"path": "DO_NOT_PRINT"},
    }
    timeline = _verification_zip(
        tmp_path / "invalid.zip",
        [
            (skipped, False, "ok"),
            (invalid, True, "error"),
            (dict(_detailed_verification(), byCapability=categories), True, "error"),
        ],
    )
    skipped_phase, invalid_phase, categories_phase = [p["phases"][0] for p in timeline["processes"]]
    assert skipped_phase["verificationApplicable"] is False
    assert skipped_phase["verification"] == skipped
    assert invalid_phase["verification"] == _legacy_verification()
    assert categories_phase["verification"]["byCapability"] == {
        "other": {"manifestFiles": 2, "openAttempts": 1, "filesVerified": 1, "bytesRead": 1}
    }
    assert set(timeline["gaps"]) == {
        "invalid-verification-breakdown",
        "invalid-verification-capability-counts",
        "unknown-verification-capability",
    }
    assert "DO_NOT_PRINT" not in json.dumps(timeline)


def test_v3_lifecycle_in_old_bundle_has_no_fabricated_recovery_facts(tmp_path: Path) -> None:
    contract = _load_contract()
    contract["schemaRevision"] = 25
    capabilities = contract["capabilities"]
    assert isinstance(capabilities, list)
    for capability in capabilities:
        if capability["id"] == "command-runtime-health-v4":
            capability["id"] = "command-runtime-health-v3"
    bundle = tmp_path / "legacy-command-health.zip"
    _build_bundle(
        bundle,
        contract,
        command_lifecycle={
            "schemaVersion": 1,
            "records": [{"resourceState": "unverified", "executionResult": "unknown"}],
        },
    )
    result = INSPECTOR.inspect_bundle(bundle, verify_crc=True)
    assert result["manifest"]["unhandledCapabilities"] == []
    assert result["warnings"] == []
    lifecycle = result["commandRuntime"]["lifecycle"]
    assert lifecycle["resources"] == {"unverified": 1}
    assert "bootProofs" not in lifecycle
    assert "startDispositions" not in lifecycle


def test_command_inventory_rejects_malformed_recovery_evidence(tmp_path: Path) -> None:
    record = {
        "resourceState": "closed",
        "executionResult": "unknown",
        "startDisposition": "legacy_unknown",
        "bootProof": "unknown",
        "dispatchSealed": False,
    }
    bundle = tmp_path / "untrusted-recovery.zip"
    _build_bundle(
        bundle,
        _load_contract(),
        command_lifecycle={
            "schemaVersion": 2,
            "records": [
                record,
                {**record, "bootProof": "private-machine-binding"},
                {**record, "startDisposition": ["private-command"]},
                {**record, "dispatchSealed": 1},
            ],
            "recovery": {"blockerActions": ["recheck", ["private-token"], "private-command"]},
        },
    )
    lifecycle = INSPECTOR.inspect_bundle(bundle, verify_crc=True)["commandRuntime"]["lifecycle"]
    assert lifecycle["bootProofs"] == {"unknown": 1}
    assert lifecycle["startDispositions"] == {"legacy_unknown": 1}
    assert lifecycle["dispatchSealedCount"] == 0
    assert lifecycle["blockerActions"] == ["recheck"]
    assert lifecycle["invalidCount"] == 3
    assert "private-" not in json.dumps(lifecycle)


@pytest.mark.parametrize("boot_proof", [None, "same"])
def test_exported_recovery_advice_survives_bundle_inspection(
    tmp_path: Path, boot_proof: str | None
) -> None:
    from agent.command_runtime.lifecycle.diagnostics import snapshot
    from agent.command_runtime.lifecycle.store import LifecycleStore

    store = LifecycleStore("private-owner")
    try:
        lifecycle = snapshot(
            store,
            {
                "recovery_id": "private-recovery",
                "version": 2,
                "phase": "finished",
                "result": "blocked",
                "blockers": [
                    {
                        "session_id": "private-session",
                        "boot_proof": boot_proof,
                        "available_actions": ["recheck", "restart_windows"],
                    }
                ],
            },
        )
    finally:
        store.close()
    assert "private-" not in json.dumps(lifecycle)
    bundle = tmp_path / "recorded-actions.zip"
    _build_bundle(bundle, _load_contract(), command_lifecycle=lifecycle)
    summary = INSPECTOR.inspect_bundle(bundle, verify_crc=True)["commandRuntime"]["lifecycle"]
    assert summary["blockerActions"] == (
        ["recheck", "restart_windows"] if boot_proof else ["recheck"]
    )


def test_command_inventory_is_bounded_to_codes_and_counts() -> None:
    value = {
        "status": "repair_required",
        "events": [
            {"code": "helper_launch_failed", "message": "secret", "path": "private-file"},
            {"stage": "automatic_recovery", "code": "ok", "operation": "private-id"},
            {"code": "secret-code"},
        ],
        "gaps": ["private-gap"],
    }
    summary = INSPECTOR.summarize_command_runtime(value, collected=True)
    assert summary["codes"] == {"helper_launch_failed": 1, "ok": 1}
    assert summary["recovery"] == {"automatic_recovery:ok": 1}
    assert summary["invalidCount"] == 1
    assert "secret" not in json.dumps(summary)
    assert "private" not in json.dumps(summary)
    assert INSPECTOR.summarize_command_runtime(None, collected=False) == {
        "evidence": "not-collected"
    }
    assert (
        INSPECTOR.summarize_command_runtime({"events": [], "status": []}, collected=True)["status"]
        == "unknown"
    )


def test_incident_consumer_is_content_free_and_tolerates_bad_fields() -> None:
    summary = INSPECTOR.summarize_sandbox_incidents(
        {
            "incidents": [
                {
                    "schemaVersion": 1,
                    "outcome": {},
                    "stage": [],
                    "error": {"codes": ["helper_private_secret", "orchestrator_helper_incomplete"]},
                    "message": "private secret",
                    "logWindow": {
                        "records": [
                            {
                                "scope": [],
                                "events": [
                                    {"signal": "private secret"},
                                    {"signal": []},
                                ],
                            },
                            None,
                        ],
                        "gaps": ["private secret"],
                    },
                }
            ],
            "gaps": None,
        }
    )
    assert summary["codes"] == {"orchestrator_helper_incomplete": 1}
    assert "secret" not in json.dumps(summary)
    assert summary["gapCount"] == 0
    assert summary["logScopes"] == {"unknown": 1}
    assert summary["logSignals"] == {}


def _load_contract() -> dict[str, object]:
    return json.loads(CONTRACT_PATH.read_text(encoding="utf-8"))


def _contract_manifest_fields(contract: dict[str, object]) -> set[str]:
    core = contract["core"]
    assert isinstance(core, dict)
    capabilities = contract["capabilities"]
    assert isinstance(capabilities, list)
    fields = set(core["manifestFields"])
    for capability in capabilities:
        assert isinstance(capability, dict)
        fields.update(capability["manifestFields"])
    return fields


def _contract_entry_patterns(contract: dict[str, object]) -> list[str]:
    core = contract["core"]
    assert isinstance(core, dict)
    capabilities = contract["capabilities"]
    assert isinstance(capabilities, list)
    patterns = list(core["entryPatterns"])
    for capability in capabilities:
        assert isinstance(capability, dict)
        patterns.extend(capability["entryPatterns"])
    return patterns


def _pet_input_fixture() -> tuple[dict[str, object], dict[str, str]]:
    process = "123-456"
    recorded_at = "2026-09-05T01:02:03Z"
    identity = {
        "buildId": "20260905T010000Z-abcdef1",
        "sourceCommit": "a" * 40,
        "sourceDirty": True,
        "buildMode": "dev",
        "platform": "windows",
        "webviewVersion": "152.0.4191.66",
        "appVersion": "0.0.1",
        "identityComplete": True,
    }
    record = {
        "schemaVersion": 1,
        "processSessionId": process,
        "recordSeq": 2,
        "recordedAt": recorded_at,
        "processMonotonicMs": 200,
        "source": "frontend",
        "kind": "hit-decision",
        "pageInstanceId": "ab12-1234",
        "frontendSeq": 1,
        "monotonicMs": 200,
        "reason": "outside",
        "physical": {"x": 987654.321, "y": 123.456},
        "css": {"x": 790123.4568, "y": 98.7648},
    }
    header = {
        "schemaVersion": 1,
        "kind": "segment-header",
        "source": "collector",
        "processSessionId": process,
        "recordSeq": 2,
        "recordedAt": recorded_at,
        "createdAtMs": 1788570123000,
        "identity": identity,
    }
    incident_summary = {
        "incidentId": "123-456-1",
        "processSessionId": process,
        "pageInstanceId": "ab12-1234",
        "signal": "dpr-mismatch",
        "firstRecordedAt": recorded_at,
        "lastRecordedAt": recorded_at,
        "count": 3,
        "recovery": "unknown",
        "closed": True,
        "truncated": False,
    }
    incident = {
        "schemaVersion": 1,
        "identity": identity,
        **incident_summary,
        "closed": True,
        "firstSignal": record,
        "context": [record],
    }
    entries = {
        "diagnostics/pet-input/history-001.jsonl": "".join(
            json.dumps(item) + "\n" for item in (header, record)
        ),
        "diagnostics/pet-input/incident-001.json": json.dumps(incident),
    }
    artifacts = [
        {
            "entry": entry,
            "kind": "history" if entry.endswith(".jsonl") else "incident",
            "bytes": len(body.encode("utf-8")),
            "processSessionId": process,
            "firstRecordSeq": 2,
            "lastRecordSeq": 2,
            "firstRecordedAt": recorded_at,
            "lastRecordedAt": recorded_at,
            "status": "available",
        }
        for entry, body in entries.items()
    ]
    coverage = {
        "schemaVersion": 1,
        "status": "available",
        "artifacts": artifacts,
        "identities": [{"processSessionId": process, "identity": identity}],
        "counters": {
            "dropped": 3,
            "invalid": 0,
            "rateLimited": 2,
            "writeFailed": 0,
            "evicted": 0,
            "expired": 0,
            "metadataFolded": 0,
            "aggregated": 8,
        },
        "limits": dict(INSPECTOR.PET_INPUT_LIMITS),
        "durability": {
            "scope": "persisted-only",
            "tailCompleteness": "unknown",
            "normalFlushMs": 1000,
            "syncRequestMs": 5000,
        },
        "gaps": [{"kind": "unknown", "scope": "collector"}],
        "retainedIncidents": [incident_summary],
        "exportBytes": sum(item["bytes"] for item in artifacts),
        "failureCount": 0,
    }
    for _ in range(5):
        coverage["exportBytes"] = sum(item["bytes"] for item in artifacts) + len(
            json.dumps(coverage, ensure_ascii=False).encode("utf-8")
        )
    return coverage, entries


def _build_bundle(
    path: Path,
    contract: dict[str, object],
    *,
    extra_capabilities: tuple[str, ...] = (),
    capabilities_override: object | None = None,
    command_lifecycle: dict[str, object] | None = None,
) -> None:
    capabilities = contract["capabilities"]
    assert isinstance(capabilities, list)
    capability_ids = [
        capability["id"] for capability in capabilities if isinstance(capability, dict)
    ]
    if command_lifecycle is None:
        command_lifecycle = {
            "schemaVersion": 2,
            "storageError": None,
            "records": [
                {
                    "operation": "private-id",
                    "resourceState": "closed",
                    "executionResult": "unknown",
                    "startDisposition": "acknowledged",
                    "dispatchSealed": True,
                    "bootProof": "changed",
                    "firstFailure": "start_unconfirmed",
                }
            ],
            "recovery": {"result": "blocked"},
        }
    shell_snapshot = {
        "schemaVersion": 1,
        "capturedAt": "2026-08-01T00:00:01Z",
        "capability": "supported",
        "foregroundHwnd": "0x100",
        "windows": [
            {
                "hwnd": "0x100",
                "roles": ["foreground", "fullscreen-geometry-candidate"],
                "fullscreenGeometryCandidate": True,
            },
            {
                "hwnd": "0x200",
                "roles": ["taskbar-primary"],
                "fullscreenGeometryCandidate": False,
            },
        ],
        "taskbarAutoHide": False,
        "taskbarAlwaysOnTop": True,
        "taskbarAboveForegroundFullscreen": True,
        "probeErrors": [],
    }
    shell_journal = {
        "schemaVersion": 1,
        "sequence": 1,
        "processSessionId": "123-456",
        "recordedAt": "2026-08-01T00:00:02Z",
        "events": [
            {"source": "win-event", "kind": "foreground"},
            {"source": "tauri-window", "kind": "focused"},
        ],
        "truncatedEventCount": 2,
        "droppedEventCount": 3,
        "snapshot": shell_snapshot,
    }
    attachment_summary = {
        "includeOriginalsRequested": False,
        "itemCount": 0,
        "estimatedBytes": 0,
        "includedBytes": 0,
        "skippedBytes": 0,
        "failedBytes": 0,
        "maxOriginalBytes": None,
    }
    pet_coverage, pet_entries = _pet_input_fixture()
    manifest = {
        "formatVersion": contract["formatVersion"],
        "schemaRevision": contract["schemaRevision"],
        "capabilities": (
            [*capability_ids, *extra_capabilities]
            if capabilities_override is None
            else capabilities_override
        ),
        "generatedAt": "2026-08-01T00:00:03+00:00",
        "outcome": "complete",
        "requestedSessionIds": ["session-1"],
        "includedSessionIds": ["session-1"],
        "failures": [],
        "warnings": [],
        "excluded": [],
        "selection": {
            "logs": "all-retained",
            "sessionTurnLimit": None,
            "includeAttachmentOriginals": False,
            "verifyInstallFiles": True,
        },
        "exportMetrics": {
            "elapsedMs": 5,
            "stages": [{"stage": "logs", "durationMs": 4, "processedBytes": 4}],
        },
        "logLimits": {
            "maxBytesPerFile": None,
            "maxBytesTotal": None,
        },
        "logs": [
            {
                "source": "tauri.log",
                "entry": "logs/tauri.log",
                "modifiedAtUnixSeconds": 1,
                "originalBytes": 4,
                "tailStartOffset": 0,
                "includedBytes": 4,
            }
        ],
        "windowsShell": {
            "supported": True,
            "artifacts": [
                "diagnostics/windows-shell/current.json",
                "diagnostics/windows-shell/events-001.jsonl",
            ],
            "failureCount": 0,
        },
        "attachments": attachment_summary,
        "petInputEvidence": pet_coverage,
        "renderEvidence": {
            "supported": True,
            "includeRequested": True,
            "automaticIncidentIncluded": True,
            "pendingCapture": {
                "captureId": "capture-1",
                "capturedAt": "2026-08-01T00:00:02+00:00",
                "trigger": "webview2-gpu-presented-probe",
                "complete": True,
                "webview2Available": True,
                "desktopAvailable": True,
                "errorCount": 0,
            },
            "artifacts": [
                "render-evidence/webview2-pet.png",
                "render-evidence/windows-desktop.png",
            ],
            "failureCount": 0,
            "maxTotalBytes": 64 * 1024 * 1024,
        },
    }
    assert set(manifest) == _contract_manifest_fields(contract)

    json_entries = {
        "diagnostics/native-crash/coverage.json": {
            "schemaVersion": 1,
            "captureStatus": "per-session",
            "rawDumpsRequested": False,
            "incidentCount": 0,
            "rawDumpCount": 0,
            "sessions": [],
            "failures": [],
        },
        "diagnostics/desktop-applications.json": {
            "schemaVersion": 1,
            "status": "available",
            "gaps": ["bounded_persisted_evidence_only"],
            "records": [
                {"status": "accepted", "launchRef": "private-ref", "arguments": "private-secret"}
            ],
        },
        "manifest.json": manifest,
        "diagnostics/pet-input/coverage.json": pet_coverage,
        "diagnostics/pet-render/coverage.json": {
            "schemaVersion": 1,
            "artifacts": [],
            "gaps": ["not-covered"],
        },
        "diagnostics/application.json": {
            "product": "agent-friend",
            "version": "0.0.0-test",
            "buildMode": "debug",
            "packageBuild": {
                "distribution": "test",
                "buildMode": "test",
                "buildId": "fixture",
                "source": {"commit": "0" * 40, "dirty": False},
            },
        },
        "diagnostics/environment.json": {
            "osType": "Windows",
            "osVersion": "test",
            "architecture": "x86_64",
        },
        "diagnostics/runtime-services.json": {},
        "diagnostics/runtime-config.json": {"items": []},
        "diagnostics/command-runtime.json": {
            "schemaVersion": 1,
            "status": "repair_required",
            "lifecycle": command_lifecycle,
            "events": [
                {"code": "helper_launch_failed"},
                {"stage": "automatic_recovery", "code": "ok", "operation": "private-id"},
                {"stage": "recovery_resume", "code": "ok", "operation": "private-id"},
            ],
            "gaps": [],
        },
        "diagnostics/command-runtime-incidents.json": {
            "schemaVersion": 1,
            "incidents": [
                {
                    "schemaVersion": 1,
                    "id": "fixture",
                    "stage": "start",
                    "outcome": "failed",
                    "error": {"codes": ["orchestrator_helper_incomplete"]},
                    "initialProbeFailure": {"codes": [], "nativeCode": 1326},
                    "failureHelperProbe": {
                        "scope": "host_non_elevated_argument_parsing",
                        "status": "launch_failed",
                        "nativeCode": 126,
                    },
                    "logWindow": {
                        "records": [
                            {
                                "scope": "appended",
                                "events": [
                                    {"signal": "setup_users_missing_or_incompatible", "offset": 10},
                                    {"signal": "refresh_spawn_requested", "offset": 100},
                                ],
                            }
                        ],
                        "gaps": ["shared_log_not_operation_bound"],
                    },
                }
            ],
            "gaps": [],
        },
        "diagnostics/execution-environments.json": {
            "schemaVersion": 1,
            "status": "ready",
            "providers": [
                {
                    "provider": "python",
                    "status": "ready",
                    "runtimeVersion": "3.12.14",
                    "identity": "0123456789abcdef",
                    "platform": "windows",
                    "architecture": "x86_64",
                    "errorCode": None,
                    "prepareDurationBucket": "1s_to_5s",
                    "sessionOverlays": {
                        "activeCount": 1,
                        "inactiveCount": 2,
                        "totalBytesBucket": "10_to_100_mib",
                    },
                    "sharedCache": {"bytesBucket": "lt_10_mib"},
                    "lastGc": {"status": "not-run"},
                    "runtimePayload": {"declared": True, "validated": True},
                }
            ],
        },
        "diagnostics/desktop-instance.json": {
            "schemaVersion": 1,
            "identity": {
                "attemptId": "diagnostic-snapshot",
                "runtimeKind": "production",
                "instanceDomain": "agent-friend-production",
                "profileId": "production",
                "tauriIdentifier": "com.agentfriend.desktop",
                "buildIdentity": None,
                "executablePath": "<USER_HOME>/agent-friend.exe",
                "installRoot": "<USER_HOME>/agent-friend",
                "worktree": None,
            },
            "owner": {
                "instanceDomain": "agent-friend-production",
                "runtimeKind": "production",
                "pid": 1234,
                "processSessionId": "1234-5678",
                "profileId": "production",
                "tauriIdentifier": "com.agentfriend.desktop",
                "buildIdentity": None,
                "executablePath": "<USER_HOME>/agent-friend.exe",
                "installRoot": "<USER_HOME>/agent-friend",
                "worktree": None,
                "publishedAt": "2026-08-01T00:00:00Z",
            },
        },
        "install/attempts/index.json": {
            "supported": True,
            "gaps": 0,
            "attempts": [
                {
                    "entry": "install/attempts/attempt-01.log",
                    "buildId": "fixture",
                    "lastPhase": "extract-resources",
                    "status": "no-end-record",
                }
            ],
        },
        "install/integrity.json": {
            "schemaVersion": 1,
            "status": "consistent",
            "errorCode": None,
            "shell": {
                "available": True,
                "buildId": "fixture",
                "profileId": "production",
                "buildIdentitySha256": "c" * 64,
            },
            "activeInstall": {
                "present": True,
                "parseable": True,
                "buildId": "fixture",
                "profileId": "production",
                "buildIdentitySha256": "c" * 64,
                "payloadManifestSha256": "d" * 64,
                "payloadRelativePath": "packages/fixture",
            },
            "payload": {
                "validated": True,
                "buildId": "fixture",
                "profileId": "production",
                "buildIdentitySha256": "c" * 64,
                "payloadManifestSha256": "d" * 64,
                "runtimeExecutableSha256": "e" * 64,
            },
            "runtime": {
                "observedReadiness": {
                    "bridge": {
                        "service": "bridge",
                        "buildId": "fixture",
                        "profileId": "production",
                        "buildIdentitySha256": "c" * 64,
                        "status": "ready",
                    },
                    "voice": None,
                },
                "jobObject": {"packaged": True, "created": True, "assignedCount": 1},
            },
            "residue": {
                "legacyFixedRuntimePresent": False,
                "incompleteTransactionCount": 0,
            },
        },
        "diagnostics/webview2.json": {
            "schemaVersion": 1,
            "supported": True,
            "runtime": {
                "browserVersion": "147.0.0.0",
                "failureReportFolderPath": "<USER_HOME>/WebView2/Crashpad/reports",
                "environmentRegistrationWindow": "pet",
            },
            "failureReports": [
                {
                    "fileName": "fixture.dmp",
                    "bytes": 4096,
                    "modifiedAtUnixSeconds": 1785523202,
                }
            ],
            "failureReportScanError": None,
            "graphics": {
                "supported": True,
                "dwmCompositionEnabled": True,
                "remoteSession": False,
                "adapters": [{"description": "Fixture GPU"}],
                "errors": [],
            },
            "registeredWindows": ["pet", "chat"],
            "registrationFailures": [],
            "eventBufferLimit": 128,
            "droppedEventCount": 1,
            "events": [
                {
                    "sequence": 2,
                    "capturedAt": "2026-08-01T00:00:02+00:00",
                    "eventType": "process-failed",
                    "windowLabel": "pet",
                    "processFailedKind": "gpu-process-exited",
                    "reason": "crashed",
                    "exitCode": -1,
                    "processDescription": None,
                    "browserProcessExitKind": None,
                    "browserProcessId": None,
                    "visibilityState": None,
                }
            ],
        },
        "diagnostics/webview2-render-evidence.json": {
            "schemaVersion": 1,
            "supported": True,
            "includeRequested": True,
            "automaticIncidentIncluded": True,
            "status": {
                "supported": True,
                "armed": False,
                "waitingForVisibleAfterHidden": False,
                "captureInProgress": False,
                "pending": {
                    "captureId": "capture-1",
                    "capturedAt": "2026-08-01T00:00:02+00:00",
                    "trigger": "webview2-gpu-presented-probe",
                    "complete": True,
                    "webview2Available": True,
                    "desktopAvailable": True,
                    "errorCount": 0,
                },
                "storageError": None,
            },
            "capture": {
                "schemaVersion": 2,
                "captureId": "capture-1",
                "trigger": "webview2-gpu-presented-probe",
                "hiddenDurationMs": 1500,
                "captureStartedAt": "2026-08-01T00:00:01+00:00",
                "captureCompletedAt": "2026-08-01T00:00:02+00:00",
                "startDeltaMs": 12,
                "targetWindow": {"label": "pet"},
                "graphics": {
                    "dwmCompositionEnabled": True,
                    "remoteSession": False,
                    "adapters": [{"description": "Fixture GPU"}],
                },
                "windowsShellSnapshot": {"capability": "supported"},
                "webview2": {
                    "fileName": "webview2-pet.png",
                    "captureStartedUnixMs": 1000,
                    "captureCompletedUnixMs": 1100,
                    "width": 800,
                    "height": 600,
                    "bytes": 3,
                    "sha256": "a" * 64,
                    "pixelMetrics": {
                        "totalPixels": 480000,
                        "transparentPixelCount": 400000,
                        "opaquePixelCount": 80000,
                        "nearBlackOpaquePixelCount": 100,
                        "nearBlackOpaqueRatio": 0.00125,
                        "nearWhiteOpaquePixelCount": 50,
                        "nearWhiteOpaqueRatio": 0.000625,
                        "averageOpaqueLuma": 120.0,
                    },
                },
                "desktop": {
                    "fileName": "windows-desktop.png",
                    "captureStartedUnixMs": 1012,
                    "captureCompletedUnixMs": 1200,
                    "width": 1920,
                    "height": 1080,
                    "bytes": 3,
                    "sha256": "b" * 64,
                    "pixelMetrics": {
                        "totalPixels": 2073600,
                        "transparentPixelCount": 0,
                        "opaquePixelCount": 2073600,
                        "nearBlackOpaquePixelCount": 2000000,
                        "nearBlackOpaqueRatio": 0.9645,
                        "nearWhiteOpaquePixelCount": 100,
                        "nearWhiteOpaqueRatio": 0.000048,
                        "averageOpaqueLuma": 3.0,
                    },
                },
                "errors": [],
                "automaticIncident": True,
                "recoveryGeneration": 1,
                "recoveryAssessment": {
                    "generation": 1,
                    "baselineCaptureId": "baseline-1",
                    "verdict": "unsafe",
                    "reasons": ["presented desktop near-black ratio increased"],
                    "baselineDesktopNearBlackRatio": 0.1,
                    "presentedDesktopNearBlackRatio": 0.9645,
                    "nearBlackRatioDelta": 0.8645,
                    "baselineDesktopNearWhiteRatio": 0.001,
                    "presentedDesktopNearWhiteRatio": 0.000048,
                    "nearWhiteRatioDelta": -0.000952,
                    "baselineWebviewTransparentRatio": 0.833333,
                },
            },
            "includedArtifacts": [
                "render-evidence/webview2-pet.png",
                "render-evidence/windows-desktop.png",
            ],
        },
        "diagnostics/model-catalog.json": {
            "schemaVersion": 1,
            "catalogRevision": "fixture",
            "providers": [{"id": "provider", "models": [{"id": "a"}, {"id": "b"}]}],
        },
        "diagnostics/attachments.json": {
            "formatVersion": 1,
            "summary": attachment_summary,
            "items": [],
        },
        "diagnostics/windows-shell/current.json": shell_snapshot,
        "sessions/session-001.json": {
            "session_id": "session-1",
            "coverage": {
                "schemaVersion": 2,
                "mode": "all",
                "requestedTurns": None,
                "limits": {"scanBytes": None, "eventBytes": None, "exportBytes": None},
                "includedTurns": 1,
                "completeWithinRequestedRange": True,
                "gaps": [],
            },
            "events": [
                {"type": "user_message", "payload": {"content": "private"}},
                {
                    "type": "provider_reasoning_state",
                    "payload": {
                        "provider": "kimi",
                        "model": "kimi/kimi-k2.7-code",
                        "format": "reasoning_content",
                        "replayScope": "conversation",
                        "redacted": True,
                        "dataCharCount": 24,
                    },
                },
            ],
        },
    }
    text_entries = {
        "install/attempts/attempt-01.log": "schemaVersion=3\nbuildId=fixture\n",
        **pet_entries,
        "diagnostics/windows-shell/events-001.jsonl": json.dumps(shell_journal) + "\n",
        "logs/tauri.log": "safe",
    }
    binary_entries = {
        "render-evidence/webview2-pet.png": b"png",
        "render-evidence/windows-desktop.png": b"png",
    }
    entry_names = {*json_entries, *text_entries, *binary_entries}
    patterns = _contract_entry_patterns(contract)
    assert all(
        any(fnmatch.fnmatchcase(name, pattern) for pattern in patterns) for name in entry_names
    )

    with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        for name, value in json_entries.items():
            archive.writestr(name, json.dumps(value, ensure_ascii=False))
        for name, value in text_entries.items():
            archive.writestr(name, value)
        for name, value in binary_entries.items():
            archive.writestr(name, value)


def test_current_producer_capabilities_have_real_inspector_handlers(tmp_path: Path) -> None:
    contract = _load_contract()
    capabilities = contract["capabilities"]
    assert isinstance(capabilities, list)
    capability_ids = {
        capability["id"] for capability in capabilities if isinstance(capability, dict)
    }
    assert capability_ids.issubset(INSPECTOR.CAPABILITY_HANDLERS)

    bundle = tmp_path / "agent-friend-diagnostics-contract-fixture.zip"
    _build_bundle(bundle, contract)
    summary = INSPECTOR.inspect_bundle(bundle, verify_crc=True)

    assert summary["warnings"] == []
    assert summary["manifest"]["schemaRevision"] == contract["schemaRevision"]
    assert summary["manifest"]["unhandledCapabilities"] == []
    assert summary["sandboxIncidents"]["logWindowCount"] == 1
    assert summary["sandboxIncidents"]["failureHelperProbes"] == {"launch_failed": 1}
    assert summary["sandboxIncidents"]["failureHelperNativeCodes"] == {"126": 1}
    assert summary["sandboxIncidents"]["initialProbeFailureCount"] == 1
    assert summary["sandboxIncidents"]["logSignals"] == {
        "setup_users_missing_or_incompatible": 1,
        "refresh_spawn_requested": 1,
    }
    assert summary["sandboxIncidents"]["logScopes"] == {"appended": 1}
    assert summary["modelCatalog"]["providerCount"] == 1
    assert summary["modelCatalog"]["modelCount"] == 2
    assert summary["windowsShell"]["current"]["fullscreenCandidateCount"] == 1
    assert summary["windowsShell"]["journal"]["recordCount"] == 1
    assert summary["windowsShell"]["journal"]["eventCount"] == 2
    assert summary["windowsShell"]["journal"]["droppedEventCount"] == 3
    assert summary["windowsShell"]["journal"]["truncatedEventCount"] == 2
    assert summary["webView2"]["runtimeVersion"] == "147.0.0.0"
    assert summary["webView2"]["failureReportCount"] == 1
    assert summary["webView2"]["newestFailureReportUnixSeconds"] == 1785523202
    assert summary["webView2"]["eventCount"] == 1
    assert summary["webView2"]["eventKinds"] == {"process-failed": 1}
    assert summary["webView2"]["processFailureKinds"] == {"gpu-process-exited": 1}
    assert summary["webView2"]["droppedEventCount"] == 1
    assert summary["webView2RenderEvidence"]["gpuRecoveryPolicy"] == (
        "hidden-evidence-then-guarded-restart"
    )
    assert summary["webView2RenderEvidence"]["captureId"] == "capture-1"
    assert summary["webView2RenderEvidence"]["trigger"] == "webview2-gpu-presented-probe"
    assert summary["webView2RenderEvidence"]["automaticIncident"] is True
    assert summary["webView2RenderEvidence"]["startDeltaMs"] == 12
    assert summary["webView2RenderEvidence"]["webView2Image"]["nearBlackOpaqueRatio"] == 0.00125
    assert summary["webView2RenderEvidence"]["webView2Image"]["nearWhiteOpaqueRatio"] == 0.000625
    assert summary["webView2RenderEvidence"]["desktopImage"]["nearBlackOpaqueRatio"] == 0.9645
    assert summary["webView2RenderEvidence"]["recoveryAssessment"]["verdict"] == "unsafe"
    assert summary["webView2RenderEvidence"]["missingArtifacts"] == []
    assert summary["manifest"]["renderEvidenceSummary"]["artifacts"] == [
        "render-evidence/webview2-pet.png",
        "render-evidence/windows-desktop.png",
    ]
    assert summary["commandRuntime"]["codes"] == {"helper_launch_failed": 1, "ok": 2}
    assert summary["commandRuntime"]["recovery"] == {
        "automatic_recovery:ok": 1,
        "recovery_resume:ok": 1,
    }
    assert "private-id" not in json.dumps(summary["commandRuntime"])
    assert summary["commandRuntime"]["lifecycle"]["resources"] == {"closed": 1}
    assert summary["commandRuntime"]["lifecycle"]["executionResults"] == {"unknown": 1}
    assert summary["commandRuntime"]["lifecycle"]["recoveryResult"] == "blocked"
    assert summary["commandRuntime"]["lifecycle"]["startDispositions"] == {"acknowledged": 1}
    assert summary["commandRuntime"]["lifecycle"]["bootProofs"] == {"changed": 1}
    assert summary["commandRuntime"]["lifecycle"]["dispatchSealedCount"] == 1
    assert summary["desktopApplications"]["statuses"] == {"accepted": 1}
    assert "private" not in json.dumps(summary["desktopApplications"])
    assert summary["installerAttempts"]["attempts"][0]["lastPhase"] == "extract-resources"
    assert summary["installIntegrity"]["status"] == "consistent"
    assert summary["installIntegrity"]["evidence"] == "collected"
    assert summary["installIntegrity"]["payload"]["validated"] is True
    assert summary["installIntegrity"]["runtime"]["jobObjectAssignedCount"] == 1
    assert summary["desktopInstance"]["runtimeKind"] == "production"
    assert summary["desktopInstance"]["instanceDomain"] == "agent-friend-production"
    assert summary["desktopInstance"]["owner"]["pid"] == 1234
    assert summary["executionEnvironments"]["status"] == "ready"
    assert summary["executionEnvironments"]["providerCount"] == 1
    assert summary["executionEnvironments"]["providerStatuses"] == {"ready": 1}
    assert summary["executionEnvironments"]["activeOverlayCount"] == 1
    assert summary["executionEnvironments"]["inactiveOverlayCount"] == 2
    assert summary["executionEnvironments"]["validatedPayloadCount"] == 1
    assert summary["sessions"][0]["coverage"]["byteLimitsRemoved"] is True
    assert summary["sessions"][0]["providerReasoningStateCount"] == 1
    assert summary["sessions"][0]["providerReasoningRedactedCount"] == 1
    assert summary["sessions"][0]["providerReasoningPayloadLeakCount"] == 0
    assert summary["petInputEvidence"]["evidence"] == "collected"
    assert summary["petInputEvidence"]["historyRecordCount"] == 1
    assert summary["petInputEvidence"]["incidentContextRecordCount"] == 1
    assert summary["petInputEvidence"]["retainedIncidents"][0]["recovery"] == "unknown"
    assert summary["petInputEvidence"]["counters"]["dropped"] == 3
    assert summary["petInputEvidence"]["identities"][0]["identity"]["sourceDirty"] is True


def test_inspector_preserves_legacy_gpu_recovery_semantics(tmp_path: Path) -> None:
    contract = _load_contract()
    for capability in contract["capabilities"]:
        if capability["id"] == "webview2-render-evidence-v4":
            capability["id"] = "webview2-render-evidence-v3"
    bundle = tmp_path / "legacy-gpu-probe.zip"
    _build_bundle(bundle, contract)
    summary = INSPECTOR.inspect_bundle(bundle, verify_crc=True)
    assert summary["manifest"]["unhandledCapabilities"] == []
    assert summary["webView2RenderEvidence"]["gpuRecoveryPolicy"] == "legacy-or-unknown"
    assert summary["webView2RenderEvidence"]["recoveryAssessment"]["verdict"] == "unsafe"


def test_inspector_warns_when_render_evidence_artifact_is_missing(tmp_path: Path) -> None:
    contract = _load_contract()
    complete_bundle = tmp_path / "complete.zip"
    missing_bundle = tmp_path / "missing-render-artifact.zip"
    _build_bundle(complete_bundle, contract)

    with (
        zipfile.ZipFile(complete_bundle, "r") as source,
        zipfile.ZipFile(missing_bundle, "w", compression=zipfile.ZIP_DEFLATED) as target,
    ):
        for info in source.infolist():
            if info.filename != "render-evidence/windows-desktop.png":
                target.writestr(info, source.read(info.filename))

    summary = INSPECTOR.inspect_bundle(missing_bundle, verify_crc=True)

    assert summary["webView2RenderEvidence"]["missingArtifacts"] == [
        "render-evidence/windows-desktop.png"
    ]
    assert any("missing artifacts" in warning for warning in summary["warnings"])


def test_inspector_warns_when_bundle_declares_an_unhandled_capability(tmp_path: Path) -> None:
    contract = _load_contract()
    bundle = tmp_path / "agent-friend-diagnostics-future-fixture.zip"
    _build_bundle(bundle, contract, extra_capabilities=("future-evidence-v1",))

    summary = INSPECTOR.inspect_bundle(bundle, verify_crc=False)

    assert summary["manifest"]["unhandledCapabilities"] == ["future-evidence-v1"]
    assert any("future-evidence-v1" in warning for warning in summary["warnings"])


def test_inspector_reports_malformed_capability_list_without_crashing(tmp_path: Path) -> None:
    contract = _load_contract()
    bundle = tmp_path / "agent-friend-diagnostics-malformed-capabilities.zip"
    _build_bundle(bundle, contract, capabilities_override="not-an-array")

    summary = INSPECTOR.inspect_bundle(bundle, verify_crc=False)

    assert summary["manifest"]["capabilities"] == []
    assert "manifest capabilities is not an array" in summary["warnings"]


def test_inspector_accepts_older_v1_without_webview2_capability(tmp_path: Path) -> None:
    contract = _load_contract()
    current_bundle = tmp_path / "current.zip"
    older_bundle = tmp_path / "older-v1.zip"
    _build_bundle(current_bundle, contract)

    with (
        zipfile.ZipFile(current_bundle, "r") as source,
        zipfile.ZipFile(older_bundle, "w", compression=zipfile.ZIP_DEFLATED) as target,
    ):
        for info in source.infolist():
            if info.filename in (
                "diagnostics/webview2.json",
                "install/integrity.json",
                "diagnostics/execution-environments.json",
            ) or info.filename.startswith(
                ("diagnostics/webview2-render-evidence.json", "render-evidence/")
            ):
                continue
            data = source.read(info.filename)
            if info.filename == "manifest.json":
                manifest = json.loads(data)
                manifest["schemaRevision"] = 1
                manifest["capabilities"].remove("webview2-process-health-v1")
                for capability in (
                    "webview2-render-evidence-v1",
                    "webview2-render-evidence-v2",
                    "webview2-render-evidence-v3",
                    "webview2-render-evidence-v4",
                ):
                    if capability in manifest["capabilities"]:
                        manifest["capabilities"].remove(capability)
                manifest["capabilities"].remove("install-integrity-v2")
                manifest["capabilities"].remove("managed-execution-environment-v1")
                manifest.pop("renderEvidence")
                data = json.dumps(manifest).encode()
            target.writestr(info.filename, data)

    summary = INSPECTOR.inspect_bundle(older_bundle, verify_crc=True)

    assert summary["manifest"]["schemaRevision"] == 1
    assert summary["webView2"] is None
    assert summary["webView2RenderEvidence"] is None
    assert summary["installIntegrity"] == {
        "status": "unavailable",
        "evidence": "not-collected",
    }
    assert summary["executionEnvironments"] == {
        "status": "unavailable",
        "evidence": "not-collected",
    }
    assert not any("webview2" in warning.lower() for warning in summary["warnings"])


def test_inspector_accepts_schema_v2_without_render_evidence(tmp_path: Path) -> None:
    contract = _load_contract()
    current_bundle = tmp_path / "current.zip"
    schema_v2_bundle = tmp_path / "schema-v2.zip"
    _build_bundle(current_bundle, contract)

    with (
        zipfile.ZipFile(current_bundle, "r") as source,
        zipfile.ZipFile(schema_v2_bundle, "w", compression=zipfile.ZIP_DEFLATED) as target,
    ):
        for info in source.infolist():
            if (
                info.filename == "diagnostics/webview2-render-evidence.json"
                or info.filename == "install/integrity.json"
                or info.filename == "diagnostics/execution-environments.json"
                or info.filename.startswith("render-evidence/")
            ):
                continue
            data = source.read(info.filename)
            if info.filename == "manifest.json":
                manifest = json.loads(data)
                manifest["schemaRevision"] = 2
                for capability in (
                    "webview2-render-evidence-v1",
                    "webview2-render-evidence-v2",
                    "webview2-render-evidence-v3",
                    "webview2-render-evidence-v4",
                ):
                    if capability in manifest["capabilities"]:
                        manifest["capabilities"].remove(capability)
                manifest["capabilities"].remove("install-integrity-v2")
                manifest["capabilities"].remove("managed-execution-environment-v1")
                manifest.pop("renderEvidence")
                data = json.dumps(manifest).encode()
            target.writestr(info.filename, data)

    summary = INSPECTOR.inspect_bundle(schema_v2_bundle, verify_crc=True)

    assert summary["manifest"]["schemaRevision"] == 2
    assert summary["webView2"]["runtimeVersion"] == "147.0.0.0"
    assert summary["webView2"]["failureReportCount"] == 1
    assert summary["webView2"]["newestFailureReportUnixSeconds"] == 1785523202
    assert summary["webView2RenderEvidence"] is None
    assert summary["installIntegrity"] == {
        "status": "unavailable",
        "evidence": "not-collected",
    }
    assert summary["executionEnvironments"] == {
        "status": "unavailable",
        "evidence": "not-collected",
    }
    assert not any("render evidence" in warning.lower() for warning in summary["warnings"])


def _rewrite_pet_bundle(
    source_path: Path,
    target_path: Path,
    *,
    coverage: object | None = None,
    replacements: dict[str, bytes] | None = None,
    omit: tuple[str, ...] = (),
    old_version: bool = False,
    synchronize_manifest: bool = True,
    manifest_updates: dict[str, object] | None = None,
) -> None:
    with zipfile.ZipFile(source_path) as source, zipfile.ZipFile(target_path, "w") as target:
        if isinstance(coverage, dict) and type(coverage.get("exportBytes")) is int:
            data_bytes = sum(
                len(replacements[info.filename])
                if replacements and info.filename in replacements
                else info.file_size
                for info in source.infolist()
                if info.filename.startswith("diagnostics/pet-input/")
                and info.filename != "diagnostics/pet-input/coverage.json"
                and info.filename not in omit
            )
            for _ in range(5):
                coverage["exportBytes"] = data_bytes + len(json.dumps(coverage).encode())
        for info in source.infolist():
            name = info.filename
            if name in omit or (old_version and name.startswith("diagnostics/pet-input/")):
                continue
            data = source.read(name)
            if name == "manifest.json":
                manifest = json.loads(data)
                if old_version:
                    manifest.pop("petInputEvidence")
                    manifest.pop("schemaRevision")
                    manifest.pop("capabilities")
                elif coverage is not None and synchronize_manifest:
                    manifest["petInputEvidence"] = coverage
                if manifest_updates:
                    manifest.update(manifest_updates)
                data = json.dumps(manifest).encode()
            elif name == "diagnostics/pet-input/coverage.json" and coverage is not None:
                data = json.dumps(coverage).encode()
            if replacements and name in replacements:
                data = replacements[name]
            target.writestr(name, data)


def test_scoped_export_distinguishes_unrequested_hashes_from_failures(tmp_path: Path) -> None:
    source, bundle = tmp_path / "source.zip", tmp_path / "scoped.zip"
    _build_bundle(source, _load_contract())
    attachment_summary = {"itemCount": 1, "includeOriginalsRequested": False}
    _rewrite_pet_bundle(
        source,
        bundle,
        replacements={
            "diagnostics/attachments.json": json.dumps(
                {
                    "formatVersion": 2,
                    "summary": attachment_summary,
                    "items": [
                        {
                            "metadataMatches": True,
                            "blobExists": True,
                            "sizeMatches": True,
                            "hashMatches": None,
                            "hashCheck": "not_requested",
                            "originalStatus": "excluded",
                        }
                    ],
                }
            ).encode(),
            "install/integrity.json": json.dumps(
                {
                    "schemaVersion": 2,
                    "status": "not_checked",
                    "fileVerificationRequested": False,
                    "payload": {"validated": False},
                }
            ).encode(),
        },
        manifest_updates={
            "attachments": attachment_summary,
            "selection": {"logs": "recent", "sessionTurnLimit": 10},
        },
    )
    summary = INSPECTOR.inspect_bundle(bundle, verify_crc=True)
    assert summary["attachments"]["integrity"] == {
        "checkedItems": 0,
        "uncheckedItems": 1,
        "failedItems": 0,
    }
    assert summary["installIntegrity"]["fileVerificationRequested"] is False
    assert summary["installIntegrity"]["status"] == "not_checked"
    assert summary["exportObservation"]["stages"][0]["stage"] == "logs"
    assert summary["exportObservation"]["excludesFinalization"] is True
    assert summary["manifest"]["unhandledCapabilities"] == []


def test_pet_input_old_v1_without_capabilities_is_not_corruption(tmp_path: Path) -> None:
    current = tmp_path / "current.zip"
    old = tmp_path / "old.zip"
    _build_bundle(current, _load_contract())
    _rewrite_pet_bundle(current, old, old_version=True)

    summary = INSPECTOR.inspect_bundle(old, verify_crc=True)

    assert summary["petInputEvidence"] == {"evidence": "not-collected"}
    assert summary["manifest"]["schemaRevision"] is None
    assert not any("pet input" in warning for warning in summary["warnings"])


def test_pet_input_missing_declared_coverage_is_an_explicit_gap(tmp_path: Path) -> None:
    current = tmp_path / "current.zip"
    missing = tmp_path / "missing.zip"
    _build_bundle(current, _load_contract())
    _rewrite_pet_bundle(current, missing, omit=("diagnostics/pet-input/coverage.json",))

    summary = INSPECTOR.inspect_bundle(missing, verify_crc=True)

    assert summary["petInputEvidence"]["evidence"] == "missing"
    assert any("required coverage" in warning for warning in summary["warnings"])
    assert summary["modelCatalog"]["modelCount"] == 2


@pytest.mark.parametrize(
    "field,value",
    [
        ("status", "healthy"),
        ("artifacts", {}),
        ("identities", "private text"),
        ("counters", {"dropped": True}),
        ("limits", {"totalBytes": 999999999}),
        ("gaps", [{"kind": {"text": "secret"}}]),
        ("failureCount", -1),
        ("exportBytes", False),
        ("retainedIncidents", [{}]),
        ("durability", {"scope": "live-all-frames"}),
    ],
)
def test_pet_input_malformed_metadata_is_not_silently_coerced(
    tmp_path: Path, field: str, value: object
) -> None:
    current = tmp_path / "current.zip"
    malformed = tmp_path / "malformed.zip"
    _build_bundle(current, _load_contract())
    coverage, _ = _pet_input_fixture()
    coverage[field] = value
    _rewrite_pet_bundle(current, malformed, coverage=coverage)

    summary = INSPECTOR.inspect_bundle(malformed, verify_crc=True)

    assert summary["petInputEvidence"]["evidence"] == "invalid"
    assert any("pet input" in warning for warning in summary["warnings"])
    assert "private text" not in json.dumps(summary)
    assert "secret" not in json.dumps(summary)


def test_pet_input_missing_artifact_and_manifest_mismatch_are_visible(tmp_path: Path) -> None:
    current = tmp_path / "current.zip"
    mismatch = tmp_path / "mismatch.zip"
    _build_bundle(current, _load_contract())
    coverage, _ = _pet_input_fixture()
    coverage["failureCount"] = 1
    _rewrite_pet_bundle(
        current,
        mismatch,
        coverage=coverage,
        synchronize_manifest=False,
        omit=("diagnostics/pet-input/incident-001.json",),
    )

    summary = INSPECTOR.inspect_bundle(mismatch, verify_crc=True)

    assert summary["petInputEvidence"]["evidence"] == "invalid"
    assert summary["petInputEvidence"]["missingReferencedEntries"] == [
        "diagnostics/pet-input/incident-001.json"
    ]
    assert any("manifest and coverage" in warning for warning in summary["warnings"])


def test_pet_input_inventory_does_not_dump_coordinates_or_additive_content(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    current = tmp_path / "current.zip"
    future = tmp_path / "additive.zip"
    _build_bundle(current, _load_contract())
    coverage, _ = _pet_input_fixture()
    coverage["futurePrivateBody"] = {"text": "NEVER_DUMP_PET_PAYLOAD"}
    coverage["counters"]["NEVER_DUMP_PET_COUNTER"] = 7
    coverage["identities"][0]["identity"]["path"] = "NEVER_DUMP_PET_PATH"
    _rewrite_pet_bundle(current, future, coverage=coverage)

    summary = INSPECTOR.inspect_bundle(future, verify_crc=True)
    INSPECTOR.print_human(summary)
    output = json.dumps(summary) + capsys.readouterr().out

    assert summary["petInputEvidence"]["evidence"] == "collected"
    assert "987654.321" not in output
    assert "790123.4568" not in output
    assert "NEVER_DUMP" not in output


@pytest.mark.parametrize("damage", ["partial-line", "invalid-json", "wrong-process"])
def test_pet_input_history_validation_preserves_other_evidence(tmp_path: Path, damage: str) -> None:
    current = tmp_path / "current.zip"
    broken = tmp_path / "broken.zip"
    _build_bundle(current, _load_contract())
    coverage, entries = _pet_input_fixture()
    entry = "diagnostics/pet-input/history-001.jsonl"
    data = entries[entry].encode()
    if damage == "partial-line":
        data = data[:-1]
    elif damage == "invalid-json":
        data += b"{invalid}\n"
    else:
        data = data.replace(b'"123-456"', b'"123-999"')
    coverage["artifacts"][0]["bytes"] = len(data)
    _rewrite_pet_bundle(current, broken, coverage=coverage, replacements={entry: data})

    summary = INSPECTOR.inspect_bundle(broken, verify_crc=True)

    assert summary["petInputEvidence"]["invalidArtifactCount"] == 1
    assert summary["petInputEvidence"]["incidentContextRecordCount"] == 1
    assert summary["petInputEvidence"]["evidence"] == "invalid"


def test_pet_input_empty_directory_coverage_is_valid_without_history(tmp_path: Path) -> None:
    current = tmp_path / "current.zip"
    empty = tmp_path / "empty.zip"
    _build_bundle(current, _load_contract())
    coverage, entries = _pet_input_fixture()
    coverage.update(
        {
            "status": "not-collected",
            "artifacts": [],
            "identities": [],
            "retainedIncidents": [],
            "exportBytes": 0,
            "gaps": [{"kind": "not-collected", "scope": "collector"}],
        }
    )
    _rewrite_pet_bundle(current, empty, coverage=coverage, omit=tuple(entries))

    summary = INSPECTOR.inspect_bundle(empty, verify_crc=True)

    assert summary["petInputEvidence"]["evidence"] == "collected"
    assert summary["petInputEvidence"]["status"] == "not-collected"
    assert summary["petInputEvidence"]["historyRecordCount"] == 0
    assert summary["warnings"] == []


def test_pet_input_rejects_excessive_artifact_count_before_parsing(tmp_path: Path) -> None:
    bundle = tmp_path / "too-many.zip"
    _build_bundle(bundle, _load_contract())
    with zipfile.ZipFile(bundle, "a") as archive:
        for index in range(513):
            archive.writestr(f"diagnostics/pet-input/history-{index + 1000}.jsonl", b"{}\n")

    summary = INSPECTOR.inspect_bundle(bundle, verify_crc=False)

    assert summary["petInputEvidence"]["evidence"] == "invalid"
    assert any("file-count or total-byte limit" in warning for warning in summary["warnings"])


def test_pet_input_missing_durability_counter_stays_unknown(tmp_path: Path) -> None:
    current = tmp_path / "current.zip"
    unknown = tmp_path / "unknown.zip"
    _build_bundle(current, _load_contract())
    coverage, _ = _pet_input_fixture()
    coverage["counters"] = {}
    coverage["durability"].update(
        {
            "normalEnd": None,
            "lastWritten": {
                "processSessionId": "123-456",
                "recordSeq": 2,
                "recordedAt": "2026-09-05T01:02:03Z",
            },
            "lastSyncRequested": None,
        }
    )
    _rewrite_pet_bundle(current, unknown, coverage=coverage)

    summary = INSPECTOR.inspect_bundle(unknown, verify_crc=True)["petInputEvidence"]

    assert summary["evidence"] == "collected"
    assert "dropped" not in summary["counters"]
    assert summary["durability"]["normalEnd"] is None
    assert summary["durability"]["lastSyncRequested"] is None
    assert summary["durability"]["lastWritten"]["recordSeq"] == 2


def test_pet_input_native_incident_can_have_unknown_page_identity(tmp_path: Path) -> None:
    current = tmp_path / "current.zip"
    unknown = tmp_path / "native-incident.zip"
    _build_bundle(current, _load_contract())
    coverage, entries = _pet_input_fixture()
    coverage["retainedIncidents"][0]["pageInstanceId"] = None
    entry = "diagnostics/pet-input/incident-001.json"
    incident = json.loads(entries[entry])
    incident["pageInstanceId"] = None
    incident["firstSignal"].pop("pageInstanceId")
    incident["firstSignal"]["source"] = "native"
    data = json.dumps(incident).encode()
    coverage["artifacts"][1]["bytes"] = len(data)
    _rewrite_pet_bundle(current, unknown, coverage=coverage, replacements={entry: data})

    summary = INSPECTOR.inspect_bundle(unknown, verify_crc=True)["petInputEvidence"]

    assert summary["evidence"] == "collected"
    assert summary["retainedIncidents"][0]["pageInstanceId"] is None


def test_pet_input_window_event_is_valid_without_dumping_geometry(tmp_path: Path) -> None:
    current = tmp_path / "current.zip"
    observed = tmp_path / "window-event.zip"
    _build_bundle(current, _load_contract())
    coverage, entries = _pet_input_fixture()
    entry = "diagnostics/pet-input/history-001.jsonl"
    records = [json.loads(line) for line in entries[entry].splitlines()]
    event = {
        "schemaVersion": 1,
        "processSessionId": "123-456",
        "recordSeq": 3,
        "ingressSeq": 4,
        "recordedAt": "2026-09-05T01:02:04Z",
        "processMonotonicMs": 1000,
        "source": "native",
        "kind": "window-observed",
        "windowScaleFactor": 1.25,
        "windowSize": {"width": 5120, "height": 1600},
        "windowOrigin": {"x": -2560, "y": 0},
    }
    data = "".join(json.dumps(record) + "\n" for record in [*records, event]).encode()
    coverage["artifacts"][0].update(
        {
            "bytes": len(data),
            "lastRecordSeq": 3,
            "lastRecordedAt": event["recordedAt"],
        }
    )
    _rewrite_pet_bundle(current, observed, coverage=coverage, replacements={entry: data})

    summary = INSPECTOR.inspect_bundle(observed, verify_crc=True)["petInputEvidence"]

    assert summary["evidence"] == "collected"
    assert summary["historyRecordCount"] == 2
    assert "windowOrigin" not in json.dumps(summary)


def test_pet_input_retains_bounded_eviction_and_noncontiguous_drop_evidence(tmp_path: Path) -> None:
    current = tmp_path / "current.zip"
    retained = tmp_path / "retention.zip"
    _build_bundle(current, _load_contract())
    coverage, _ = _pet_input_fixture()
    coverage["counters"]["frontendDropped"] = 3
    coverage["evictions"] = [
        {
            "kind": "evicted",
            "scope": "history",
            "bytes": 1024,
            "createdAtMs": 1788570123000,
            "processSessionId": "123-400",
            "firstRecordSeq": None,
            "path": "NEVER_DUMP_EVICTED_PATH",
        }
    ]
    coverage["durability"]["lastDroppedRange"] = {
        "processSessionId": "123-456",
        "firstIngressSeq": 5,
        "lastIngressSeq": 20,
        "interior": "not-necessarily-contiguous",
        "body": "NEVER_DUMP_DROP_BODY",
    }
    _rewrite_pet_bundle(current, retained, coverage=coverage)

    summary = INSPECTOR.inspect_bundle(retained, verify_crc=True)["petInputEvidence"]

    assert summary["evidence"] == "collected"
    assert summary["counters"]["frontendDropped"] == 3
    assert summary["evictions"][0]["firstRecordSeq"] is None
    assert summary["durability"]["lastDroppedRange"]["interior"] == "not-necessarily-contiguous"
    assert "NEVER_DUMP" not in json.dumps(summary)


@pytest.mark.parametrize("field", ["evictions", "lastDroppedRange"])
def test_pet_input_rejects_malformed_retention_positions(tmp_path: Path, field: str) -> None:
    current = tmp_path / "current.zip"
    malformed = tmp_path / "retention-invalid.zip"
    _build_bundle(current, _load_contract())
    coverage, _ = _pet_input_fixture()
    if field == "evictions":
        coverage["evictions"] = [{"kind": "expired", "createdAtMs": False}]
    else:
        coverage["durability"]["lastDroppedRange"] = {
            "processSessionId": "123-456",
            "firstIngressSeq": 20,
            "lastIngressSeq": 5,
            "interior": "not-necessarily-contiguous",
        }
    _rewrite_pet_bundle(current, malformed, coverage=coverage)

    summary = INSPECTOR.inspect_bundle(malformed, verify_crc=True)

    assert summary["petInputEvidence"]["evidence"] == "invalid"
    assert any("pet input coverage" in warning for warning in summary["warnings"])


def test_pet_input_export_time_write_failure_does_not_replace_missing_history(
    tmp_path: Path,
) -> None:
    current = tmp_path / "current.zip"
    failed = tmp_path / "writer-failed.zip"
    _build_bundle(current, _load_contract())
    snapshot = {
        "scope": "export-time",
        "processSessionId": "456-789",
        "queuedBytes": 0,
        "dropped": 0,
        "invalid": 0,
        "writeFailed": 2,
        "workerStopped": True,
        "secret": "NEVER_DUMP_CURRENT_SECRET",
        "geometry": {"x": 987654.321, "y": 123.456},
    }
    with zipfile.ZipFile(current, "a") as archive:
        archive.writestr("diagnostics/pet-input/current.json", json.dumps(snapshot))
    coverage, entries = _pet_input_fixture()
    coverage.update(
        {
            "status": "not-collected",
            "artifacts": [],
            "identities": [],
            "retainedIncidents": [],
            "exportBytes": 0,
            "failureCount": 1,
            "gaps": [
                {"kind": "not-collected", "scope": "collector"},
                {"kind": "write-failed", "scope": "collector", "count": 2},
            ],
        }
    )
    _rewrite_pet_bundle(
        current,
        failed,
        coverage=coverage,
        omit=tuple(entries),
        manifest_updates={
            "outcome": "partial",
            "failures": [
                {
                    "collection": "pet-input-evidence",
                    "item": "current",
                    "message": "write-failed",
                }
            ],
        },
    )

    summary = INSPECTOR.inspect_bundle(failed, verify_crc=True)
    evidence = summary["petInputEvidence"]

    assert evidence["evidence"] == "collected"
    assert evidence["status"] == "not-collected"
    assert evidence["historyRecordCount"] == 0
    assert evidence["identities"] == []
    assert evidence["current"]["processSessionId"] == "456-789"
    assert evidence["current"]["writeFailed"] == 2
    assert evidence["current"]["workerStopped"] is True
    assert summary["manifest"]["outcome"] == "partial"
    assert summary["warnings"] == []
    assert "NEVER_DUMP" not in json.dumps(summary)
    assert "987654.321" not in json.dumps(summary)


@pytest.mark.parametrize(
    "field,value",
    [
        ("queuedBytes", -1),
        ("dropped", False),
        ("invalid", 1.5),
        ("writeFailed", "secret"),
        ("workerStopped", 0),
        ("processSessionId", "private-path"),
    ],
)
def test_pet_input_rejects_invalid_export_time_snapshot_fields(
    tmp_path: Path, field: str, value: object
) -> None:
    current = tmp_path / "current.zip"
    malformed = tmp_path / "current-invalid.zip"
    _build_bundle(current, _load_contract())
    snapshot = {
        "scope": "export-time",
        "processSessionId": "456-789",
        "queuedBytes": 0,
        "dropped": 0,
        "invalid": 0,
        "writeFailed": 0,
        "workerStopped": False,
        field: value,
    }
    with zipfile.ZipFile(current, "a") as archive:
        archive.writestr("diagnostics/pet-input/current.json", json.dumps(snapshot))
    coverage, _ = _pet_input_fixture()
    _rewrite_pet_bundle(current, malformed, coverage=coverage)

    summary = INSPECTOR.inspect_bundle(malformed, verify_crc=True)

    assert summary["petInputEvidence"]["evidence"] == "invalid"
    assert summary["petInputEvidence"]["current"] == {"evidence": "invalid"}
    assert summary["petInputEvidence"]["historyRecordCount"] == 1
    assert "secret" not in json.dumps(summary)


def test_pet_render_inventory_counts_cross_process_incident_without_printing_body(
    tmp_path: Path,
) -> None:
    bundle = tmp_path / "render.zip"
    name = "diagnostics/pet-render/incident-001.json"
    records = [
        {
            "schemaVersion": 1,
            "processSessionId": session,
            "recordedAt": 1000,
            "recordSeq": 1,
            "event": {"private": "DO_NOT_PRINT"},
        }
        for session in ["old", "new"]
    ]
    incident = json.dumps({"schemaVersion": 1, "signal": "user-reported", "records": records})
    coverage = {
        "schemaVersion": 1,
        "gaps": ["dropped"],
        "dropped": 2,
        "artifacts": [{"entry": name, "bytes": len(incident.encode())}],
    }
    with zipfile.ZipFile(bundle, "w") as archive:
        archive.writestr(name, incident)
        archive.writestr("diagnostics/pet-render/coverage.json", json.dumps(coverage))
    with zipfile.ZipFile(bundle) as archive:
        warnings: list[str] = []
        result = INSPECTOR.summarize_pet_render(
            archive, {"capabilities": ["pet-render-evidence-v1"]}, warnings
        )
    assert result["processCount"] == 2
    assert result["signals"] == {"user-reported": 1}
    assert result["presentation"] == "unknown"
    assert "DO_NOT_PRINT" not in json.dumps(result)
    assert warnings == []


def test_pet_render_missing_artifact_and_older_bundle(tmp_path: Path) -> None:
    bundle = tmp_path / "render.zip"
    with zipfile.ZipFile(bundle, "w") as archive:
        archive.writestr(
            "diagnostics/pet-render/coverage.json",
            json.dumps(
                {
                    "schemaVersion": 1,
                    "artifacts": [
                        {"entry": "diagnostics/pet-render/history-001.jsonl", "bytes": 100}
                    ],
                    "gaps": [],
                }
            ),
        )
    with zipfile.ZipFile(bundle) as archive:
        warnings: list[str] = []
        INSPECTOR.summarize_pet_render(archive, {}, warnings)
        assert "pet render missing artifact" in warnings
    with zipfile.ZipFile(bundle, "w"):
        pass
    with zipfile.ZipFile(bundle) as archive:
        assert INSPECTOR.summarize_pet_render(archive, {}, []) == {"evidence": "not-collected"}


def test_historical_metadata_gap_does_not_mean_current_export_failed(tmp_path: Path) -> None:
    current = tmp_path / "current.zip"
    _build_bundle(current, _load_contract())
    coverage, _ = _pet_input_fixture()
    coverage["gaps"] = [{"kind": "historical-metadata-unavailable", "scope": "metadata"}]
    updated = tmp_path / "historical-gap.zip"
    _rewrite_pet_bundle(current, updated, coverage=coverage)
    summary = INSPECTOR.inspect_bundle(updated, verify_crc=True)
    assert summary["warnings"] == []
    assert summary["manifest"]["outcome"] == "complete"
    assert summary["petInputEvidence"]["failureCount"] == 0
    assert summary["petInputEvidence"]["gaps"] == coverage["gaps"]


def test_v4_session_reader_accepts_json_larger_than_legacy_guard(tmp_path: Path) -> None:
    bundle = tmp_path / "large-session.zip"
    _build_bundle(bundle, _load_contract())
    # Exercise the actual former 64 MiB consumer guard, not only the producer caps.
    updated = tmp_path / "large-session-v4.zip"
    with zipfile.ZipFile(bundle) as src, zipfile.ZipFile(updated, "w") as dst:
        for info in src.infolist():
            data = src.read(info)
            if info.filename == "sessions/session-001.json":
                value = json.loads(data)
                value["events"][0]["payload"]["content"] = "x" * (65 * 1024 * 1024)
                data = json.dumps(value).encode()
            dst.writestr(info.filename, data)
    summary = INSPECTOR.inspect_bundle(updated, verify_crc=True)
    assert summary["warnings"] == []
    assert summary["sessions"][0]["coverage"]["byteLimitsRemoved"] is True
    assert "error" not in summary["sessions"][0]


@pytest.mark.parametrize("version", [1, 2])
@pytest.mark.parametrize("extra_failure", [None, "watcher-handshake-failed", "dump-missing"])
def test_native_crash_historical_gap_classification_is_versioned(
    tmp_path: Path, version: int, extra_failure: str | None
) -> None:
    entries = _native_crash_entries(include_raw=False)
    coverage = entries["diagnostics/native-crash/coverage.json"]
    assert isinstance(coverage, dict)
    historical = "observer-and-process-ended-without-result"
    coverage["failures"] = [historical, *([extra_failure] if extra_failure else [])]
    summary, warnings = _inspect_native_crash(tmp_path / "history.zip", entries, version=version)
    assert summary["evidence"] == "partial"
    assert summary["historicalGapCount"] == int(version == 2)
    assert summary["failureCount"] == int(version == 1) + int(extra_failure is not None)
    assert ("native crash: historical-exit-evidence-incomplete" in warnings) == (version == 2)
    assert ("native crash: collection-failures" in warnings) == (
        version == 1 or extra_failure is not None
    )
