"""Session payload shared by the CLI and RPC transport."""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from voidcode.core.storage.store import SessionRecord


def session_payload(
    record: SessionRecord,
    *,
    summary: str | None = None,
    created_at: int | None = None,
    updated_at: int | None = None,
    forked_from_session_id: str | None = None,
    forked_through_sequence: int | None = None,
) -> dict[str, object]:
    payload: dict[str, object] = {
        "session_id": record.session_id,
        "workspace": record.workspace,
        "status": record.status.value,
        "active_revision_id": record.active_revision_id,
        "run_id": record.run_id,
        "turn": record.turn,
        "last_event_sequence": record.last_event_sequence,
    }
    if summary is not None:
        payload["summary"] = summary
    if created_at is not None:
        payload["created_at"] = created_at
    if updated_at is not None:
        payload["updated_at"] = updated_at
    if record.archived_at is not None:
        payload["archived_at"] = record.archived_at
    if forked_from_session_id is not None:
        payload["forked_from_session_id"] = forked_from_session_id
    if forked_through_sequence is not None:
        payload["forked_through_sequence"] = forked_through_sequence
    return payload
