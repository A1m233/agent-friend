"""An isolated OpenAI-compatible connection and evidence for the measured chat action."""

from __future__ import annotations

import json
import secrets
import statistics
import sys
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

from startup_evidence import ROOT


class ChatFixture:
    def __init__(self) -> None:
        self.connection_id, self.model_id, self.revision = (str(uuid4()) for _ in range(3))
        self.key = secrets.token_hex(24)
        self.model = "af195-" + uuid4().hex
        self.reference = f"custom/{self.connection_id}/{self.model_id}"
        self.prompt = ""
        self.calls: list[tuple[str, float]] = []

    @property
    def credential_name(self) -> str:
        return f"CUSTOM_LLM_{self.connection_id}_{self.revision}_API_KEY"

    @contextmanager
    def service(self):
        # Reuse the authenticated, loopback-only HTTP/SSE implementation used by
        # the installed workspace probe. The scenario never issues tool calls.
        sys.path.insert(0, str(ROOT / "scripts/command-runtime"))
        from workspace_probe.desktop_provider import serve

        with serve(self) as port:
            yield port

    def settings(self, port: int) -> dict[str, Any]:
        model = {"provider": "custom", "model": self.reference}
        return {
            "theme": "light",
            "onboardingCompleted": True,
            "firstModelDefaults": "settled",
            "chatModel": model,
            "memoryModel": model,
            "modelConnections": {
                "revision": 1,
                "connections": [
                    {
                        "id": self.connection_id,
                        "name": "Startup qualification",
                        "baseUrl": f"http://127.0.0.1:{port}/v1",
                        "protocol": "chat_completions",
                        "credentialRevision": self.revision,
                        "models": [
                            {"id": self.model_id, "name": self.model, "contextWindow": 128000}
                        ],
                    }
                ],
            },
        }

    def respond(self, request: dict[str, Any]) -> tuple[str, None]:
        messages = request.get("messages")
        if not isinstance(messages, list) or not all(isinstance(m, dict) for m in messages):
            return "invalid", None
        latest = next((m for m in reversed(messages) if m.get("role") == "user"), {})
        content = latest.get("content")
        if isinstance(content, list) and len(content) == 1 and isinstance(content[0], dict):
            content = content[0].get("text") if content[0].get("type") == "text" else None
        conversation = bool(
            self.prompt
            and content == self.prompt
            and request.get("stream") is True
            and request.get("model") == self.model
            and request.get("tools")
        )
        kind = "chat" if conversation else "auxiliary"
        self.calls.append((kind, time.perf_counter()))
        return kind, None


def seed_settings(directory: Path, fixture: ChatFixture, port: int) -> None:
    directory.mkdir(parents=True, exist_ok=True)
    settings = fixture.settings(port)
    with (directory / "settings.json").open("x", encoding="utf-8") as handle:
        json.dump({"settings": settings}, handle)
    # A configured installation whose user previously deferred the prompt. This
    # prevents first-run OS permission navigation from stealing the chat focus.
    with (directory / "permission-state.json").open("x", encoding="utf-8") as handle:
        json.dump(
            {
                "schemaVersion": 1,
                "permissions": {
                    "microphone": {
                        "handledRevision": 1,
                        "deferredRevision": 1,
                        "everGranted": False,
                    }
                },
            },
            handle,
        )


def journal_proof(data: Path, prompt: str, receipt: dict[str, Any] | None) -> dict[str, int]:
    # Only this newly installed smoke namespace is supplied by the runner.
    received = applied = started = 0
    for path in (data / "sessions").glob("*.jsonl"):
        with path.open(encoding="utf-8") as handle:
            for line in handle:
                event = json.loads(line)
                payload = event.get("payload", {})
                if event["type"] == "user_input_received" and payload.get("content") == prompt:
                    received += 1
                    if receipt and (
                        path.stem != str(UUID(receipt["sessionId"]))
                        or event["uuid"] != receipt["messageId"]
                        or event.get("meta", {}).get("run_id") != receipt["ownerRunId"]
                    ):
                        raise ValueError("persisted input differs from its receipt")
                if not receipt or path.stem != receipt["sessionId"]:
                    continue
                if event["type"] == "input_applied":
                    matches = payload.get("message_ids", []).count(receipt["messageId"])
                    if matches and payload.get("run_id") != receipt["ownerRunId"]:
                        raise ValueError("input applied by a different execution")
                    applied += matches
                if (
                    event["type"] == "run_started"
                    and payload.get("run_id") == receipt["ownerRunId"]
                ):
                    started += 1
    return {"receipts": received, "applications": applied, "runStarts": started}


def summarize(samples: list[dict[str, Any]]) -> dict[str, Any]:
    result = {}
    for scenario in ("new", "restore"):
        success = [s for s in samples if s.get("ok") and s["scenario"] == scenario]
        warm = [s for s in success if not s["firstLaunchAfterInstall"]]
        by_measure = {}
        for key in (
            "chatVisible",
            "editorUsable",
            "firstSendAttempt",
            "sendAction",
            "durableReceipt",
            "modelRequest",
            "sendToReceipt",
            "attemptToModel",
        ):
            values = [s["elapsedMs"][key] for s in warm]
            by_measure[key] = {
                "medianMs": statistics.median(values) if values else None,
                "maxMs": max(values, default=None),
            }
        result[scenario] = {
            "successCount": len(success),
            "regularCount": len(warm),
            "regular": by_measure,
        }
        for key in (
            "petWebViewVisible",
            "petWindowVisible",
            "petCanvasVisible",
            "petModelReady",
            "petModelPixels",
        ):
            values = [s["elapsedMs"][key] for s in warm if key in s["elapsedMs"]]
            by_measure[key] = {
                "observations": len(values),
                "missing": len(warm) - len(values),
                "medianMs": statistics.median(values) if values else None,
                "maxMs": max(values, default=None),
            }
    return result
