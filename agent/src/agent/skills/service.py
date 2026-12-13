"""Process-scoped Skill catalog service and per-turn activation snapshots."""

from __future__ import annotations

import hashlib
import logging
import threading
from collections.abc import Callable, Mapping
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING

from ..paths import skills_dir
from .builtin import BuiltinSkillInstaller
from .catalog import render_catalog
from .loader import SkillLoader
from .models import (
    ActivatedSkill,
    SkillActivationIssue,
    SkillCatalogSnapshot,
    SkillInvocationKind,
    SkillRecord,
    SkillRoot,
    SkillSelection,
    SkillTurnSnapshot,
    SkillWatcherState,
)
from .package_snapshot import SkillPackageError, capture_package
from .selection import resolve_explicit_skill_selections

if TYPE_CHECKING:
    from .watcher import SkillWatcher

logger = logging.getLogger(__name__)
SnapshotSubscriber = Callable[[SkillCatalogSnapshot], None]
BuiltinOverrideProvider = Callable[[], Mapping[str, Path | None]]


def default_shared_skills_dir() -> Path:
    return Path.home() / ".agents" / "skills"


class SkillCatalogService:
    """Own one atomically replaceable catalog and freeze selections per user turn."""

    def __init__(
        self,
        *,
        personal_root: Path | None = None,
        shared_root: Path | None = None,
        builtin_installer: BuiltinSkillInstaller | None = None,
        loader: SkillLoader | None = None,
        watcher_enabled: bool = True,
        builtin_override_provider: BuiltinOverrideProvider | None = None,
    ) -> None:
        self.personal_root = personal_root or skills_dir()
        self.shared_root = shared_root or default_shared_skills_dir()
        self._installer = builtin_installer or BuiltinSkillInstaller(target_root=self.personal_root)
        self._loader = loader or SkillLoader()
        self._watcher_enabled = watcher_enabled
        self._builtin_override_provider = builtin_override_provider
        self._lock = threading.RLock()
        self._refresh_lock = threading.Lock()
        self._snapshot = SkillCatalogSnapshot(generation=0, fingerprint="", entries=())
        self._watcher_state = SkillWatcherState()
        self._subscribers: list[SnapshotSubscriber] = []
        self._builtin_root: Path | None = None
        self._watcher: SkillWatcher | None = None

    @property
    def snapshot(self) -> SkillCatalogSnapshot:
        with self._lock:
            return self._snapshot

    @property
    def watcher_state(self) -> SkillWatcherState:
        with self._lock:
            return self._watcher_state

    @property
    def watch_roots(self) -> tuple[Path, ...]:
        snapshot = self.snapshot
        roots = [self.personal_root, self.shared_root, *snapshot.external_watch_roots]
        unique: dict[str, Path] = {}
        for path in roots:
            try:
                key = str(path.resolve(strict=True)).casefold()
            except OSError:
                key = str(path.absolute()).casefold()
            unique.setdefault(key, path)
        return tuple(unique.values())

    def initialize(self) -> SkillCatalogSnapshot:
        self._builtin_root = self._installer.install()
        return self.refresh()

    def start(self, *, wait_for_ready: bool = True) -> None:
        if self._builtin_root is None:
            self.initialize()
        if not self._watcher_enabled or self._watcher is not None:
            return
        from .watcher import SkillWatcher

        self._watcher = SkillWatcher(self)
        self._watcher.start(wait_for_ready=wait_for_ready)

    def stop(self) -> None:
        watcher = self._watcher
        self._watcher = None
        if watcher is not None:
            watcher.stop()

    def refresh(self, *, only_if_changed: bool = False) -> SkillCatalogSnapshot:
        # A watcher catch-up and a managed update can overlap. Serialize rebuilding
        # and publishing while a normal turn can still read the committed snapshot.
        with self._refresh_lock:
            if self._builtin_root is None:
                self._builtin_root = self._installer.install()
            previous = self.snapshot
            roots = (
                *self._effective_builtin_roots(),
                SkillRoot("personal", self.personal_root),
                SkillRoot("shared", self.shared_root),
            )
            candidate = self._loader.load(roots, generation=previous.generation + 1)
            if only_if_changed and replace(candidate, generation=previous.generation) == previous:
                return previous
            with self._lock:
                self._snapshot = candidate
                self._watcher_state = SkillWatcherState(
                    status=("healthy" if self._watcher_state.status != "stopped" else "stopped"),
                    last_refresh_at=datetime.now(UTC).isoformat(),
                    watch_roots=self.watch_roots,
                )
                subscribers = tuple(self._subscribers)
        logger.info(
            "Skill catalog refreshed generation=%d valid=%d invalid=%d fingerprint=%s",
            candidate.generation,
            len(candidate.entries),
            len(candidate.issues),
            candidate.fingerprint,
        )
        for subscriber in subscribers:
            try:
                subscriber(candidate)
            except Exception:
                logger.warning("Skill catalog subscriber failed", exc_info=True)
        return candidate

    def _effective_builtin_roots(self) -> tuple[SkillRoot, ...]:
        """Return one immutable root per builtin package, applying managed overlays."""

        if self._builtin_root is None:
            return ()
        overrides = (
            dict(self._builtin_override_provider())
            if self._builtin_override_provider is not None
            else {}
        )
        roots: list[SkillRoot] = []
        try:
            packages = sorted(
                (
                    child
                    for child in self._builtin_root.iterdir()
                    if child.is_dir() and (child / "SKILL.md").is_file()
                ),
                key=lambda path: path.name.casefold(),
            )
        except OSError:
            return (SkillRoot("builtin", self._builtin_root),)
        for packaged_root in packages:
            override = overrides.get(packaged_root.name)
            roots.append(SkillRoot("builtin", override or packaged_root))
        return tuple(roots)

    def subscribe(self, callback: SnapshotSubscriber) -> Callable[[], None]:
        with self._lock:
            self._subscribers.append(callback)

        def unsubscribe() -> None:
            with self._lock:
                if callback in self._subscribers:
                    self._subscribers.remove(callback)

        return unsubscribe

    def begin_turn(
        self,
        selections: tuple[SkillSelection, ...] = (),
        *,
        model_window: int | None = None,
        semantic_activation_available: bool = True,
    ) -> SkillTurnSnapshot:
        snapshot = self.snapshot
        activations, issues, needs_refresh = self._activate(snapshot, selections)
        if needs_refresh:
            snapshot = self.refresh()
            activations, issues, _ = self._activate(snapshot, selections, final_attempt=True)
        return SkillTurnSnapshot(
            catalog=snapshot,
            rendered_catalog=render_catalog(
                snapshot,
                model_window=model_window,
                semantic_activation_available=semantic_activation_available,
            ),
            activations=activations,
            activation_issues=issues,
        )

    def activate_from_snapshot(
        self,
        snapshot: SkillCatalogSnapshot,
        selection: SkillSelection,
        *,
        invocation_kind: SkillInvocationKind = "implicit",
    ) -> tuple[ActivatedSkill | None, SkillActivationIssue | None]:
        """Revalidate a known identity; only the host may retain a caller invocation."""

        if selection.id not in snapshot.by_id():
            return None, SkillActivationIssue(
                code="skill_not_found",
                message="Skill 不在当前轮候选中，未激活。",
                skill_id=selection.id,
            )
        current = self.refresh()
        activation, issue, _ = self._activate_one(
            current,
            selection,
            invocation_kind=invocation_kind,
            final_attempt=True,
            changed_code="skill_changed_during_activation",
        )
        return activation, issue

    def resolve_explicit_selections(
        self,
        user_input: str,
        *,
        prior_assistant_text: str | None = None,
    ) -> tuple[SkillSelection, ...]:
        """Return host-verifiable explicit selections from the current catalog."""

        return resolve_explicit_skill_selections(
            user_input,
            self.snapshot,
            prior_assistant_text=prior_assistant_text,
        )

    def catalog_payload(self) -> dict[str, object]:
        snapshot = self.snapshot
        return {
            "generation": snapshot.generation,
            "fingerprint": snapshot.fingerprint,
            "watcher": self.watcher_state.to_dict(),
            "skills": [record.to_dict() for record in snapshot.entries],
            "issues": [issue.to_dict() for issue in snapshot.issues],
        }

    def _activate(
        self,
        snapshot: SkillCatalogSnapshot,
        selections: tuple[SkillSelection, ...],
        *,
        final_attempt: bool = False,
    ) -> tuple[tuple[ActivatedSkill, ...], tuple[SkillActivationIssue, ...], bool]:
        records = snapshot.by_id()
        activations: list[ActivatedSkill] = []
        issues: list[SkillActivationIssue] = []
        seen: set[str] = set()
        needs_refresh = False
        for selection in selections:
            if selection.id in seen:
                continue
            seen.add(selection.id)
            activation, issue, refresh = self._activate_one(
                snapshot,
                selection,
                invocation_kind="caller",
                final_attempt=final_attempt,
                changed_code="skill_changed_during_activation",
                records=records,
            )
            needs_refresh = needs_refresh or refresh
            if activation is not None:
                activations.append(activation)
            if issue is not None:
                issues.append(issue)
        return tuple(activations), tuple(issues), needs_refresh

    @staticmethod
    def _activate_one(
        snapshot: SkillCatalogSnapshot,
        selection: SkillSelection,
        *,
        invocation_kind: SkillInvocationKind,
        final_attempt: bool,
        changed_code: str,
        records: dict[str, SkillRecord] | None = None,
    ) -> tuple[ActivatedSkill | None, SkillActivationIssue | None, bool]:
        by_id = snapshot.by_id() if records is None else records
        record = by_id.get(selection.id)
        if record is None:
            return (
                None,
                SkillActivationIssue(
                    code="skill_not_found",
                    message="所选 Skill 当前不存在或已失效，未激活。",
                    skill_id=selection.id,
                    expected_version=selection.expected_version,
                ),
                False,
            )
        if invocation_kind == "implicit" and not record.allow_implicit_invocation:
            return (
                None,
                SkillActivationIssue(
                    code="implicit_invocation_disabled",
                    message="该 Skill 已禁止隐式调用，未激活。",
                    skill_id=selection.id,
                    expected_version=selection.expected_version,
                ),
                False,
            )
        if selection.expected_version and selection.expected_version != record.version:
            return (
                None,
                SkillActivationIssue(
                    code="skill_version_mismatch",
                    message="所选 Skill 版本已变化，未激活；请刷新 catalog 后重新选择。",
                    skill_id=selection.id,
                    expected_version=selection.expected_version,
                ),
                False,
            )
        try:
            raw = record.canonical_entry_path.read_bytes()
            version = hashlib.sha256(raw).hexdigest()
            contents = raw.decode("utf-8")
        except (OSError, UnicodeDecodeError):
            if not final_attempt:
                return None, None, True
            return (
                None,
                SkillActivationIssue(
                    code="skill_read_failed",
                    message="所选 Skill 当前不可读，未激活。",
                    skill_id=selection.id,
                    expected_version=selection.expected_version,
                ),
                False,
            )
        if version != record.version:
            if not final_attempt:
                return None, None, True
            message = (
                "所选 Skill 在本轮开始后发生变化，未激活；请在下一轮重试。"
                if changed_code == "skill_changed_during_turn"
                else "所选 Skill 在激活期间再次变化，未激活；请重试。"
            )
            return (
                None,
                SkillActivationIssue(
                    code=changed_code,
                    message=message,
                    skill_id=selection.id,
                    expected_version=selection.expected_version,
                ),
                False,
            )
        try:
            package = capture_package(record.package_root)
            frozen = (package.root / "SKILL.md").read_bytes()
            if hashlib.sha256(frozen).hexdigest() != version:
                package.close()
                raise SkillPackageError(
                    "skill_changed_during_snapshot", "Skill 在加载时发生变化，请重试。"
                )
            frozen_catalog = SkillLoader().load((SkillRoot(record.source, package.root),))
            frozen_record = next(
                (
                    r
                    for r in frozen_catalog.entries
                    if r.canonical_entry_path == package.root / "SKILL.md"
                ),
                None,
            )
            if frozen_record is None:
                package.close()
                raise SkillPackageError("skill_invalid", "Skill 包内容无效，未激活。")
            if (frozen_record.version, frozen_record.allow_implicit_invocation) != (
                record.version,
                record.allow_implicit_invocation,
            ):
                package.close()
                raise SkillPackageError(
                    "skill_changed_during_snapshot", "Skill 在加载时发生变化，请重试。"
                )
        except (OSError, ValueError) as exc:
            return (
                None,
                SkillActivationIssue(
                    code=getattr(exc, "code", "skill_read_failed"),
                    message=str(exc),
                    skill_id=selection.id,
                ),
                False,
            )
        return (
            ActivatedSkill(
                record=record,
                contents=contents,
                version=version,
                package=package,
                invocation_kind=invocation_kind,
            ),
            None,
            False,
        )

    def _set_watcher_state(self, state: SkillWatcherState) -> None:
        with self._lock:
            self._watcher_state = state
