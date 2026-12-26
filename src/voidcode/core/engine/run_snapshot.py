"""Read exact admitted run outcomes from immutable storage facts."""

from __future__ import annotations

from collections.abc import Mapping

from ...sdk._client_admission import AdmissionReceipt, QueuedAdmission, RunAdmission
from ...sdk._client_run_models import AdmissionSnapshot, RunResult
from ...sdk.codec import decode_provider_result
from ..events import EventType
from ..storage.store import SqliteStore, StoreConflict


def read_admission_snapshot(store: SqliteStore, session_id: str, receipt: AdmissionReceipt, *, include_result: bool) -> AdmissionSnapshot:
    """The caller has authenticated workspace ownership of this session."""
    if receipt.session_id != session_id:
        raise ValueError("admission receipt belongs to another session")
    if include_result and not isinstance(receipt, RunAdmission):
        raise ValueError("queued admissions do not name a run result")

    events = store.events(session_id, after_sequence=receipt.sequence - 1, until_sequence=receipt.sequence, limit=1)
    event = events[0] if events else None
    if event is None or event.sequence != receipt.sequence or event.revision_id != receipt.revision_id:
        return AdmissionSnapshot(False)
    if isinstance(receipt, QueuedAdmission):
        return AdmissionSnapshot(event.event_type == EventType.FOLLOWUP_QUEUED and event.payload.get("continuation_id") == receipt.continuation_id)
    if event.event_type != EventType.USER_MESSAGE or event.run_id != receipt.run_id or event.payload.get("trigger") != "user":
        return AdmissionSnapshot(False)
    if not include_result:
        return AdmissionSnapshot(True)

    terminal = store.latest_run_outcome(session_id, receipt.run_id, after_sequence=receipt.sequence)
    if terminal is None or terminal.event_type == EventType.RUN_RESUMED:
        return AdmissionSnapshot(True)
    output: str | None = None
    if terminal.event_type == EventType.RUN_COMPLETED or "output_parse_error" in terminal.payload:
        if "output" in terminal.payload:
            value = terminal.payload["output"]
            if value is not None and not isinstance(value, str):
                raise StoreConflict("invalid committed output")
            output = value
        else:
            previous = store.events(session_id, after_sequence=terminal.sequence - 2, until_sequence=terminal.sequence - 1, limit=1)
            if (
                not previous
                or previous[0].sequence != terminal.sequence - 1
                or previous[0].run_id != receipt.run_id
                or previous[0].event_type != EventType.MODEL_TURN
            ):
                raise StoreConflict("terminal result has no committed output provenance")
            wire = previous[0].payload.get("result")
            if not isinstance(wire, Mapping):
                raise StoreConflict("invalid committed provider result")
            output = decode_provider_result(wire).output

    status = {EventType.RUN_COMPLETED: "completed", EventType.RUN_FAILED: "failed", EventType.RUN_INTERRUPTED: "interrupted"}[
        EventType(terminal.event_type)
    ]
    body: dict[str, object] = {
        "session_id": terminal.session_id,
        "run_id": terminal.run_id,
        "revision_id": terminal.revision_id,
        "status": status,
        "output": output,
        "error": terminal.payload.get("error") if status == "failed" else terminal.payload.get("reason") if status == "interrupted" else None,
        "stop_cause": "completed" if status == "completed" else "error" if status == "failed" else terminal.payload.get("stop_cause"),
        "admission": receipt.as_payload(),
    }
    for key in ("budget_exhaustion", "output_data", "output_parse_error"):
        if terminal.payload.get(key) is not None:
            body[key] = terminal.payload[key]
    return AdmissionSnapshot(True, RunResult.from_payload(body))
