"""Transfer only the installed first-chat probe to the same user's desktop session."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import traceback
from pathlib import Path
from uuid import UUID, uuid4

from startup_evidence import ROOT

PACKAGE = ROOT / "scripts/package"
sys.path.insert(0, str(PACKAGE))

from windows_host import MARKER, _follow, _write_json  # noqa: E402
from windows_shell_paths import SmokePathRedirection, verify_smoke_environment  # noqa: E402


def maybe_relay(args) -> int | None:
    if sys.platform != "win32":
        return None
    try:
        verify_smoke_environment()
    except SmokePathRedirection:
        if os.environ.get(MARKER):
            raise RuntimeError("first-chat normal host is still redirected") from None
    else:
        return None

    from paths import resolve_package_roots

    worktree = (args.candidate_worktree or ROOT).resolve(strict=True)
    roots = resolve_package_roots(worktree, state_dir=args.state_dir)
    token = uuid4().hex
    directory = roots.work_root / "host-runs" / token
    directory.mkdir(parents=True, exist_ok=False)
    directory = directory.resolve(strict=True)
    request = directory / "request.json"
    task_args = [
        "first-chat",
        "--installer",
        str(args.installer.resolve(strict=True)),
        "--candidate-worktree",
        str(worktree),
        "--state-dir",
        str(roots.state_root),
        "--repeats",
        str(args.repeats),
        "--artifacts",
        str(args.artifacts.resolve()),
        "--output",
        str(args.output.resolve()),
    ]
    if args.check_optimistic:
        task_args.append("--check-optimistic")
    if args.check_recovery:
        task_args.append("--check-recovery")
    if args.check_migration:
        task_args.append("--check-migration")
    if args.check_service_recovery:
        task_args.append("--check-service-recovery")
    _write_json(request, {"token": token, "args": task_args})
    print(f"first-chat normal desktop host: {directory}", flush=True)
    subprocess.run(
        [
            str(Path(os.environ["SYSTEMROOT"]) / "System32/WindowsPowerShell/v1.0/powershell.exe"),
            "-NoProfile",
            "-File",
            str(PACKAGE / "windows_host.ps1"),
            "-Python",
            sys.executable,
            "-Worker",
            str(Path(__file__).resolve()),
            "-Request",
            str(request),
        ],
        check=True,
        creationflags=subprocess.CREATE_NO_WINDOW,
    )
    return _follow(directory, token)


def worker(request: Path) -> int:
    value = json.loads(request.read_bytes())
    token = value["token"]
    directory = request.resolve(strict=True).parent
    args = value["args"]
    if (
        UUID(token).hex != token
        or directory.name != token
        or request.name != "request.json"
        or not isinstance(args, list)
        or not all(isinstance(s, str) for s in args)
        or args[:1] != ["first-chat"]
    ):
        raise ValueError("unexpected first-chat host request")
    _write_json(directory / "started.json", {"pid": os.getpid(), "token": token})
    result = 1
    with (directory / "output.log").open("xb") as output:
        try:
            verify_smoke_environment()
            env = dict(os.environ, **{MARKER: "1", "PYTHONIOENCODING": "utf-8"})
            result = subprocess.call(
                [sys.executable, "-u", "-B", str(ROOT / "scripts/startup-profile/run.py"), *args],
                cwd=ROOT,
                env=env,
                stdout=output,
                stderr=subprocess.STDOUT,
                creationflags=subprocess.CREATE_NO_WINDOW,
            )
        except Exception:
            output.write(traceback.format_exc().encode())
        finally:
            output.flush()
            _write_json(directory / "result.json", {"token": token, "exitCode": result})
    return result


if __name__ == "__main__":
    if len(sys.argv) != 3 or sys.argv[1] != "--worker":
        raise SystemExit("Use scripts/startup-profile/run.ps1 first-chat")
    raise SystemExit(worker(Path(sys.argv[2])))
