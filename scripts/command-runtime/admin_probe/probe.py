"""Developer entry point for the managed-workspace administrator boundary."""

from __future__ import annotations

import argparse
import json
import os
from contextlib import ExitStack
from datetime import UTC, datetime
from pathlib import Path
from typing import Any


def main(argv: list[str], resolve_backend: Any) -> int:
    os.environ["LITELLM_LOCAL_MODEL_COST_MAP"] = "True"
    parser = argparse.ArgumentParser(prog="command-runtime workspace-admin-probe")
    parser.add_argument(
        "--case",
        choices=("preflight", "pins", "prepare-install", "prepare-fixture", "run-fixture"),
        default="preflight",
    )
    parser.add_argument("--report", required=True, type=Path, help="New evidence file")
    parser.add_argument("--smoke-build-report", type=Path)
    parser.add_argument("--release-sha256", help="release.json digest retained at candidate build")
    parser.add_argument("--capability", choices=("count", "read", "delete"))
    parser.add_argument("--fixture-id", help="UUID from prepare-fixture")
    parser.add_argument("--expect", choices=("applied", "declined-elevation", "declined-plan"))
    args = parser.parse_args(argv)
    if bool(args.smoke_build_report) != bool(args.release_sha256):
        parser.error("--smoke-build-report and --release-sha256 must be supplied together")
    if args.case not in {"preflight", "pins"} and not args.smoke_build_report:
        parser.error("this case requires a pinned installer-smoke candidate")
    if args.case == "pins" and args.smoke_build_report:
        parser.error("pins uses its own disposable fixture")
    if (args.case == "prepare-fixture") != bool(args.capability):
        parser.error("--capability is required only for prepare-fixture")
    if args.case == "run-fixture":
        if not args.fixture_id or not args.expect:
            parser.error("run-fixture requires --fixture-id and --expect")
    elif args.fixture_id or args.expect:
        parser.error("--fixture-id and --expect are only accepted by run-fixture")
    result: dict[str, Any] = {
        "schema_version": 1,
        "case": args.case,
        "status": "incomplete",
        "observed_at": datetime.now(UTC).isoformat(),
        "elevation_requested": False,
    }
    with args.report.open("x", encoding="utf-8") as stream:
        try:
            if os.name != "nt":
                result["status"] = "not_applicable"
            elif args.case == "pins":
                from .pins import qualify

                qualify(resolve_backend(), result)
            else:
                from installer_smoke import _windows_paths
                from workspace_probe.worker import Native

                from .bootstrap import ancestry, candidate

                native = Native()
                actor = native.actor()
                if actor["restricted"] or actor["elevated"]:
                    raise ValueError("qualify from the ordinary non-elevated account")
                paths = _windows_paths()
                with ExitStack() as stack:
                    known = ancestry(
                        [paths["install"], paths["data"]], stack=stack, sid=actor["sid"]
                    )
                    result["known_folders"] = known
                    if args.smoke_build_report:
                        image, data = stack.enter_context(
                            candidate(
                                args.smoke_build_report,
                                args.release_sha256,
                                result,
                                native=native,
                                host_sid=actor["sid"],
                                install_fresh=args.case == "prepare-install",
                            )
                        )
                        if args.case == "prepare-fixture":
                            from .scenario import prepare

                            prepare(resolve_backend(), data, args.capability, result)
                        elif args.case == "run-fixture":
                            from .scenario import launch

                            launch(image, data, args.fixture_id, args.expect, result)
                        else:
                            result["status"] = "candidate_preflight_passed"
                    else:
                        result["status"] = "locations_observed"
        except Exception as error:
            result.update(status="failed", error=str(error)[:512])
        finally:
            json.dump(result, stream, ensure_ascii=False, indent=2)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
    print(json.dumps({"status": result["status"], "report": str(args.report)}))
    return int(result["status"] == "failed")
