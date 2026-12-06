"""Independent, read-only qualification of the installed installer-smoke desktop image."""

from __future__ import annotations

import hashlib
import json
import re
import shutil
import struct
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from dataclasses import asdict
from pathlib import Path
from typing import Any

from install_contract import (
    INSTALLER_SMOKE_PROFILE,
    ActiveInstallReceipt,
    payload_install_relative_path,
    read_build_identity,
)
from installer_smoke import (
    _read_registered_install,
    _run_installer,
    _smoke_disk_preflight,
    _windows_paths,
)
from native_symbols import _safe_child
from paths import create_build_paths, native_symbols_dir, resolve_package_roots
from releases import sha256, validate_release_directory
from workspace_maintenance import verify_workspace_helper_embedding, workspace_maintenance_for_host

PROFILE = INSTALLER_SMOKE_PROFILE
REPO = Path(__file__).resolve().parents[3]
TRUSTED_INSTALLER = "S-1-5-80-956008885-3418522649-1831038044-1853292631-2271478464"
TRUSTED = {"S-1-5-18": "system", "S-1-5-32-544": "administrators", TRUSTED_INSTALLER: "servicing"}


def principal(sid: str, host: str) -> str:
    if sid == host:
        return "host"
    return TRUSTED.get(sid, "other-" + hashlib.sha256(sid.encode()).hexdigest()[:12])


def ace_sid(ace: bytes) -> str:
    if len(ace) < 16 or ace[8] != 1 or len(ace) != 16 + ace[9] * 4:
        raise ValueError("unsupported security descriptor")
    parts = struct.unpack_from("<" + "I" * ace[9], ace, 16)
    return "S-" + "-".join(str(v) for v in (1, int.from_bytes(ace[10:16], "big"), *parts))


def describe(
    owner: str, control: int, aces: list[bytes], host: str, *, leaf: bool
) -> dict[str, Any]:
    # The independent probe must never certify an image that the shipping guard rejects.
    prohibited = 0x500D0156 if leaf else 0x500C0040
    rows = []
    for ace in aces:
        kind, flags, size, mask = struct.unpack_from("<BBHI", ace)
        if size != len(ace):
            raise ValueError("inconsistent ACE size")
        who = principal(ace_sid(ace), host) if kind in (0, 1) else "unclassified"
        untrusted = who == "unclassified" or who.startswith("other-")
        refusal = not flags & 8 and (
            kind not in (0, 1) or (kind == 0 and untrusted and bool(mask & prohibited))
        )
        rows.append(
            {"kind": kind, "flags": flags, "mask": hex(mask), "principal": who, "refused": refusal}
        )
    owner_role = principal(owner, host)
    return {
        "owner": owner_role,
        "control": hex(control),
        "aces": rows,
        "qualified": not owner_role.startswith("other-") and not any(a["refused"] for a in rows),
    }


def ancestry(
    paths: list[Path], *, stack: ExitStack, sid: str, shared: bool = False
) -> dict[str, Any]:
    """Pin existing real ancestors, then inspect security on those exact handles."""
    from agent.session_workspaces import native

    result: dict[str, Any] = {}
    pins: dict[Path, native.PinnedObject] = {}
    directories = {p for path in paths for p in (*path.parents, path)}
    for path in sorted(directories, key=lambda p: (len(p.parts), str(p))):
        label = str(path)
        try:
            if path.parent == path:
                top = stack.enter_context(native.pin_root(path))
                pinned = stack.enter_context(
                    native.pin_relative(top, ".", directory=True, access="inspect")
                )
            elif path.parent not in pins:
                result[label] = {"exists": False}
                continue
            else:
                pinned = stack.enter_context(
                    native.pin_relative(
                        pins[path.parent],
                        path.name,
                        directory=True,
                        access="attest" if path in paths and not shared else "inspect",
                    )
                )
        except FileNotFoundError:
            result[label] = {"exists": False}
            continue
        pins[path] = pinned
        security = native.read_descriptor(pinned)
        result[label] = {
            "exists": True,
            "binding": asdict(pinned.binding),
            **describe(
                security.owner, security.control, list(security.entries), sid, leaf=path in paths
            ),
        }
    return result


def require_qualified(rows: dict[str, Any]) -> None:
    if any(not item.get("exists") or not item.get("qualified") for item in rows.values()):
        raise ValueError("workspace_admin_bootstrap_location_unqualified")


def installed_shell_receipt(path: Path) -> ActiveInstallReceipt:
    value = json.loads(path.read_bytes())
    if not isinstance(value, dict):
        raise ValueError("active install receipt must be an object")
    # Rust's installed-shell receipt carries optional informational version history.
    # The package contract owns validation of every remaining field.
    value.pop("versionHistory", None)
    return ActiveInstallReceipt.from_json_dict(value)


def nsis_shell_digest(archive: Path, image: dict[str, Any], cli: str) -> str:
    """Derive the installed bytes from the pinned, unsigned Tauri NSIS input."""
    import pefile

    if cli != "2.11.2":
        raise ValueError("unqualified NSIS bundler version")
    source = _safe_child(archive, image["name"]).read_bytes()
    if len(source) != image["size"] or hashlib.sha256(source).hexdigest() != image["sha256"]:
        raise ValueError("archived shell content differs from symbol manifest")
    marker = b"__TAURI_BUNDLE_TYPE_VAR_UNK"
    index = source.find(marker)
    if index < 0 or source.find(marker, index + 1) != -1:
        raise ValueError("expected one original Tauri bundle marker")
    with pefile.PE(data=source, fast_load=True) as pe:
        security = pe.OPTIONAL_HEADER.DATA_DIRECTORY[
            pefile.DIRECTORY_ENTRY["IMAGE_DIRECTORY_ENTRY_SECURITY"]
        ]
        if (
            pe.FILE_HEADER.Machine != 0x8664
            or pe.OPTIONAL_HEADER.Magic != 0x20B
            or security.VirtualAddress
            or security.Size
        ):
            raise ValueError("expected an unsigned x64 installer-smoke shell")
        sections = [
            s
            for s in pe.sections
            if s.PointerToRawData <= index < s.PointerToRawData + s.SizeOfRawData
        ]
        if len(sections) != 1:
            raise ValueError("Tauri marker outside a unique image section")
        section = sections[0]
        if (
            section.Name.rstrip(b"\0") != b".rdata"
            or section.Characteristics & 0xE0000040 != 0x40000040
            or index + len(marker)
            > section.PointerToRawData + min(section.SizeOfRawData, section.Misc_VirtualSize)
        ):
            raise ValueError("Tauri marker outside read-only initialized data")
    # Tauri bundler 2.11.2 replaces this exact tag while it includes the executable
    # in NSIS, then restores UNK in the build output. No installed bytes are inputs.
    return hashlib.sha256(source.replace(marker, b"__TAURI_BUNDLE_TYPE_VAR_NSS", 1)).hexdigest()


@contextmanager
def candidate(
    build_report: Path,
    release_sha: str,
    facts: dict[str, Any],
    *,
    native: Any,
    host_sid: str,
    install_fresh: bool = False,
) -> Iterator[tuple[Path, Path]]:
    """A release digest retained at build time binds the shell independently of the installation."""
    if not re.fullmatch("[0-9a-f]{64}", release_sha):
        raise ValueError("expected the release.json SHA-256 recorded by the build operator")
    roots = resolve_package_roots(REPO)
    report = json.loads(build_report.read_text(encoding="utf-8"))
    if (
        report.get("kind") != "installer-smoke-build"
        or report.get("profileId") != PROFILE.profile_id
    ):
        raise ValueError("expected an installer-smoke build report")
    relative = Path(report["candidate"]["installerRelative"])
    installer = (roots.releases_root / relative).resolve(strict=True)
    installer.relative_to(roots.releases_root.resolve(strict=True))
    release_path = installer.parent / "release.json"
    pinned_release = release_path.read_bytes()
    if hashlib.sha256(pinned_release).hexdigest() != release_sha:
        raise ValueError("candidate does not match independently retained release digest")
    release = validate_release_directory(
        installer.parent, formal=False, releases_root=roots.releases_root
    )
    if release != json.loads(pinned_release) or release["installer"]["name"] != installer.name:
        raise ValueError("candidate filename or release content changed")
    build = release["build_id"]
    if (release["profile_id"], build, release["installer"]["sha256"]) != (
        PROFILE.profile_id,
        report["candidate"]["buildId"],
        report["candidate"]["installerSha256"],
    ) or release.get("installer_verification") != report.get("verificationInputs"):
        raise ValueError("installer-smoke candidate identity mismatch")
    symbols = native_symbols_dir(roots.releases_root, profile=PROFILE.profile_id, build_id=build)
    symbols_file = symbols / "symbols.json"
    symbol_bytes = symbols_file.read_bytes()
    if hashlib.sha256(symbol_bytes).hexdigest() != release["native_symbols"]["sha256"]:
        raise ValueError("native symbols digest mismatch")
    modules = json.loads(symbol_bytes)["modules"]
    if len(modules) != 1 or modules[0]["role"] != "desktop-shell":
        raise ValueError("expected one desktop shell")
    expected = nsis_shell_digest(symbols, modules[0]["image"], release["toolchain"]["tauri_cli"])

    paths = _windows_paths()
    installed = paths["install"]
    image = installed / f"{PROFILE.main_binary_name}.exe"
    with ExitStack() as stack:
        if install_fresh:
            from .installation import create_fresh_roots

            baseline = (
                create_build_paths(roots, build_id=report["baseline"]["buildId"]).payload_stage
                / "runtime"
            )
            staged = create_build_paths(roots, build_id=build).payload_stage
            if not baseline.is_dir() or not staged.is_dir():
                raise ValueError("standard smoke payload inputs are unavailable for disk preflight")
            facts["disk"] = _smoke_disk_preflight(
                baseline_runtime=baseline,
                candidate_payload=staged,
                installer=installer,
                available_bytes=shutil.disk_usage(paths["local"]).free,
            )
            create_fresh_roots(paths, stack, native, host_sid)
            from agent.session_workspaces import native as handles

            source_root = stack.enter_context(handles.pin_root(installer.parent))
            stack.enter_context(
                handles.pin_relative(source_root, installer.name, directory=False, access="attest")
            )
            if sha256(installer) != release["installer"]["sha256"]:
                raise ValueError("installer bytes no longer match the retained candidate")
            facts["install_result"] = _run_installer(installer).returncode
            if facts["install_result"] != 0:
                raise RuntimeError("fresh isolated installer failed")
        registrations = _read_registered_install()
        if (Path(registrations["root"]), Path(registrations["location"])) != (installed, installed):
            raise ValueError(
                "installer-smoke registration does not match its default isolated root"
            )
        rows = ancestry([installed, paths["data"]], stack=stack, sid=host_sid)
        facts["install_ancestry"] = rows
        require_qualified(rows)
        handle, binding = stack.enter_context(native.pinned(image, 0x20001, False, share=1))
        owner, _, ctl, _, aces = native.raw_parts(handle)
        leaf = describe(owner, ctl, aces, host_sid, leaf=True)
        if not leaf["qualified"] or sha256(image) != expected:
            raise ValueError("installed shell security or hash mismatch")
        # The launcher uses a System32-only cwd and PATH. App-local code and loader
        # redirection would require their own independently bound build artifacts.
        for entry in installed.iterdir():
            if entry.suffix.lower() in {".dll", ".manifest", ".config", ".local"}:
                raise ValueError("unqualified app-local loader dependency")
        receipt = installed_shell_receipt(installed / "active-install.json")
        rel = payload_install_relative_path(build)
        if (receipt.profile_id, receipt.build_id, receipt.payload_relative_path) != (
            PROFILE.profile_id,
            build,
            rel,
        ):
            raise ValueError("active installer-smoke payload mismatch")
        payload = installed / rel
        identity = read_build_identity(payload / "build-identity.json")
        if (identity.build_id, identity.profile_id) != (build, PROFILE.profile_id):
            raise ValueError("installed runtime identity mismatch")
        helper_path, helper = workspace_maintenance_for_host(payload, identity)
        verify_workspace_helper_embedding(image, helper)
        from .images import bind_imports

        facts["static_imports"] = bind_imports(image, helper_path, stack, native, host_sid)
        facts.update(
            build_id=build,
            release_sha256=release_sha,
            shell_sha256=expected,
            archived_shell_sha256=modules[0]["image"]["sha256"],
            shell_binding=binding,
            shell_descriptor=leaf,
            helper_sha256=hashlib.sha256(helper).hexdigest(),
        )
        yield image, paths["data"]
