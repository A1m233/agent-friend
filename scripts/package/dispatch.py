"""Route management before dependency setup; preflight actual package writes."""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

from paths import resolve_package_roots
from source_checkout import OWNER_ENV, fetch_release_main, package_checkout, release_checkout
from storage_governance import preflight
from update_artifacts import SIGNING_ENV, TAURI_SECRETS
from windows_host import maybe_relay

ROOT = Path(__file__).resolve().parents[2]
MANAGEMENT = {"workspace-status", "workspace-gc", "workspace-adopt", "plan", "release-verify"}
MANAGEMENT.update(
    {
        "artifact-status",
        "artifact-configure",
        "artifact-adopt",
        "artifact-close-validation",
        "artifact-pin",
        "artifact-unpin",
        "artifact-gc",
        "artifact-retry",
    }
)
BUILD = {"runtime", "runtime-verify", "installer", "all", "installer-smoke-build"}


def _select_build_roots(args: list[str]) -> list[str]:
    # Resolve storage in the real host before checkout, pnpm and uv create large files.
    parser = argparse.ArgumentParser(add_help=False, allow_abbrev=False)
    parser.add_argument("--state-dir", type=Path)
    parser.add_argument("--releases-dir", type=Path)
    parser.add_argument("--reuse-build-id")
    parser.add_argument("--smoke-baseline-build-id")
    options, forwarded = parser.parse_known_args(args)
    roots = resolve_package_roots(
        ROOT, state_dir=options.state_dir, releases_dir=options.releases_dir
    )
    report = preflight(
        roots,
        purpose=args[0] if args else "all",
        reuse_build_id=options.reuse_build_id,
        baseline_build_id=options.smoke_baseline_build_id,
    )
    print("package_storage: " + json.dumps(report["paths"], ensure_ascii=True), flush=True)
    if options.reuse_build_id:
        forwarded.extend(["--reuse-build-id", options.reuse_build_id])
    if options.smoke_baseline_build_id:
        forwarded.extend(["--smoke-baseline-build-id", options.smoke_baseline_build_id])
    # A child receives absolute, fixed roots, even when running in a temporary checkout.
    return [
        *forwarded,
        "--state-dir",
        report["paths"]["state"],
        "--releases-dir",
        report["paths"]["releases"],
    ]


def main() -> int:
    # Signing uses dedicated file references. Never inherit inline Tauri secrets.
    for name in TAURI_SECRETS:
        os.environ.pop(name, None)
    args = sys.argv[1:]
    step = args[0] if args else "all"
    relayed = maybe_relay(args)
    if relayed is not None:
        return relayed
    if step in MANAGEMENT:
        return subprocess.call(
            [sys.executable, "-B", str(Path(__file__).with_name("manage.py")), *args], cwd=ROOT
        )
    help_only = "--help" in args or "-h" in args
    pin = None
    if step in BUILD and not help_only:
        if "--release" in args:
            if step == "installer-smoke-build" or {"--local-test", "--trusted-beta"} & set(args):
                raise RuntimeError("invalid stable release build intent")
            pin = fetch_release_main(ROOT)
        args = _select_build_roots(args)
    smoke = step in {"installer-smoke-build", "installer-smoke", "installer-smoke-verify"}
    if not help_only and (pin or smoke or (step in BUILD and "--local-test" in args)):
        with release_checkout(ROOT, pin) if pin else package_checkout(ROOT) as checkout:
            if step in {"all", "installer", "installer-smoke-build"}:
                pnpm = shutil.which("pnpm")
                if pnpm is None:
                    raise RuntimeError("pnpm is required for installer builds")
                install = [pnpm, "install", "--frozen-lockfile"]
                if "--offline" in args:
                    install.append("--offline")
                install_env = {k: v for k, v in os.environ.items() if k.upper() not in SIGNING_ENV}
                subprocess.run(install, cwd=checkout / "frontend", env=install_env, check=True)
            return _run_package(checkout, args)
    return _run_package(ROOT, args)


def _run_package(checkout: Path, args: list[str]) -> int:
    env = os.environ.copy()
    if checkout != ROOT:
        env["UV_PROJECT_ENVIRONMENT"] = str(checkout / ".venv")
        env[OWNER_ENV] = str(ROOT)
    else:
        env.pop(OWNER_ENV, None)
    return subprocess.call(
        [
            "uv",
            "run",
            "--project",
            str(checkout),
            "--group",
            "package",
            "--group",
            "memory-retrieval-benchmark",
            "python",
            str(checkout / "scripts" / "package" / "run.py"),
            *args,
        ],
        cwd=ROOT,
        env=env,
    )


if __name__ == "__main__":
    raise SystemExit(main())
