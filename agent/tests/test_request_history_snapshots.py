"""Isolation, reuse and invalidation at the request's in-memory commit boundary."""

from __future__ import annotations

import copy
from datetime import UTC, datetime, tzinfo
from pathlib import Path

import pytest
from agent.attachments import AttachmentRef
from agent.context.usage_components import digest
from agent.conversation_engine import pending
from agent.message_references import QuotedTextLocator, QuotedTextReference, QuotedTextSource
from agent.messages import Message
from agent.sessions import ModelContextPlan, ModelContextSnapshot, Session, SessionModelHistory
from agent.sessions.errors import HistoryRecoveryError

from .test_conversation_steering import Model, setup_turn

NOW = datetime(2026, 12, 31, tzinfo=UTC)


def test_snapshot_and_edit_prefix_keep_aliases_local_to_each_view() -> None:
    user = Message("user", "question", NOW)
    answer = Message("assistant", "answer", NOW, meta=user.meta)
    user.meta["nested"] = {"back": user, "list": [1]}
    history = SessionModelHistory(items=[user, answer, answer])
    session = Session.new("title", "default", "test")
    snapshot = history.snapshot()
    history.remember_edit_prefix(session, "target", ("a",), snapshot)
    snapshot[0].meta["nested"]["list"].clear()
    assert user.meta["nested"]["list"] == [1]
    for _ in range(2):
        prefix = history.edit_prefix(session, "target", ("a",))
        assert prefix is not None
        first, second, repeated = prefix
        assert first is not user and second is not answer and second is repeated
        assert first.meta is second.meta and first.meta["nested"]["back"] is first
        assert second.meta["nested"]["list"] == [1]
        first.meta["nested"]["list"].clear()
    assert history.edit_prefix(session, "target", ("other",)) is None


def test_snapshot_keeps_mutable_timezones_and_message_extensions_private() -> None:
    class Zone(tzinfo):
        def __init__(self) -> None:
            self.names = ["local"]

        def tzname(self, dt: datetime | None) -> str:
            return self.names[0]

        def utcoffset(self, dt: datetime | None) -> None:
            return None

        def dst(self, dt: datetime | None) -> None:
            return None

    class RichMessage(Message):
        labels: list[str]

    zone = Zone()
    user = Message("user", "question", NOW.replace(tzinfo=zone))
    reply = RichMessage("assistant", "answer")
    reply.labels = zone.names
    history = SessionModelHistory(items=[user, reply])
    first, second = history.snapshot()
    cloned_zone = first.timestamp.tzinfo
    assert isinstance(cloned_zone, Zone) and isinstance(second, RichMessage)
    assert cloned_zone.names is second.labels
    second.labels.clear()
    assert zone.names == ["local"]


@pytest.mark.parametrize("change", ["unchanged", "metadata", "append", "rewrite"])
def test_public_candidate_detaches_mutable_payloads_and_keeps_relation(change: str) -> None:
    user = Message(
        "user",
        "question",
        NOW,
        meta={"nested": {"tags": ["old"]}},
        attachments=[AttachmentRef("doc", "notes", "document", "text/plain", 2, "sha")],
        references=[
            QuotedTextReference(
                "ref",
                "quote",
                "assistant",
                "available",
                QuotedTextSource("session_message", "origin"),
                QuotedTextLocator("whole_message"),
            )
        ],
    )
    history = SessionModelHistory(items=[user], generation=7)
    built = history.snapshot()
    if change == "metadata":
        built[0].meta["nested"]["tags"].append("new")
    elif change == "append":
        built.append(Message("assistant", "reply", NOW, meta={"nested": {"tags": ["reply"]}}))
    elif change == "rewrite":
        built[0].uuid = "same-text-new-source"
    expected = copy.deepcopy(built)
    prepared = history.prepare(
        [Message("system", "stable"), *built], stable_system_prompt="stable", reason="test"
    )
    built[0].references.clear()
    built[0].attachments.clear()
    built[-1].meta["nested"]["tags"].clear()
    assert list(prepared.items) == expected
    assert [m.to_openai() for m in prepared.items] == [m.to_openai() for m in expected]
    history.commit(prepared)
    prepared.items[0].references.clear()
    prepared.items[0].attachments.clear()
    prepared.items[-1].meta["nested"]["tags"].clear()
    assert history.items == expected
    assert history.last_relation == ("unchanged" if change == "metadata" else change)
    assert history.last_reason == ("test" if change == "rewrite" else None)
    assert history.generation == (8 if change == "rewrite" else 7)
    with pytest.raises(HistoryRecoveryError) as error:
        history.commit(prepared)
    assert error.value.reason == "stale_history"


def test_direct_replacement_takes_its_private_copy_once() -> None:
    copies: list[int] = []

    class Payload:
        def __deepcopy__(self, memo: dict[int, object]) -> Payload:
            copies.append(id(self))
            return Payload()

    history = SessionModelHistory(items=[Message("user", "original")])
    new = Message("user", "replacement", meta={"nested": [Payload()]})
    update = history.adopt_prepared([new], stable_system_prompt="", reason="edit")
    assert copies == [id(new.meta["nested"][0])]
    new.meta["nested"].clear()
    assert len(history.items[0].meta["nested"]) == 1
    assert update.relation == "rewrite" and history.generation == 1


def test_revalidation_reuses_only_identical_ordered_fingerprint_inputs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    conversation, _ = setup_turn(tmp_path, Model(False))
    execution = conversation.execution()
    request = execution.pending
    history = conversation._session_model_history
    history.append([Message("assistant", str(i)) for i in range(1000)])
    encoded: list[str] = []

    def observe(source: object) -> str:
        encoded.append(digest(source))
        return encoded[-1]

    monkeypatch.setattr(pending, "digest", observe)
    control = request.current_compaction_control()
    assert control.validate_source is not None
    for _ in range(3):
        assert control.validate_source()
        assert request.current_compaction_control() is control
    assert encoded == [control.source_fingerprint]
    history.items[0].uuid = "replaced"
    assert not control.validate_source()
    history.items.reverse()
    request.compaction_source_fingerprint()
    history.generation += 1
    request.compaction_source_fingerprint()
    monkeypatch.setattr(execution.usage, "usage_scope", lambda *a, **kw: "new-scope")
    request.compaction_source_fingerprint()
    request.compaction_source_fingerprint("different-events")
    assert len(set(encoded)) == len(encoded) == 6


@pytest.mark.parametrize("missing", [False, True])
def test_only_present_announcements_and_complete_context_plan_publish(
    tmp_path: Path, missing: bool
) -> None:
    conversation, _ = setup_turn(tmp_path, Model(False))
    execution = conversation.execution()
    request = execution.pending
    context = conversation._session_model_context
    before = context.snapshot
    after = ModelContextSnapshot(surface="new")
    retained, extra = Message("user", "retained"), Message("user", "extra")
    built = [retained, Message("assistant", "ok")]
    if not missing:
        built.append(extra)
    execution.usage.built_messages = built
    canonical = [m.to_openai() for m in built]
    assert request.prepare_history(canonical, tools=None, settings={}) is canonical
    request.model_context_plan = ModelContextPlan((retained, extra), after)
    request.filesystem_scope_announcements = {retained.uuid: {"yes"}, "absent": {"no"}}
    request.accept()
    assert context.snapshot == (before if missing else after)
    assert request.announced_filesystem_scope_ids == {"yes"}
    assert not request.filesystem_scope_announcements
    assert conversation._session_model_history.items == built


def test_failed_publication_does_not_advance_history_context_or_epoch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    conversation, _ = setup_turn(tmp_path, Model(False))
    execution = conversation.execution()
    request = execution.pending
    epoch = conversation._cache_epoch
    context = conversation._session_model_context
    before = copy.deepcopy(epoch)
    snapshot = context.snapshot
    item = Message("user", "question")
    execution.usage.built_messages = [item]
    request.prepare_history([item.to_openai()], tools=None, settings={})
    request.model_context_plan = ModelContextPlan((item,), ModelContextSnapshot(surface="new"))
    request.filesystem_scope_announcements = {item.uuid: {"scope"}}

    def fail(*args: object, **kwargs: object) -> None:
        raise OSError("no space")

    monkeypatch.setattr(request, "_rollout_recorder", None)
    monkeypatch.setattr(pending, "append_to_session", fail)
    with pytest.raises(OSError, match="no space"):
        request.accept()
    assert conversation._session_model_history.items == []
    assert epoch == before and context.snapshot == snapshot
    assert not request.announced_filesystem_scope_ids
    assert request.filesystem_scope_announcements == {item.uuid: {"scope"}}
