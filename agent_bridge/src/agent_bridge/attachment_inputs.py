"""Bridge-local attachment admission shared by normal and edit-resend turns."""

from __future__ import annotations

import threading
from collections.abc import Callable, Iterator
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, replace
from typing import Literal

from agent.attachments.input_policy import AttachmentInputPolicy
from fastapi import HTTPException
from llm_providers.catalog import ModelRouteCapabilities

from agent import AttachmentError, AttachmentRef, AttachmentStore
from llm_providers import model_capabilities


@dataclass(frozen=True)
class ExistingAttachmentInput:
    ref: AttachmentRef


@dataclass(frozen=True)
class DraftAttachmentInput:
    draft_id: str
    kind: Literal["image", "document"]


AttachmentInput = ExistingAttachmentInput | DraftAttachmentInput


@dataclass(frozen=True)
class _PreparedAttachment:
    validated_ref: AttachmentRef
    draft_index: int | None


class AttachmentInputPlan:
    """Validated ordered input whose draft leases are consumed at most once."""

    def __init__(
        self,
        entries: list[_PreparedAttachment],
        draft_ids: list[str],
        store: AttachmentStore | None,
    ) -> None:
        self._entries = tuple(entries)
        self._draft_ids = tuple(draft_ids)
        self._store = store
        self._lock = threading.Lock()
        self._resolved: list[AttachmentRef] | None = None

    @property
    def validated_refs(self) -> list[AttachmentRef]:
        return [entry.validated_ref for entry in self._entries]

    @contextmanager
    def publishing(self) -> Iterator[list[AttachmentRef]]:
        if not self._entries:
            yield []
            return
        assert self._store is not None
        with ExitStack() as lifetime:
            # A different process may release the consumed draft immediately.
            # Register the replacement hold before it can acquire the guard.
            with self._store.reference_guard, self._store.publications.guard():
                refs = self.resolve()
                lifetime.enter_context(self._store.publishing(ref.asset_id for ref in refs))
            yield refs

    def resolve(self) -> list[AttachmentRef]:
        """Consume draft leases once and rebuild the caller-provided order."""

        with self._lock:
            if self._resolved is not None:
                return list(self._resolved)
            consumed = (
                self._store.consume_drafts(list(self._draft_ids))
                if self._draft_ids and self._store is not None
                else []
            )
            self._resolved = [
                consumed[entry.draft_index]
                if entry.draft_index is not None
                else entry.validated_ref
                for entry in self._entries
            ]
            return list(self._resolved)


def _attachment_http_error(exc: Exception) -> HTTPException:
    return HTTPException(
        status_code=400,
        detail={
            "error": getattr(exc, "code", "attachment_draft_expired"),
            "message": str(exc),
        },
    )


def prepare_attachment_input(
    entries: list[AttachmentInput],
    *,
    model_id: str,
    store: AttachmentStore | None,
    capability_resolver: Callable[[str], ModelRouteCapabilities] = model_capabilities,
    session_files_available: bool = False,
    cancel_check: Callable[[], None] | None = None,
) -> AttachmentInputPlan:
    """Validate attachment identities and model limits before SSE admission."""

    if cancel_check is not None:
        cancel_check()
    capabilities = capability_resolver(model_id)
    if entries and store is None:
        raise HTTPException(
            status_code=503,
            detail={
                "error": "attachment_store_unavailable",
                "message": "附件服务暂不可用，请稍后重试。",
            },
        )

    prepared: list[_PreparedAttachment] = []
    draft_ids: list[str] = []
    for entry in entries:
        if cancel_check is not None:
            cancel_check()
        try:
            if isinstance(entry, ExistingAttachmentInput):
                assert store is not None
                store.verify(entry.ref.asset_id)
                ref = replace(
                    store.metadata(entry.ref.asset_id), display_name=entry.ref.display_name
                )
                draft_index = None
            else:
                assert store is not None
                ref = store.draft(entry.draft_id)
                draft_index = len(draft_ids)
                draft_ids.append(entry.draft_id)
        except Exception as exc:
            if cancel_check is not None:
                cancel_check()
            raise _attachment_http_error(exc) from exc

        if isinstance(entry, DraftAttachmentInput) and ref.kind != entry.kind:
            raise HTTPException(
                status_code=400,
                detail={
                    "error": "attachment_type_unsupported",
                    "message": "附件类型与上传记录不一致。",
                },
            )
        prepared.append(_PreparedAttachment(ref, draft_index))

    try:
        AttachmentInputPolicy(
            capabilities.tool_calling,
            session_files_available=session_files_available,
            **({"file_max_bytes": store.max_attachment_bytes} if store else {}),
        ).validate([entry.validated_ref for entry in prepared])
    except AttachmentError as exc:
        raise _attachment_http_error(exc) from exc

    if cancel_check is not None:
        cancel_check()
    return AttachmentInputPlan(prepared, draft_ids, store)


class AttachmentPreparationError(AttachmentError):
    """Preserve the attachment code when validation happens after run admission."""

    @property
    def reason_code(self) -> str:
        return self.code


def prepare_run_attachment_input(
    entries: list[AttachmentInput],
    *,
    model_id: str,
    store: AttachmentStore | None,
    capability_resolver: Callable[[str], ModelRouteCapabilities] = model_capabilities,
    session_files_available: bool = False,
    cancel_check: Callable[[], None],
) -> AttachmentInputPlan:
    try:
        return prepare_attachment_input(
            entries,
            model_id=model_id,
            store=store,
            cancel_check=cancel_check,
            capability_resolver=capability_resolver,
            session_files_available=session_files_available,
        )
    except HTTPException as exc:
        cancel_check()
        detail = exc.detail
        if isinstance(detail, dict):
            raise AttachmentPreparationError(
                str(detail.get("error", "attachment_draft_expired")),
                str(detail.get("message", "附件暂不可用。")),
            ) from exc
        raise AttachmentPreparationError(
            "attachment_store_unavailable", "附件服务暂不可用，请稍后重试。"
        ) from exc
