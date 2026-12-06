"""Build and qualify the fixed Windows workspace maintenance image without executing it."""

from __future__ import annotations

import mmap
import stat
import subprocess
from pathlib import Path
from typing import Any
from xml.etree import ElementTree

from install_contract import (
    BuildIdentity,
    canonical_json_bytes,
    read_payload_manifest,
    resolve_install_profile,
    sha256_bytes,
    write_canonical_json,
)

BIN = "agent-friend-workspace-maintenance"
EXE = BIN + ".exe"
METADATA = BIN + ".identity.json"
DIRECTORY = "workspace-maintenance"
HOST_ENV = "AGENT_FRIEND_WORKSPACE_MAINTENANCE_HELPER_PATH"
TARGET = "x86_64-pc-windows-msvc"
SYSTEM32_ONLY = 0x800

# Reviewed native Windows dependencies of this helper and the Rust standard library.
# Do not infer trust from a DLL's filename pattern or its presence on the build machine.
SYSTEM_IMPORTS = {
    "advapi32.dll",
    "api-ms-win-core-synch-l1-2-0.dll",
    "bcrypt.dll",  # BCryptGenRandom for the native broker's random challenge.
    "bcryptprimitives.dll",
    "kernel32.dll",
    "netapi32.dll",  # Local sandbox account and group membership.
    "ntdll.dll",
    "ole32.dll",  # Release the Windows known-folder buffer.
    "oleaut32.dll",  # GetErrorInfo in the Windows bindings' error path.
    "shell32.dll",  # Shell elevation and known-folder lookup.
    "user32.dll",  # Validate the chat window used to present the broker's UAC request.
}


def _verify_manifest(data: bytes) -> None:
    root = ElementTree.fromstring(data)
    if root.tag != "{urn:schemas-microsoft-com:asm.v1}assembly":
        raise ValueError("unexpected workspace helper application manifest")
    for node in root.iter():
        name = node.tag.rsplit("}", 1)[-1]
        if name not in {
            "assembly",
            "assemblyIdentity",
            "description",
            "trustInfo",
            "security",
            "requestedPrivileges",
            "requestedExecutionLevel",
            "compatibility",
            "application",
            "supportedOS",
        }:
            raise ValueError(f"unreviewed workspace helper manifest element: {name}")
        if name == "requestedExecutionLevel" and (
            node.get("level") != "asInvoker" or node.get("uiAccess", "false") != "false"
        ):
            raise ValueError("unexpected workspace helper manifest execution level")


def _image_policy(data: bytes) -> dict[str, Any]:
    # pefile is in the Windows packaging group's locked PyInstaller dependency closure.
    import pefile

    with pefile.PE(data=data, fast_load=True) as pe:
        if (
            pe.FILE_HEADER.Machine != pefile.MACHINE_TYPE["IMAGE_FILE_MACHINE_AMD64"]
            or pe.OPTIONAL_HEADER.Magic != pefile.OPTIONAL_HEADER_MAGIC_PE_PLUS
            or not pe.FILE_HEADER.Characteristics & 0x0002  # IMAGE_FILE_EXECUTABLE_IMAGE
            or pe.FILE_HEADER.Characteristics & 0x2000  # IMAGE_FILE_DLL
        ):
            raise ValueError("workspace helper must be a native x64 Windows executable")
        tables = pe.OPTIONAL_HEADER.DATA_DIRECTORY
        if len(tables) <= pefile.DIRECTORY_ENTRY["IMAGE_DIRECTORY_ENTRY_COM_DESCRIPTOR"]:
            raise ValueError("incomplete workspace helper PE directory table")
        for kind in ("BOUND_IMPORT", "DELAY_IMPORT", "COM_DESCRIPTOR"):
            entry = tables[pefile.DIRECTORY_ENTRY["IMAGE_DIRECTORY_ENTRY_" + kind]]
            if entry.VirtualAddress or entry.Size:
                raise ValueError(f"unexpected workspace helper PE directory: {kind}")
        pe.parse_data_directories(
            directories=[
                pefile.DIRECTORY_ENTRY["IMAGE_DIRECTORY_ENTRY_" + name]
                for name in ("IMPORT", "LOAD_CONFIG", "RESOURCE")
            ]
        )
        if pe.get_warnings():
            raise ValueError(f"workspace helper PE inspection was incomplete: {pe.get_warnings()}")
        config = getattr(pe, "DIRECTORY_ENTRY_LOAD_CONFIG", None)
        if config is None or getattr(config.struct, "DependentLoadFlags", None) != SYSTEM32_ONLY:
            raise ValueError("workspace helper dependencies must be restricted to System32")
        imports = sorted(
            {
                entry.dll.decode("ascii").lower()
                for entry in getattr(pe, "DIRECTORY_ENTRY_IMPORT", ())
            }
        )
        unknown = sorted(set(imports) - SYSTEM_IMPORTS)
        if not imports or unknown:
            raise ValueError(f"missing or unreviewed workspace helper imports: {unknown!r}")
        resources = getattr(pe, "DIRECTORY_ENTRY_RESOURCE", None)
        resource_table = tables[pefile.DIRECTORY_ENTRY["IMAGE_DIRECTORY_ENTRY_RESOURCE"]]
        if (resource_table.VirtualAddress or resource_table.Size) and resources is None:
            raise ValueError("unreadable workspace helper resource directory")
        for kind in resources.entries if resources is not None else ():
            if kind.id == pefile.RESOURCE_TYPE["RT_MANIFEST"]:
                for resource in kind.directory.entries:
                    for language in resource.directory.entries:
                        info = language.data.struct
                        _verify_manifest(pe.get_data(info.OffsetToData, info.Size))
    return {"machine": "amd64", "dependentLoadFlags": SYSTEM32_ONLY, "imports": imports}


def _metadata(data: bytes, identity: BuildIdentity) -> dict[str, Any]:
    return {
        "schemaVersion": 1,
        "buildIdentity": identity.to_json_dict(),
        "file": EXE,
        "size": len(data),
        "sha256": sha256_bytes(data),
        "pe": _image_policy(data),
    }


def stage_workspace_maintenance(
    *,
    repo_root: Path,
    target_dir: Path,
    destination: Path,
    identity: BuildIdentity,
    env: dict[str, str],
    offline: bool,
) -> Path:
    build_env = dict(env)
    build_env.pop(HOST_ENV, None)
    build_env["AGENT_FRIEND_WORKSPACE_MAINTENANCE_ONLY"] = "1"
    build_env["AGENT_FRIEND_BUILD_IDENTITY_JSON"] = (
        canonical_json_bytes(identity.to_json_dict()).decode().strip()
    )
    build_env["AGENT_FRIEND_INSTALL_PROFILE_JSON"] = (
        canonical_json_bytes(resolve_install_profile(identity.profile_id).to_json_dict())
        .decode()
        .strip()
    )
    subprocess.run(
        [
            "cargo",
            "rustc",
            "--locked",
            *(["--offline"] if offline else []),
            "--release",
            "--bin",
            BIN,
            "--target",
            TARGET,
            "--manifest-path",
            str(repo_root / "frontend/src-tauri/Cargo.toml"),
            "--target-dir",
            str(target_dir),
            "--",
            "-C",
            "target-feature=+crt-static",
            "-C",
            "link-arg=/DEPENDENTLOADFLAG:0x800",
        ],
        cwd=repo_root,
        env=build_env,
        check=True,
    )
    source = target_dir / TARGET / "release" / EXE
    if source.with_name(EXE + ".manifest").exists():
        raise ValueError("workspace helper has an external application manifest")
    data = source.read_bytes()
    metadata = _metadata(data, identity)
    destination.mkdir()
    executable = destination / EXE
    executable.write_bytes(data)
    write_canonical_json(destination / METADATA, metadata)
    return executable


def workspace_maintenance_for_host(payload: Path, identity: BuildIdentity) -> tuple[Path, bytes]:
    """Bind the exact two packaged files to both this build and its (possibly reused) payload."""
    directory = payload / "runtime" / DIRECTORY
    exe = directory / EXE
    metadata = directory / METADATA
    if not directory.is_dir():
        raise RuntimeError("workspace maintenance helper is missing; rebuild the runtime")
    for path in (payload, directory.parent, directory, exe, metadata):
        info = path.lstat()
        if (
            stat.S_ISLNK(info.st_mode)
            or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
        ):
            raise RuntimeError(f"unexpected reparse point in workspace helper payload: {path.name}")
    if {p.name for p in directory.iterdir()} != {EXE, METADATA}:
        raise RuntimeError("unexpected files in the workspace maintenance helper payload")
    manifest = read_payload_manifest(payload / "payload-manifest.json")
    if manifest.profile_id != identity.profile_id or manifest.build_identity_sha256 != sha256_bytes(
        canonical_json_bytes(identity.to_json_dict())
    ):
        raise RuntimeError("workspace maintenance helper payload build identity mismatch")
    data = exe.read_bytes()
    facts = metadata.read_bytes()
    for path, content in ((exe, data), (metadata, facts)):
        relative = path.relative_to(payload).as_posix()
        entries = [item for item in manifest.files if item.path.casefold() == relative.casefold()]
        if (
            len(entries) != 1
            or entries[0].size != len(content)
            or entries[0].sha256 != sha256_bytes(content)
        ):
            raise RuntimeError(f"workspace maintenance helper payload hash mismatch: {path.name}")
    if facts != canonical_json_bytes(_metadata(data, identity)):
        raise RuntimeError("workspace maintenance helper qualification metadata mismatch")
    return exe.resolve(strict=True), data


def verify_workspace_helper_embedding(host: Path, qualified_image: bytes) -> None:
    # Verify the bytes accepted before Cargo started, including after a cached or reused build.
    with host.open("rb") as app, mmap.mmap(app.fileno(), 0, access=mmap.ACCESS_READ) as image:
        if not qualified_image or image.find(qualified_image) < 0:
            raise RuntimeError("built desktop host does not contain the qualified workspace helper")
