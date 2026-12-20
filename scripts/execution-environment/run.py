"""Prepare product-owned Windows execution dependencies outside the checkout."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
from contextlib import nullcontext
from pathlib import Path

import portalocker
from agent.computer_use.vendor import source_payload

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts" / "package"))

from vendor import cua_driver, managed_python, native_tools  # noqa: E402


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("action", choices=("prepare", "verify", "smoke"))
    parser.add_argument("--offline", action="store_true")
    parser.add_argument("--dev-storage", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.dev_storage and args.action != "prepare":
        parser.error("--dev-storage requires prepare")
    if os.name != "nt":
        raise SystemExit("Packaged execution dependencies currently support Windows x64 only")
    identity = hashlib.sha256(
        managed_python.LOCK_PATH.read_bytes() + native_tools.LOCK_PATH.read_bytes()
    ).hexdigest()
    cache = (
        Path(os.environ["LOCALAPPDATA"]) / "agent-friend" / "dev-cache" / "execution-environment"
    )
    destination = cache / identity
    driver = source_payload(destination)
    cache.mkdir(parents=True, exist_ok=True)
    with portalocker.Lock(str(cache / f"{identity}.lock"), timeout=300):
        if args.action == "prepare":
            python_needed = not (destination / "python").exists()
            native_needed = not (destination / "native").exists()
            driver_needed = not driver.exists()
            if args.dev_storage:
                sys.path.insert(0, str(ROOT / "scripts/dev"))
                from dependency_storage import prepare_dependency

                reservation = prepare_dependency(
                    ROOT, cache, python=python_needed, native=native_needed, driver=driver_needed
                )
            else:
                reservation = nullcontext()
            with reservation:
                if python_needed:
                    managed_python.stage_for_package(
                        ROOT,
                        destination / "python",
                        cache_base=cache,
                        offline=args.offline,
                    )
                if native_needed or not args.dev_storage:
                    native_tools.stage_for_package(
                        destination / "native",
                        cache_base=cache,
                        offline=args.offline,
                    )
                if driver_needed:
                    try:
                        cua_driver.stage_for_package(
                            driver, cache_base=destination, offline=args.offline
                        )
                    except (OSError, RuntimeError) as error:
                        if not args.dev_storage:
                            raise
                        print(
                            f"Cua Driver unavailable ({error}). Computer use disabled. "
                            "Retry scripts/execution-environment/run.ps1 prepare.",
                            file=sys.stderr,
                        )
        managed_python.verify_prepared(destination / "python")
        native_tools.verify(destination / "native")
        if driver.exists() or not args.dev_storage:
            cua_driver.verify(driver)
    if args.action == "smoke":
        import runtime_entry

        os.environ["AGENT_FRIEND_EXECUTION_ENVIRONMENT_ROOT"] = str(destination)
        details = runtime_entry._smoke_managed_execution_environment()
        details["computer_use_driver"] = runtime_entry._smoke_computer_driver()
        print(json.dumps(details))
    else:
        print(destination)


if __name__ == "__main__":
    main()
