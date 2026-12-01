"""Build the command used to verify one Windows sandbox access mode."""

from pathlib import Path


def prepare_probe_command(workdir: Path, system_root: Path, *, writable: bool) -> tuple[str, ...]:
    script = workdir / "af-sandbox-probe.cmd"
    check_write = (
        "if not exist af-probe-write.txt exit /b 29"
        if writable
        else "if exist af-probe-write.txt exit /b 30"
    )
    # CMD can treat the rest of an &-joined command as the body of IF. Keep the
    # success evidence on separate lines and pass only a fixed filename to /C.
    script.write_text(
        "@echo off\n"
        "echo proof>af-probe-write.txt 2>nul\n"
        f"{check_write}\n"
        "echo agent-friend-sandbox-ready\n"
        'if not defined SystemRoot set "SystemRoot=%WINDIR%"\n'
        '"%SystemRoot%\\System32\\whoami.exe"\n',
        encoding="ascii",
        newline="\r\n",
    )
    return (str(system_root / "System32" / "cmd.exe"), "/D", "/C", rf".\{script.name}")
