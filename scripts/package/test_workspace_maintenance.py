from __future__ import annotations

import json
import struct
import sys
from dataclasses import replace
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
import workspace_maintenance as helper
from install_contract import BuildIdentity, resolve_install_profile, write_payload_manifest


def _image(
    dll: bytes = b"KERNEL32.dll", *, dependent_load_flags: int = 0x800, extra_directory: int = 0
) -> bytes:
    """PE headers, one import descriptor and load config. This fixture is never run."""
    data = bytearray(0x800)
    data[:2] = b"MZ"
    struct.pack_into("<I", data, 0x3C, 0x80)
    data[0x80:0x84] = b"PE\0\0"
    struct.pack_into("<HHIIIHH", data, 0x84, 0x8664, 2, 0, 0, 0, 240, 0x22)
    optional = 0x98
    struct.pack_into("<H", data, optional, 0x20B)
    struct.pack_into("<I", data, optional + 16, 0x1000)
    struct.pack_into("<QII", data, optional + 24, 0x140000000, 0x1000, 0x200)
    struct.pack_into("<II", data, optional + 56, 0x3000, 0x200)
    struct.pack_into("<H", data, optional + 68, 3)
    struct.pack_into("<I", data, optional + 108, 16)
    directories = optional + 112
    struct.pack_into("<II", data, directories + 8, 0x2000, 40)  # imports
    struct.pack_into("<II", data, directories + 10 * 8, 0x2100, 0x100)  # load config
    if extra_directory:
        struct.pack_into("<II", data, directories + extra_directory * 8, 0x2200, 16)
    for i, (name, rva, offset, flags) in enumerate(
        ((b".text", 0x1000, 0x200, 0x60000020), (b".rdata", 0x2000, 0x400, 0x40000040))
    ):
        section = optional + 240 + i * 40
        struct.pack_into("<8sIIII", data, section, name, 0x200, rva, 0x200, offset)
        struct.pack_into("<I", data, section + 36, flags)
    struct.pack_into("<IIIII", data, 0x400, 0x2060, 0, 0, 0x2080, 0x20A0)
    data[0x480 : 0x480 + len(dll)] = dll
    for offset in (0x460, 0x4A0):
        struct.pack_into("<Q", data, offset, 0x20C0)
    data[0x4C2:0x4CD] = b"CloseHandle"
    struct.pack_into("<I", data, 0x500, 0x100)
    struct.pack_into("<H", data, 0x500 + 78, dependent_load_flags)
    return bytes(data)


def _identity() -> BuildIdentity:
    return BuildIdentity(
        1, "1.2.3", "build-a", "a" * 40, "b" * 64, False, "local-test", "ordinary", "production"
    )


def test_image_rejects_unqualified_dependencies_and_load_modes() -> None:
    pytest.importorskip("pefile")
    assert helper._image_policy(_image()) == {
        "machine": "amd64",
        "dependentLoadFlags": 0x800,
        "imports": ["kernel32.dll"],
    }
    for dll in (
        "bcrypt.dll",
        "netapi32.dll",
        "ole32.dll",
        "oleaut32.dll",
        "shell32.dll",
        "user32.dll",
    ):
        assert helper._image_policy(_image(dll.encode("ascii")))["imports"] == [dll]
    for data, message in (
        (_image(b"imm32.dll"), "unreviewed.*imports"),
        (_image(b"VCRUNTIME140.dll"), "unreviewed.*imports"),
        (_image(b"api-ms-win-crt-heap-l1-1-0.dll"), "unreviewed.*imports"),
        (_image(b"other.dll"), "unreviewed.*imports"),
        (_image(dependent_load_flags=0), "restricted to System32"),
        (_image(extra_directory=13), "DELAY_IMPORT"),
        (_image(extra_directory=14), "COM_DESCRIPTOR"),
    ):
        with pytest.raises(ValueError, match=message):
            helper._image_policy(data)


def test_manifest_allows_only_self_contained_ordinary_startup() -> None:
    header = b'<assembly xmlns="urn:schemas-microsoft-com:asm.v1">'
    helper._verify_manifest(header + b"<description>fixture</description></assembly>")
    for element in (
        b"<dependency><dependentAssembly/></dependency>",
        b'<file name="support.dll"/>',
        b'<trustInfo><requestedExecutionLevel level="requireAdministrator"/></trustInfo>',
    ):
        with pytest.raises(ValueError, match="manifest"):
            helper._verify_manifest(header + element + b"</assembly>")


def test_staged_bytes_and_qualification_survive_payload_reuse(tmp_path, monkeypatch) -> None:
    pytest.importorskip("pefile")
    target = tmp_path / "cargo"
    output = target / helper.TARGET / "release" / helper.EXE
    payload = tmp_path / "payload"
    runtime = payload / "runtime"
    runtime.mkdir(parents=True)
    image = _image()
    identity = _identity()

    def fake_cargo(argv, *, cwd, env, check):
        assert cwd == tmp_path and check
        assert argv[:2] == ["cargo", "rustc"] and "--locked" in argv and "--offline" in argv
        assert argv[argv.index("--bin") + 1] == helper.BIN
        assert argv[argv.index("--target-dir") + 1] == str(target)
        assert argv[argv.index("--") + 1 :] == [
            "-C",
            "target-feature=+crt-static",
            "-C",
            "link-arg=/DEPENDENTLOADFLAG:0x800",
        ]
        assert helper.HOST_ENV not in env
        assert env["AGENT_FRIEND_WORKSPACE_MAINTENANCE_ONLY"] == "1"
        assert json.loads(env["AGENT_FRIEND_BUILD_IDENTITY_JSON"]) == identity.to_json_dict()
        assert (
            json.loads(env["AGENT_FRIEND_INSTALL_PROFILE_JSON"])
            == resolve_install_profile(identity.profile_id).to_json_dict()
        )
        output.parent.mkdir(parents=True)
        output.write_bytes(image)

    monkeypatch.setattr(helper.subprocess, "run", fake_cargo)
    executable = helper.stage_workspace_maintenance(
        repo_root=tmp_path,
        target_dir=target,
        destination=runtime / helper.DIRECTORY,
        identity=identity,
        env={helper.HOST_ENV: "untrusted", "AGENT_FRIEND_INSTALL_PROFILE_JSON": "untrusted"},
        offline=True,
    )
    assert executable.read_bytes() == image
    write_payload_manifest(payload, identity)
    assert helper.workspace_maintenance_for_host(payload, identity) == (executable.resolve(), image)
    host = tmp_path / "desktop.exe"
    host.write_bytes(b"unrelated host image")
    with pytest.raises(RuntimeError, match="does not contain"):
        helper.verify_workspace_helper_embedding(host, image)
    host.write_bytes(b"host prefix" + image + b"host suffix")
    helper.verify_workspace_helper_embedding(host, image)
    with pytest.raises(RuntimeError, match="identity mismatch"):
        helper.workspace_maintenance_for_host(payload, replace(identity, build_id="build-b"))
    sidecar = executable.with_name(helper.EXE + ".manifest")
    sidecar.touch()
    with pytest.raises(RuntimeError, match="unexpected files"):
        helper.workspace_maintenance_for_host(payload, identity)
    sidecar.unlink()
    changed = bytearray(image)
    changed[0x200] ^= 1
    executable.write_bytes(changed)
    with pytest.raises(RuntimeError, match="hash mismatch"):
        helper.workspace_maintenance_for_host(payload, identity)
    executable.write_bytes(image)
    metadata = executable.with_name(helper.METADATA)
    stale = json.loads(metadata.read_bytes())
    stale["buildIdentity"]["buildId"] = "older-build"
    metadata.write_text(json.dumps(stale), encoding="utf-8")
    # Even a fresh inventory over this inconsistent pair cannot qualify it.
    write_payload_manifest(payload, identity)
    with pytest.raises(RuntimeError, match="qualification metadata mismatch"):
        helper.workspace_maintenance_for_host(payload, identity)
