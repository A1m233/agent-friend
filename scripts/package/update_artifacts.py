"""Create and check the public stable update separately from private release metadata."""

from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from release_notes import ReleaseNotes, load_release_notes, read_rendered_notes
from source_checkout import OWNER_ENV

PUBLIC_KEY = "AGENT_FRIEND_UPDATE_PUBLIC_KEY"
PRIVATE_PATH = "AGENT_FRIEND_UPDATE_PRIVATE_KEY_PATH"
PASSWORD_PATH = "AGENT_FRIEND_UPDATE_PASSWORD_PATH"
TAURI_SECRETS = {
    "TAURI_SIGNING_PRIVATE_KEY",
    "TAURI_SIGNING_PRIVATE_KEY_PATH",
    "TAURI_SIGNING_PRIVATE_KEY_PASSWORD",
    "TAURI_PRIVATE_KEY",
    "TAURI_PRIVATE_KEY_PATH",
    "TAURI_KEY_PASSWORD",
}
SIGNING_ENV = {PUBLIC_KEY, PRIVATE_PATH, PASSWORD_PATH, *TAURI_SECRETS}
ROOT = Path(__file__).resolve().parents[2]
CLI = ROOT / "frontend/node_modules/@tauri-apps/cli/tauri.js"
REPO = "https://github.com/A1m233/agent-friend"
LATEST = "latest.json"
BODY = "release-notes.md"


def _decode(value: str | bytes) -> bytes:
    return base64.b64decode(value, validate=True)


def _public_bytes(encoded: str) -> bytes:
    try:
        if len(encoded) > 8192:
            raise ValueError
        comment, payload = _decode(encoded).decode("utf-8").splitlines()
        key = _decode(payload)
        if comment.startswith("untrusted comment: ") and len(key) == 42 and key[:2] == b"Ed":
            return key
    except ValueError:
        pass
    raise RuntimeError(f"missing or invalid Tauri public key in {PUBLIC_KEY}")


def _trusted_key() -> str:
    key = os.environ.get(PUBLIC_KEY, "").strip()
    _public_bytes(key)
    return key


def _verify_signature(path: Path, signature: str, public_key: str) -> None:
    # Tauri CLI 2 emits Base64 minisign boxes. ED signs the streaming BLAKE2b-512 digest.
    # The independent global signature authenticates the signature and trusted comment.
    try:
        from cryptography.exceptions import InvalidSignature
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
    except ImportError:
        raise RuntimeError("release verification requires the project Python environment") from None
    key = _public_bytes(public_key)
    try:
        comment, payload, trusted, global_sig = _decode(signature).decode("utf-8").splitlines()
        data = _decode(payload)
        if (
            not comment.startswith("untrusted comment: ")
            or not trusted.startswith("trusted comment: ")
            or len(data) != 74
            or data[:10] != b"ED" + key[2:10]
        ):
            raise ValueError
        verifier = Ed25519PublicKey.from_public_bytes(key[10:])
        verifier.verify(
            _decode(global_sig), data[10:] + trusted.removeprefix("trusted comment: ").encode()
        )
        with path.open("rb") as stream:
            verifier.verify(data[10:], hashlib.file_digest(stream, "blake2b").digest())
    except (ValueError, InvalidSignature):
        raise RuntimeError(f"invalid Tauri update signature for {path.name}") from None


def _secret_file(name: str) -> Path:
    path = Path(os.environ.get(name, ""))
    excluded = (ROOT, Path(os.environ.get(OWNER_ENV, ROOT)).resolve())
    if (
        path.is_absolute()
        and path.is_file()
        and not any(path.resolve().is_relative_to(repo) for repo in excluded)
    ):
        return path
    raise RuntimeError(f"{name} must reference an absolute file outside the checkout")


@dataclass(frozen=True)
class UpdateSigning:
    notes: ReleaseNotes
    public_key: str

    @classmethod
    def prepare(cls, notes_path: Path | None, version: str) -> UpdateSigning:
        if not notes_path:
            raise RuntimeError("--release requires --release-notes for a stable installer")
        notes = load_release_notes(notes_path, version=version)
        key = _trusted_key()
        _secret_file(PRIVATE_PATH)
        if os.environ.get(PASSWORD_PATH):
            _secret_file(PASSWORD_PATH)
        if not CLI.is_file() or not shutil.which("node"):
            raise RuntimeError("update signing requires the locked Tauri CLI and Node.js")
        return cls(notes, key)

    def sign(self, target: Path) -> None:
        env = {
            name: value
            for name, value in os.environ.items()
            if name.upper() in {"PATH", "SYSTEMROOT", "TEMP", "TMP", "LOCALAPPDATA", "USERPROFILE"}
        }
        env["TAURI_SIGNING_PRIVATE_KEY_PATH"] = str(_secret_file(PRIVATE_PATH))
        try:
            password = ""
            if os.environ.get(PASSWORD_PATH):
                password = _secret_file(PASSWORD_PATH).read_text(encoding="utf-8").rstrip("\r\n")
                if "\n" in password:
                    raise ValueError
            env["TAURI_SIGNING_PRIVATE_KEY_PASSWORD"] = password
            subprocess.run(
                ["node", str(CLI), "signer", "sign", str(target.resolve())],
                cwd=CLI.parent,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                env=env,
                timeout=300,
                check=True,
            )
        except (OSError, ValueError, subprocess.SubprocessError):
            raise RuntimeError(f"Tauri update signing failed for {target.name}") from None


def _read(path: Path, limit: int) -> bytes:
    if not path.is_file() or path.is_symlink() or not 0 < path.stat().st_size <= limit:
        raise RuntimeError(f"missing or invalid stable release file: {path.name}")
    return path.read_bytes()


def _signature(path: Path) -> str:
    return _read(path.with_name(path.name + ".sig"), 8192).decode("ascii").strip()


def _latest(manifest: dict[str, Any], summary: str, signature: str) -> bytes:
    build_id = manifest["build_id"]
    installer = manifest["installer"]
    if (
        not isinstance(build_id, str)
        or not re.fullmatch(r"[A-Za-z0-9._-]{1,160}", build_id)
        or not 0 < installer["size"] <= 2 * 1024**3
    ):
        raise RuntimeError("invalid stable release build ID or installer size")
    version = manifest["version"]
    name = installer["name"]
    # Allow-list fields. Never serialize the internal manifest into a public feed.
    feed = {
        "schemaVersion": 1,
        "product": "agent-friend",
        "channel": "stable",
        "platform": "windows-x86_64",
        "version": version,
        "buildId": build_id,
        "notes": summary,
        "installer": {
            "name": name,
            "size": installer["size"],
            "sha256": installer["sha256"],
            "url": f"{REPO}/releases/download/v{version}/{name}",
            "signature": signature,
        },
    }
    return (json.dumps(feed, ensure_ascii=False, indent=2) + "\n").encode()


def _render(manifest: dict[str, Any], notes: ReleaseNotes) -> bytes:
    source = manifest["source"]
    commit = source["commit"]
    installer = manifest["installer"]
    scenarios = manifest["installer_smoke"]["scenarios"]
    technical = "\n".join(
        (
            f"- Windows x64 正式版 {manifest['version']}，构建编号 `{manifest['build_id']}`",
            f"- [构建源码]({REPO}/commit/{commit})",
            f"- 离线指南版本 `{source['guide_baseline']['source_commit']}`",
            f"- 安装包 `{installer['name']}`（{installer['size']} 字节）",
            f"- SHA-256 `{installer['sha256']}`",
            f"- 安装验证覆盖相同打包输入的 Windows 隔离测试包，共 {len(scenarios)} 个场景。",
        )
    )
    return notes.render(technical, source_commit=commit).encode()


def _metadata(key: str, latest: bytes, body: bytes) -> dict[str, str]:
    return {
        "public_key_sha256": hashlib.sha256(key.encode()).hexdigest(),
        "latest_sha256": hashlib.sha256(latest).hexdigest(),
        "release_notes_sha256": hashlib.sha256(body).hexdigest(),
    }


def write_updates(setup: Path, manifest: dict[str, Any], signing: UpdateSigning) -> None:
    body = _render(manifest, signing.notes)
    signing.sign(setup)
    latest = _latest(manifest, signing.notes.summary, _signature(setup))
    (setup.parent / BODY).write_bytes(body)
    (setup.parent / LATEST).write_bytes(latest)
    signing.sign(setup.parent / LATEST)
    manifest["app_update"] = _metadata(signing.public_key, latest, body)


def verify_updates(setup: Path, manifest: dict[str, Any]) -> dict[str, Any]:
    # The verification key comes from the release host, never the candidate itself.
    key = _trusted_key()
    feed = setup.parent / LATEST
    latest = _read(feed, 512 * 1024)
    body = _read(setup.parent / BODY, 256 * 1024)
    metadata = _metadata(key, latest, body)
    if manifest.get("app_update") != metadata:
        raise RuntimeError("stable update public key, feed or release notes mismatch")
    notes = read_rendered_notes(
        body.decode(), version=manifest["version"], source_commit=manifest["source"]["commit"]
    )
    signature = _signature(setup)
    if body != _render(manifest, notes) or latest != _latest(manifest, notes.summary, signature):
        raise RuntimeError("stable update manifest or release notes mismatch")
    _verify_signature(feed, _signature(feed), key)
    _verify_signature(setup, signature, key)
    return {
        **metadata,
        "body": BODY,
        "assets": [
            setup.name,
            setup.name + ".sha256",
            setup.name + ".sig",
            LATEST,
            LATEST + ".sig",
        ],
    }
