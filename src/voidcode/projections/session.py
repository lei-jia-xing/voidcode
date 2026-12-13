"""Session inspection shared by the offline CLI, local client and RPC transport."""

from __future__ import annotations

from typing import TYPE_CHECKING

from voidcode.sdk.json_values import json_wire_object

if TYPE_CHECKING:
    from voidcode.core.engine import Core
    from voidcode.core.storage.event_stream import SessionSnapshot
    from voidcode.core.storage.store import StoredEvent


def event_fields(event: StoredEvent) -> dict[str, object]:
    return {
        "sequence": event.sequence,
        "type": event.event_type,
        "run_id": event.run_id,
        "revision_id": event.revision_id,
        "source": event.source,
        "actor": event.actor,
        "payload": json_wire_object(event.payload),
    }


def session_details(snapshot: SessionSnapshot) -> dict[str, object]:
    session = snapshot.session
    checkpoint = snapshot.checkpoint
    payload: dict[str, object] = {
        "session_id": session.session_id,
        "status": session.status.value,
        "run_id": session.run_id,
        "revision_id": session.active_revision_id,
        "turn": session.turn,
        "last_event_sequence": session.last_event_sequence,
        "checkpoint": None if checkpoint is None else {"kind": checkpoint.kind.value, "payload": json_wire_object(checkpoint.payload)},
    }
    if session.archived_at is not None:
        payload["archived_at"] = session.archived_at
    if snapshot.events is not None:
        payload["events"] = [event_fields(event) for event in snapshot.events]
    return payload


def show_session(core: Core, session_id: str, *, events: bool = False) -> dict[str, object]:
    core.ensure_open()
    return session_details(core.store.session_snapshot(session_id, workspace=str(core.workspace), events=events))
