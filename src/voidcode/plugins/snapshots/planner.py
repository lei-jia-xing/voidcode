"""Lineage-aware snapshot restore planning, execution, and declarative UiView builders."""

from __future__ import annotations

import hashlib
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

from voidcode.capabilities.atomic_file import replace_file
from voidcode.sdk import ui
from voidcode.sdk.services import (
    ArtifactReadLimitExceeded,
    ArtifactReadStalled,
    ArtifactReference,
    ArtifactServices,
    PluginServices,
    read_artifact_bytes,
)
from voidcode.sdk.ui import UiNode, UiViewData, ViewAction

from .models import (
    PlanStatus,
    SessionForkLink,
    SnapshotExternalEntry,
    SnapshotFileEntry,
    SnapshotsState,
    normalize_workspace_relative,
)


@dataclass(frozen=True, slots=True)
class RestoreFilePlan:
    path: str
    status: PlanStatus
    target_existed: bool
    target_artifact: ArtifactReference | None
    expected_current_existed: bool
    expected_current_sha256: str | None
    reason: str | None = None

    def as_payload(self) -> dict[str, object]:
        return {
            "path": self.path,
            "status": self.status,
            "target_existed": self.target_existed,
            "target_artifact": None if self.target_artifact is None else self.target_artifact.as_payload(),
            "expected_current_existed": self.expected_current_existed,
            "expected_current_sha256": self.expected_current_sha256,
            "reason": self.reason,
        }


@dataclass(frozen=True, slots=True)
class ExternalToolWarning:
    tool_name: str
    count: int

    def as_payload(self) -> dict[str, object]:
        return {"tool_name": self.tool_name, "count": self.count}


@dataclass(frozen=True, slots=True)
class RestorePlan:
    session_id: str
    through_sequence: int
    files: tuple[RestoreFilePlan, ...]
    external_warnings: tuple[ExternalToolWarning, ...]

    @property
    def restorable_count(self) -> int:
        return sum(1 for item in self.files if item.status in ("restore", "delete"))

    @property
    def conflict_count(self) -> int:
        return sum(1 for item in self.files if item.status == "conflict")

    @property
    def uncaptured_count(self) -> int:
        return sum(1 for item in self.files if item.status == "uncaptured")

    @property
    def actionable_count(self) -> int:
        return self.restorable_count + self.conflict_count + self.uncaptured_count

    def as_payload(self) -> dict[str, object]:
        return {
            "session_id": self.session_id,
            "through_sequence": self.through_sequence,
            "file_count": len(self.files),
            "actionable_count": self.actionable_count,
            "restorable_count": self.restorable_count,
            "conflict_count": self.conflict_count,
            "uncaptured_count": self.uncaptured_count,
            "files": [item.as_payload() for item in self.files],
            "external_warnings": [warn.as_payload() for warn in self.external_warnings],
        }


@dataclass(frozen=True, slots=True)
class RestoreReceipt:
    session_id: str
    through_sequence: int
    restored: tuple[str, ...]
    deleted: tuple[str, ...]
    already_clean: tuple[str, ...]
    skipped_conflicts: tuple[str, ...]
    uncaptured: tuple[str, ...]
    external_warnings: tuple[ExternalToolWarning, ...]

    def as_payload(self) -> dict[str, object]:
        return {
            "session_id": self.session_id,
            "through_sequence": self.through_sequence,
            "restored": list(self.restored),
            "deleted": list(self.deleted),
            "already_clean": list(self.already_clean),
            "skipped_conflicts": list(self.skipped_conflicts),
            "uncaptured": list(self.uncaptured),
            "external_warnings": [warn.as_payload() for warn in self.external_warnings],
        }


def resolve_session_fork_link(services: PluginServices, session_id: str) -> SessionForkLink | None:
    """Locate ``core.session_rewound`` provenance on a derived session without decoding unrelated payloads."""
    _ = session_id
    after = 0
    rewound_seq: int | None = None
    while True:
        page = services.read_events(after_sequence=after, limit=200, include_payload=False)
        if not page:
            break
        for ev in page:
            if ev.event_type == "core.session_rewound":
                rewound_seq = ev.sequence
        after = page[-1].sequence
        if len(page) < 200:
            break
    if rewound_seq is None:
        return None
    full_page = services.read_events(after_sequence=max(0, rewound_seq - 1), limit=1, include_payload=True)
    if not full_page or full_page[0].sequence != rewound_seq:
        return None
    payload = full_page[0].payload
    if payload is None:
        return None
    src = payload.get("source_session_id")
    seq = payload.get("through_sequence")
    if isinstance(src, str) and src and type(seq) is int and seq >= 0:
        return SessionForkLink(source_session_id=src, through_sequence=seq)
    return None


def _active_spans(state: SnapshotsState, *, session_id: str, through_sequence: int) -> tuple[tuple[str, int, int | None], ...]:
    """Build chronological ``(session_id, min_exclusive, max_inclusive)`` spans back to ``through_sequence``."""
    spans: list[tuple[str, int, int | None]] = []
    cur_sid = session_id
    high: int | None = None
    seen: set[str] = set()
    while cur_sid and cur_sid not in seen:
        seen.add(cur_sid)
        link = state.fork_links.get(cur_sid)
        if link is not None and through_sequence <= link.through_sequence:
            # Derived session kept events 1..through_sequence and added new activity at > through_sequence + 1.
            spans.append((cur_sid, link.through_sequence + 1, high))
            cur_sid = link.source_session_id
            high = link.through_sequence
            continue
        spans.append((cur_sid, through_sequence, high))
        break
    spans.reverse()
    return tuple(spans)


def _descendant_sessions(state: SnapshotsState, spans: tuple[tuple[str, int, int | None], ...]) -> set[str]:
    """Collect delegated child sessions spawned within any active span (recursively)."""
    children_by_parent: dict[str, list[tuple[str, int]]] = {}
    for child_sid, link in state.child_links.items():
        children_by_parent.setdefault(link.parent_session_id, []).append((child_sid, link.parent_sequence))
    forks_of: dict[str, list[str]] = {}
    for f_sid, f_link in state.fork_links.items():
        forks_of.setdefault(f_link.source_session_id, []).append(f_sid)

    included: set[str] = set()
    queue: list[str] = []

    def _enqueue(sid: str) -> None:
        if sid not in included:
            included.add(sid)
            queue.append(sid)

    for sid, low_excl, high_incl in spans:
        for child_sid, parent_seq in children_by_parent.get(sid, ()):
            if parent_seq > low_excl and (high_incl is None or parent_seq <= high_incl):
                _enqueue(child_sid)
    while queue:
        parent_id = queue.pop(0)
        for child_sid, _ in children_by_parent.get(parent_id, ()):
            _enqueue(child_sid)
        for forked_sid in forks_of.get(parent_id, ()):
            _enqueue(forked_sid)
    return included


def _select_entries(
    state: SnapshotsState,
    *,
    session_id: str,
    through_sequence: int,
    child_cuts: Mapping[str, int] | None = None,
) -> tuple[tuple[SnapshotFileEntry, ...], tuple[SnapshotExternalEntry, ...]]:
    spans = _active_spans(state, session_id=session_id, through_sequence=through_sequence)
    span_rank = {sid: idx for idx, (sid, _low, _high) in enumerate(spans)}
    span_bounds = {sid: (low, high) for sid, low, high in spans}
    all_child_spans: list[tuple[str, int, int | None]] = []
    if child_cuts:
        for child_sid, child_cut in child_cuts.items():
            if child_sid == session_id or child_sid in span_bounds:
                continue
            c_spans = _active_spans(state, session_id=child_sid, through_sequence=child_cut)
            c_len = len(c_spans)
            for c_idx, (c_sid, c_low, c_high) in enumerate(c_spans):
                if c_sid not in span_bounds:
                    span_bounds[c_sid] = (c_low, c_high)
                    span_rank[c_sid] = max(0, len(spans) - c_len + c_idx)
                    all_child_spans.append((c_sid, c_low, c_high))
    descendants = _descendant_sessions(state, (*spans, *all_child_spans))
    descendants -= span_bounds.keys()
    chronological = bool(child_cuts or descendants)

    def _matches(sid: str, seq: int, order_idx: int) -> tuple[int, int, int] | None:
        if sid in span_bounds:
            low, high = span_bounds[sid]
            if seq > low and (high is None or seq <= high):
                rank = span_rank[sid]
                return (rank, order_idx, seq) if chronological else (rank, seq, order_idx)
            return None
        if sid in descendants:
            rank = max(0, len(spans) - 1) if chronological else len(spans)
            return (rank, order_idx, seq) if chronological else (rank, seq, order_idx)
        return None

    matched_files: list[tuple[tuple[int, int, int], SnapshotFileEntry]] = []
    for order_idx, entry in enumerate(state.file_entries):
        key = _matches(entry.session_id, entry.sequence, order_idx)
        if key is not None:
            matched_files.append((key, entry))
    matched_files.sort(key=lambda item: item[0])

    matched_ext: list[tuple[tuple[int, int, int], SnapshotExternalEntry]] = []
    for order_idx, ext in enumerate(state.external_entries):
        key = _matches(ext.session_id, ext.sequence, order_idx)
        if key is not None:
            matched_ext.append((key, ext))
    matched_ext.sort(key=lambda item: item[0])

    return tuple(item[1] for item in matched_files), tuple(item[1] for item in matched_ext)


def _read_live_file(path: Path, workspace_root: Path) -> tuple[bool, bytes | None, str | None, str | None]:
    """Return ``(exists, raw_bytes_or_None, sha256_or_None, refusal_reason)`` for a live path."""
    checked = normalize_workspace_relative(str(path), workspace_root)
    if checked is None:
        return True, None, None, "outside_workspace"
    resolved, _rel = checked
    if resolved.is_symlink():
        return True, None, None, "symlink"
    if not resolved.exists():
        return False, None, None, None
    if not resolved.is_file():
        return True, None, None, "non_regular_file"
    try:
        raw = resolved.read_bytes()
    except OSError:
        return True, None, None, "read_failed"
    return True, raw, hashlib.sha256(raw).hexdigest(), None


def _disk_sha256(path: Path, workspace_root: Path) -> tuple[bool, str | None, str | None]:
    """Return ``(exists, sha256_or_None, refusal_reason)`` for a live workspace path."""
    checked = normalize_workspace_relative(str(path), workspace_root)
    if checked is None:
        return True, None, "outside_workspace"
    resolved, _rel = checked
    if resolved.is_symlink():
        return True, None, "symlink"
    if not resolved.exists():
        return False, None, None
    if not resolved.is_file():
        return True, None, "non_regular_file"
    digest = hashlib.sha256()
    try:
        with resolved.open("rb") as handle:
            while chunk := handle.read(65536):
                digest.update(chunk)
    except OSError:
        return True, None, "read_failed"
    return True, digest.hexdigest(), None


def plan_restore(
    workspace: Path,
    state: SnapshotsState,
    *,
    session_id: str,
    through_sequence: int,
    include_conflicts: bool = False,
    child_cuts: Mapping[str, int] | None = None,
) -> RestorePlan:
    """Compute per-file undo actions and external side-effect warnings since ``through_sequence``."""
    workspace_root = workspace.resolve()
    file_entries, ext_entries = _select_entries(
        state,
        session_id=session_id,
        through_sequence=through_sequence,
        child_cuts=child_cuts,
    )

    by_path: dict[str, list[SnapshotFileEntry]] = {}
    for entry in file_entries:
        by_path.setdefault(entry.path, []).append(entry)

    file_plans: list[RestoreFilePlan] = []
    for rel_path in sorted(by_path):
        chain = by_path[rel_path]
        first = chain[0]
        last = chain[-1]
        target_existed = first.existed_before
        target_artifact = first.before_artifact
        target_sha = target_artifact.sha256 if target_artifact is not None else None
        baseline = state.disk_baselines.get(rel_path)
        if baseline is not None:
            expected_exists = baseline.existed
            expected_sha = baseline.sha256
        else:
            expected_exists = last.operation != "delete" and last.after_sha256 is not None
            expected_sha = last.after_sha256

        if target_existed and target_artifact is None:
            file_plans.append(
                RestoreFilePlan(
                    path=rel_path,
                    status="uncaptured",
                    target_existed=True,
                    target_artifact=None,
                    expected_current_existed=expected_exists,
                    expected_current_sha256=expected_sha,
                    reason=first.uncaptured_reason or "pre-change content was not captured",
                )
            )
            continue

        disk_exists, disk_sha, disk_err = _disk_sha256(workspace_root / rel_path, workspace_root)
        if disk_err is not None:
            file_plans.append(
                RestoreFilePlan(
                    path=rel_path,
                    status="uncaptured",
                    target_existed=target_existed,
                    target_artifact=target_artifact,
                    expected_current_existed=expected_exists,
                    expected_current_sha256=expected_sha,
                    reason=disk_err,
                )
            )
            continue

        if (not target_existed and not disk_exists) or (target_existed and disk_exists and disk_sha == target_sha):
            file_plans.append(
                RestoreFilePlan(
                    path=rel_path,
                    status="clean",
                    target_existed=target_existed,
                    target_artifact=target_artifact,
                    expected_current_existed=expected_exists,
                    expected_current_sha256=expected_sha,
                    reason="already matches checkpoint",
                )
            )
            continue

        conflict = not (disk_exists == expected_exists and disk_sha == expected_sha)
        if conflict and not include_conflicts:
            file_plans.append(
                RestoreFilePlan(
                    path=rel_path,
                    status="conflict",
                    target_existed=target_existed,
                    target_artifact=target_artifact,
                    expected_current_existed=expected_exists,
                    expected_current_sha256=expected_sha,
                    reason="modified on disk outside tracked tools",
                )
            )
            continue

        status: PlanStatus = "delete" if not target_existed else "restore"
        file_plans.append(
            RestoreFilePlan(
                path=rel_path,
                status=status,
                target_existed=target_existed,
                target_artifact=target_artifact,
                expected_current_existed=expected_exists,
                expected_current_sha256=expected_sha,
                reason="overwrites external disk changes" if conflict else None,
            )
        )

    counts: dict[str, int] = {}
    for ext in ext_entries:
        counts[ext.tool_name] = counts.get(ext.tool_name, 0) + 1
    warnings = tuple(ExternalToolWarning(tool_name=name, count=counts[name]) for name in sorted(counts))

    return RestorePlan(
        session_id=session_id,
        through_sequence=through_sequence,
        files=tuple(file_plans),
        external_warnings=warnings,
    )


def _read_artifact_bytes(services: ArtifactServices, ref: ArtifactReference) -> bytes:
    if ref.bytes == 0:
        return b""
    try:
        raw = read_artifact_bytes(services, ref.sha256, max_bytes=ref.bytes)
    except (ArtifactReadLimitExceeded, ArtifactReadStalled) as exc:
        raise ValueError(f"snapshot artifact {ref.sha256[:12]} failed integrity verification") from exc
    if hashlib.sha256(raw).hexdigest() != ref.sha256:
        raise ValueError(f"snapshot artifact {ref.sha256[:12]} failed integrity verification")
    return raw


def _prune_empty_parents(start_dir: Path, workspace_root: Path) -> None:
    cur = start_dir
    while cur != workspace_root and cur.is_relative_to(workspace_root):
        try:
            cur.rmdir()
        except OSError:
            break
        cur = cur.parent


def apply_restore(
    workspace: Path,
    plan: RestorePlan,
    services: ArtifactServices,
    *,
    include_conflicts: bool = False,
) -> RestoreReceipt:
    """Apply validated file restores and deletions from ``plan`` safely inside ``workspace``."""
    workspace_root = workspace.resolve()
    payloads: dict[str, bytes] = {}
    for item in plan.files:
        if item.status == "restore":
            assert item.target_artifact is not None
            payloads[item.path] = _read_artifact_bytes(services, item.target_artifact)

    restored: list[str] = []
    deleted: list[str] = []
    already_clean: list[str] = []
    skipped_conflicts: list[str] = []
    uncaptured: list[str] = []

    for item in plan.files:
        if item.status == "clean":
            already_clean.append(item.path)
            continue
        if item.status == "uncaptured":
            uncaptured.append(item.path)
            continue
        if item.status == "conflict":
            skipped_conflicts.append(item.path)
            continue

        checked = normalize_workspace_relative(item.path, workspace_root)
        if checked is None:
            uncaptured.append(item.path)
            continue
        target_path, rel_path = checked

        # Re-verify disk state right before mutating to prevent TOCTOU clobbering.
        disk_exists, disk_bytes, disk_sha, disk_err = _read_live_file(target_path, workspace_root)
        if disk_err is not None:
            uncaptured.append(rel_path)
            continue
        if not include_conflicts and not (disk_exists == item.expected_current_existed and disk_sha == item.expected_current_sha256):
            skipped_conflicts.append(rel_path)
            continue

        if item.status == "delete":
            if target_path.exists():
                target_path.unlink()
                _prune_empty_parents(target_path.parent, workspace_root)
            deleted.append(rel_path)
        elif item.status == "restore":
            target_path.parent.mkdir(parents=True, exist_ok=True)
            if not target_path.parent.resolve().is_relative_to(workspace_root):
                uncaptured.append(rel_path)
                continue
            raw = payloads[item.path]
            replace_file(target_path, raw, expected_content=disk_bytes if disk_exists else None)
            restored.append(rel_path)

    return RestoreReceipt(
        session_id=plan.session_id,
        through_sequence=plan.through_sequence,
        restored=tuple(restored),
        deleted=tuple(deleted),
        already_clean=tuple(already_clean),
        skipped_conflicts=tuple(skipped_conflicts),
        uncaptured=tuple(uncaptured),
        external_warnings=plan.external_warnings,
    )


def _warning_nodes(warnings: Sequence[ExternalToolWarning]) -> list[UiNode]:
    if not warnings:
        return []
    summary = ", ".join(f"{w.tool_name} x{w.count}" for w in warnings)
    return [
        ui.badge("External Side-Effect Boundary", highlight="warning"),
        ui.text(
            f"Recorded external execution tool(s) ({summary}) whose shell/process or child filesystem mutations are NOT in tracked file snapshots.",
            highlight="warning",
        ),
    ]


def build_preview_ui(plan: RestorePlan) -> UiViewData:
    """Build declarative UI overlay previewing one file-restore checkpoint plan."""
    nodes: list[UiNode] = [
        ui.row(
            ui.badge(
                f"{plan.restorable_count} undoable" if plan.restorable_count else "Nothing to undo",
                highlight="info" if plan.restorable_count else "dim",
            ),
            ui.text(f"Session {plan.session_id[:8]} · cut seq {plan.through_sequence}", highlight="dim"),
            justify="between",
        ),
        *_warning_nodes(plan.external_warnings),
    ]
    if plan.files:
        rows = tuple(
            (
                item.path,
                item.status,
                item.reason or (f"{item.target_artifact.bytes} B" if item.target_artifact is not None else "remove file"),
            )
            for item in plan.files
        )
        nodes.append(ui.table(("Path", "Action", "Detail"), rows))
    else:
        nodes.append(ui.text("No tracked workspace file modifications after this checkpoint.", highlight="dim"))

    actions: list[ViewAction] = []
    if plan.restorable_count > 0:
        actions.append(
            ViewAction(
                label=f"Restore {plan.restorable_count} file(s) safely",
                action="snapshots.restore",
                arguments={
                    "through_sequence": plan.through_sequence,
                    "source_session_id": plan.session_id,
                    "include_conflicts": False,
                },
            )
        )
    if plan.conflict_count > 0:
        actions.append(
            ViewAction(
                label=f"Force overwrite including {plan.conflict_count} conflict(s)",
                action="snapshots.restore",
                arguments={
                    "through_sequence": plan.through_sequence,
                    "source_session_id": plan.session_id,
                    "include_conflicts": True,
                },
            )
        )
    return UiViewData(root=ui.col(*nodes, gap=1), actions=tuple(actions))


def build_snapshots_overview_ui(
    state: SnapshotsState,
    *,
    session_id: str,
    recent_file_count: int,
    recent_warnings: Sequence[ExternalToolWarning],
    fork_origin: SessionForkLink | None = None,
) -> UiViewData:
    """Build ``/snapshots`` overview UI for the current session or its recent fork source."""
    nodes: list[UiNode] = [
        ui.kv(
            ("Session", session_id[:12]),
            ("Tracked Records", str(len(state.file_entries))),
            ("External Runs", str(len(state.external_entries))),
        ),
        *_warning_nodes(recent_warnings),
    ]
    actions: list[ViewAction] = []
    recent_entries = [entry for entry in state.file_entries if entry.session_id == session_id][-20:]
    if recent_entries:
        rows = tuple(
            (
                entry.path,
                entry.operation,
                f"seq {entry.sequence}",
                "absent"
                if not entry.existed_before
                else (f"{entry.before_artifact.bytes} B" if entry.before_artifact else entry.uncaptured_reason or "uncaptured"),
            )
            for entry in reversed(recent_entries)
        )
        nodes.append(ui.table(("Path", "Op", "Seq", "Pre-Image"), rows))
        actions.append(
            ViewAction(
                label=f"Undo {len(recent_entries)} tracked change(s) in current session",
                action="snapshots.restore",
                arguments={
                    "through_sequence": 0,
                    "source_session_id": session_id,
                    "include_conflicts": False,
                },
            )
        )
    else:
        nodes.append(
            ui.text(
                f"No tracked workspace mutations recorded directly in session {session_id[:8]}"
                + (f" (forked from {fork_origin.source_session_id[:8]} at seq {fork_origin.through_sequence})." if fork_origin else "."),
                highlight="dim",
            )
        )
    if fork_origin is not None and recent_file_count > 0:
        actions.append(
            ViewAction(
                label=f"Undo {recent_file_count} file(s) from rewound branch ({fork_origin.source_session_id[:8]})",
                action="snapshots.restore",
                arguments={
                    "through_sequence": fork_origin.through_sequence,
                    "source_session_id": fork_origin.source_session_id,
                    "include_conflicts": False,
                },
            )
        )
    return UiViewData(root=ui.col(*nodes, gap=1), actions=tuple(actions))
