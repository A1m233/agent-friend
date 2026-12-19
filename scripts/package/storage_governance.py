"""Package adapter for shared build storage; release artifacts are never GC targets."""

from __future__ import annotations

import json
import sys
import tempfile
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from pathlib import Path
from typing import Any

from install_contract import BUILD_ID_PATTERN, read_build_identity
from paths import BuildPaths, PackageRoots, create_build_paths

sys.path.append(str(Path(__file__).resolve().parents[1] / "_lib"))

from build_storage import Storage
from build_storage.config import fallback_roots
from build_storage.execution import complete_build, require_space, select_location
from build_storage.files import GIB, identity, no_links, safe_directory
from build_storage.locks import lock
from build_storage.policy import maintain, plan
from build_storage.reservations import reserve


def package_needs(roots: Any, *, initial: bool = True) -> list[tuple[str, Path, int]]:
    return [
        ("state", roots.state_root, (40 if initial else 8) * GIB),
        ("release-and-symbols", roots.releases_root, 4 * GIB),
        ("temporary", Path(tempfile.gettempdir()), 4 * GIB),
    ]


def find_build(
    roots: PackageRoots,
    build_id: str,
    *,
    smoke: bool = False,
    from_report: bool = False,
) -> BuildPaths | None:
    """An ID can select an owned object, never supply a path or revive a missing build."""
    if not BUILD_ID_PATTERN.fullmatch(build_id):
        raise ValueError(f"invalid package build id: {build_id!r}")
    storage = Storage(roots.repo_root)
    inventory = storage.inventory(categories=["package-build"])
    if not inventory["complete"]:
        raise RuntimeError("cannot resolve build against incomplete package inventory")
    matches = []
    for row in inventory["objects"]:
        path = Path(row["path"])
        owner = Path(row["worktree"])
        if path.name != build_id or (not from_report and owner != roots.repo_root):
            continue
        if len(path.parents) < 4:
            raise ValueError(f"invalid registered package directory: {path}")
        original = roots.at_state(path.parents[3], owner=owner)
        if path != original.work_root / build_id or row["state"] == "running":
            raise RuntimeError(f"package build is active or has mismatched ownership: {build_id}")
        if not smoke and roots.state_pinned and original.state_root != roots.state_root:
            raise RuntimeError(f"requested build belongs to another package state root: {build_id}")
        paths = create_build_paths(original, build_id=build_id)
        metadata = read_build_identity(no_links(paths.generated_config_dir / "build-identity.json"))
        if metadata.build_id != build_id or (smoke and metadata.profile_id != "installer-smoke"):
            raise RuntimeError(f"registered package build identity mismatch: {build_id}")
        matches.append(paths)
    if len(matches) > 1:
        raise RuntimeError(f"ambiguous registered package build: {build_id}")
    return matches[0] if matches else None


def locate_build(
    roots: PackageRoots,
    build_id: str,
    *,
    smoke: bool = False,
    from_report: bool = False,
) -> BuildPaths:
    paths = find_build(roots, build_id, smoke=smoke, from_report=from_report)
    if paths is None:
        raise RuntimeError(f"registered package build is unavailable: {build_id}")
    return paths


def smoke_fixtures(roots: PackageRoots, report: Path) -> tuple[BuildPaths, BuildPaths]:
    """Bind the two exact fixtures independently; never use a report as a path authority."""
    evidence = json.loads(no_links(report).read_text(encoding="utf-8"))
    if not isinstance(evidence, dict) or evidence.get("kind") != "installer-smoke-build":
        raise RuntimeError("missing installer smoke build report")
    fixtures = []
    for role in ("candidate", "baseline"):
        entry = evidence.get(role)
        if not isinstance(entry, dict) or not isinstance(entry.get("buildId"), str):
            raise RuntimeError(f"missing {role} build identity")
        fixtures.append(locate_build(roots, entry["buildId"], smoke=True, from_report=True))
    candidate, baseline = fixtures
    if candidate.roots.worktree_id != baseline.roots.worktree_id:
        raise RuntimeError("installer smoke fixtures belong to different worktrees")
    if roots.state_pinned and roots.state_root != candidate.roots.state_root:
        raise RuntimeError("installer smoke candidate conflicts with explicit state directory")
    return candidate, baseline


@contextmanager
def protect_baseline(roots: PackageRoots, build_id: str | None) -> Iterator[PackageRoots]:
    """Hold the baseline during the child process without taking its package lock."""
    if not build_id:
        yield roots
        return
    baseline = locate_build(roots, build_id, smoke=True)
    storage = Storage(roots.repo_root)
    with lock(storage.object_lock(identity(baseline.build_dir))):
        if locate_build(roots, build_id, smoke=True) != baseline:
            raise RuntimeError("installer smoke baseline changed while acquiring lock")
        yield baseline.roots


@contextmanager
def release_guard(roots: PackageRoots) -> Iterator[None]:
    with lock(Storage(roots.repo_root).lock_path("release", identity(roots.releases_root))):
        yield


def package_plan(
    roots: PackageRoots,
    *,
    initial: bool = True,
    purpose: str = "all",
    execute: bool = False,
    reuse_build_id: str | None = None,
    baseline_build_id: str | None = None,
) -> dict[str, Any]:
    if purpose not in {"runtime-verify", "runtime", "installer", "all", "installer-smoke-build"}:
        raise ValueError("unknown package purpose")
    storage = Storage(roots.repo_root)
    protected = []
    if baseline_build_id:
        if purpose != "installer-smoke-build":
            raise ValueError("a smoke baseline requires installer-smoke-build")
        protected.append(locate_build(roots, baseline_build_id, smoke=True).build_dir)
    if reuse_build_id:
        if purpose == "installer-smoke-build":
            raise ValueError("installer-smoke-build cannot reuse a runtime")
        prior = locate_build(roots, reuse_build_id)
        protected.append(prior.build_dir)
        roots = prior.roots
    candidates = [roots]
    if not roots.state_pinned and not reuse_build_id:
        for base in fallback_roots(storage.config):
            candidate = roots.at_state(base / "package")
            if candidate.state_root not in {r.state_root for r in candidates}:
                candidates.append(candidate)
    options = [
        (
            safe_directory(r.state_root, storage.repo, storage.control),
            package_needs(r, initial=initial),
        )
        for r in candidates
    ]
    selected, policy = select_location(storage, options, execute=execute, protect=protected)
    roots = next(r for r in candidates if r.state_root == selected)
    needs = package_needs(roots, initial=initial)
    return {
        "schemaVersion": 1,
        "purpose": purpose,
        "paths": {
            "state": str(roots.state_root),
            "work": str(roots.work_root),
            "releases": str(roots.releases_root),
            "temporary": tempfile.gettempdir(),
            "protectedBuilds": [str(p) for p in protected],
        },
        "lifecycle": {
            "success": "retain-for-resume"
            if purpose == "runtime"
            else "retain-until-matrix-passes"
            if purpose == "installer-smoke-build"
            else "archive-evidence-and-remove-build-work",
            "failureRetentionHours": storage.config["retentionHours"],
            "cacheReuse": "same-worktree-only",
            "installerResume": "requires-exact-reuse-build-id",
            "releaseArtifacts": "preserved",
        },
        "verification": {
            "frozen": "doctor-and-capability-smoke",
            "installer": "installer-contract-determines-floor-at-execution",
            "guide": "exact-published-baseline-required-at-execution",
            "status": "not-verified-by-this-plan",
        },
        "cleanup": {
            "admission": "automatic-until-build-requirements-met",
            "automaticCategories": storage.config["automaticCategories"],
            "execution": "revalidate-under-lock-before-writing",
        },
        "estimate": "conservative-stage-reserve",
        "allowed": policy["allowed"],
        "space": policy["space"],
        "storage": policy,
        "needs": needs,
    }


@contextmanager
def package_guard(roots: Any, legacy_lock: Any) -> Iterator[None]:
    storage = Storage(roots.repo_root)
    paths = [
        storage.lock_path("package", roots.repo_id),
        storage.lock_path("release", identity(roots.releases_root)),
        storage.lock_path("profile", "installer-smoke"),
        roots.state_root / "locks" / roots.repo_id / "package-workspace.lock",
    ]
    with ExitStack() as stack:
        for path in sorted(set(paths), key=str):
            stack.enter_context(legacy_lock(path))
        yield


def preflight(
    roots: PackageRoots,
    *,
    initial: bool = True,
    purpose: str = "all",
    reuse_build_id: str | None = None,
    baseline_build_id: str | None = None,
) -> dict[str, Any]:
    if not initial:
        return require_space(package_needs(roots, initial=False))
    with lock(Storage(roots.repo_root).lock_path("package", roots.repo_id)):
        report = package_plan(
            roots,
            purpose=purpose,
            reuse_build_id=reuse_build_id,
            baseline_build_id=baseline_build_id,
            execute=True,
        )
    report.pop("needs")
    return report


def recheck_package(roots: PackageRoots) -> None:
    """Revalidate the selected location under the package lock, without another GC pass."""
    policy = plan(Storage(roots.repo_root), needs=package_needs(roots))
    if not policy["allowed"]:
        raise RuntimeError(f"selected package location no longer satisfies admission: {policy}")


@contextmanager
def smoke_storage(
    roots: PackageRoots,
    *,
    install_volume: Path,
    install_bytes: int,
    fixtures: set[Path],
    report_root: Path | None = None,
) -> Iterator[None]:
    """The Windows shell determines the installation volume, even for a remote state root."""
    storage = Storage(roots.repo_root)
    needs = [
        ("installer-local", install_volume, install_bytes),
        ("installer-report", report_root or roots.work_root, 16 * 1024**2),
    ]
    _, report = select_location(
        storage, [(roots.state_root, needs)], execute=True, protect=fixtures
    )
    print("installer_smoke_storage: " + json.dumps(report["locations"]), flush=True)
    with reserve(storage, needs):
        yield


@contextmanager
def build_storage(paths: Any, *, purpose: str, retain: bool) -> Iterator[None]:
    storage = Storage(paths.roots.repo_root)
    cache = paths.cargo_target_dir.parent
    succeeded = False
    with (
        reserve(storage, package_needs(paths.roots)),
        storage.use(cache, "package-cache", purpose=purpose),
        storage.use(paths.build_dir, "package-build", purpose=purpose, retain=retain) as record,
    ):
        try:
            yield
            succeeded = True
        finally:
            evidence = [
                paths.build_dir / "package-timings.json",
                paths.build_dir / "runtime-verification.json",
                paths.generated_config_dir / "build-identity.json",
                paths.generated_config_dir / "install-profile.json",
                paths.generated_config_dir / "guide-baseline.json",
            ]
            storage.archive(record, "passed" if succeeded else "failed", evidence)


def finalize(paths: Any, *, remove: bool) -> None:
    storage = Storage(paths.roots.repo_root)
    complete_build(storage, paths.build_dir, remove=remove, outcome="passed")
    maintain(
        storage,
        used=paths.roots.state_root,
        protect=frozenset({paths.cargo_target_dir.parent}),
    )
    # Existing success hook runs inside package_guard after publication and evidence capture.
    from release_retention import Retention

    retention = Retention(storage, paths.roots.releases_root)
    published = [
        r
        for r in retention.inventory()["objects"]
        if r.get("manifest", {}).get("build_id") == paths.build_id
    ]
    if len(published) > 1:
        raise ValueError("ambiguous published local-test build identity")
    if published:
        report = maintain_releases(paths.roots, Path(published[0]["path"]))
        print("local_test_retention: " + json.dumps(report, ensure_ascii=False))
        if report.get("failed"):
            raise RuntimeError(
                "installer published, but local-test maintenance failed; inspect report"
            )


def maintain_releases(roots: Any, directory: Path) -> dict[str, Any]:
    """Caller holds package_guard, including the release-root lock, after successful publication."""
    from release_retention import Retention

    retention = Retention(Storage(roots.repo_root), roots.releases_root)
    retention.register(directory, apply=True, locked=True)
    if not retention.state()["enabled"]:
        return {"enabled": False, "deleted": []}
    return retention.collect(retention.inventory(), locked=True)


def emit_plan(roots: PackageRoots, **kwargs: Any) -> None:
    result = package_plan(roots, **kwargs)
    result.pop("needs")
    print(json.dumps(result, ensure_ascii=False, indent=2))
