"""Offline, synthetic ModelRequest comparison for the first QQ reply after a delivery."""

import difflib
import json
import os
import sys
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any
from unittest.mock import patch

from agent.sessions.manager import SessionManager, delivered_message_events
from agent.system_prompt import IM_QQ_SURFACE
from agent.time_provider import CallableTimeProvider
from agent.tools.builtin.calculate import CalculateTool

from agent import (
    BUILTIN_DEFAULT_PERSONA_ID,
    Conversation,
    Event,
    JsonlSessionStore,
    MarkdownPromptBuilder,
    NaiveContextManager,
    PersonaCatalog,
    Session,
    ToolRegistry,
)
from llm_providers import LLMTextDelta, LLMTurnDone, ModelRequest

NOW = datetime(2026, 12, 11, 8, tzinfo=UTC)
FOLDER = Path(__file__).parent


class Recorder:
    context_window = 128000

    def stream(self, request: ModelRequest) -> Iterator[Any]:
        self.captured = {
            "messages": request.messages,
            "tools": request.tools,
            "settings": dict(request.settings),
            "cache_key": request.cache_key,
        }
        yield LLMTextDelta(text="收到。")
        yield LLMTurnDone(stop_reason="end_turn")


def capture(root: Path, *, include_delivery: bool, verify: bool = False) -> str:
    store = JsonlSessionStore(root / "sessions")
    session = Session.new(
        "示例",
        "default",
        "deepseek/deepseek-chat",
        session_id="s192",
        persona_id=BUILTIN_DEFAULT_PERSONA_ID,
        created_at=NOW,
    )
    store.create(session)
    events = [
        Event(
            type="user_message",
            uuid="previous-user",
            ts=NOW,
            payload={"content": "昨天看了场电影。"},
        ),
        Event(
            type="assistant_message",
            uuid="previous-reply",
            ts=NOW,
            payload={"content": "那是个愉快的晚上。", "partial": False},
        ),
    ]
    if include_delivery:
        events.extend(
            delivered_message_events("sample", "刚看了新海报，我喜欢那行手写字。", "inner", "wake")
        )
    for event in events:
        store.append_event(session.session_id, event)
        session.append(event)
    if verify:
        manager = SessionManager(store)
        try:
            manager.append_delivered_message(
                session.session_id,
                delivery_id="sample",
                content="刚看了新海报，我喜欢那行手写字。",
                source_session_id="inner",
                source_run_id="wake",
            )
            session = store.load(session.session_id)
        finally:
            manager.close()
    catalog = PersonaCatalog(external_dir=root / "personas")
    model = Recorder()
    conv = Conversation(
        session=session,
        store=store,
        catalog=catalog,
        llm_client=model,
        prompt_builder=MarkdownPromptBuilder(
            persona_id=BUILTIN_DEFAULT_PERSONA_ID, catalog=catalog
        ),
        time_provider=CallableTimeProvider(lambda: NOW),
        context_manager=NaiveContextManager(),
        tool_registry=ToolRegistry([CalculateTool()]),
    )
    list(
        conv.stream(
            "我也这么觉得。", user_event_id="reply", run_id="reply-run", surface=IM_QQ_SURFACE
        )
    )
    return json.dumps(model.captured, ensure_ascii=False, indent=2) + "\n"


if __name__ == "__main__":
    with (
        TemporaryDirectory() as temp,
        patch.dict(
            os.environ,
            {
                "AGENT_FRIEND_DATA_DIR": str(Path(temp) / "data"),
                "AGENT_FRIEND_LOG_DIR": str(Path(temp) / "logs"),
            },
        ),
    ):
        if "--verify" in sys.argv:
            actual = capture(Path(temp) / "actual", include_delivery=False, verify=True)
            assert actual == (FOLDER / "candidate.json").read_text(encoding="utf-8")
            print("Production ModelRequest matches the approved candidate.")
            raise SystemExit(0)
        old = capture(Path(temp) / "baseline", include_delivery=False)
        new = capture(Path(temp) / "candidate", include_delivery=True)
    for name, content in [
        ("baseline.json", old),
        ("candidate.json", new),
        (
            "changes.diff",
            "".join(
                difflib.unified_diff(
                    old.splitlines(True), new.splitlines(True), "baseline.json", "candidate.json"
                )
            ),
        ),
    ]:
        (FOLDER / name).write_text(content, encoding="utf-8", newline="\n")
