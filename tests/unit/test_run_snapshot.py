"""Historical results require exact immutable admission and output provenance."""

from unittest.mock import MagicMock

import pytest

from voidcode.core.engine.run_snapshot import read_admission_snapshot
from voidcode.core.events import EventType
from voidcode.core.storage.store import SqliteStore, StoreConflict, StoredEvent
from voidcode.sdk import RunAdmission


def _event(sequence: int, kind: EventType, payload: dict[str, object], *, run_id: str = "run") -> StoredEvent:
    return StoredEvent("session", sequence, run_id, kind, "core", "agent", "revision", payload)


@pytest.mark.parametrize(
    "wrong",
    [
        _event(3, EventType.MODEL_TURN, {}, run_id="unrelated"),
        _event(2, EventType.MODEL_TURN, {}),
        _event(3, EventType.RUN_RESUMED, {}),
    ],
)
def test_terminal_does_not_borrow_nonadjacent_or_unrelated_output(wrong: StoredEvent) -> None:
    store = MagicMock(spec=SqliteStore)
    receipt = RunAdmission("session", "run", "revision", 1)
    admitted = _event(1, EventType.USER_MESSAGE, {"trigger": "user"})
    store.events.side_effect = [(admitted,), (wrong,)]
    store.latest_run_outcome.return_value = _event(4, EventType.RUN_COMPLETED, {})
    with pytest.raises(StoreConflict, match="no committed output provenance"):
        read_admission_snapshot(store, "session", receipt, include_result=True)


def test_snapshot_pending_resume_and_receipt_only() -> None:
    store = MagicMock(spec=SqliteStore)
    receipt = RunAdmission("session", "run", "revision", 1)
    admitted = _event(1, EventType.USER_MESSAGE, {"trigger": "user"})
    store.events.return_value = (admitted,)
    assert read_admission_snapshot(store, "session", receipt, include_result=False).matched
    store.latest_run_outcome.assert_not_called()
    store.latest_run_outcome.return_value = _event(4, EventType.RUN_RESUMED, {})
    snapshot = read_admission_snapshot(store, "session", receipt, include_result=True)
    assert snapshot.matched and snapshot.result is None
    store.latest_run_outcome.assert_called_once_with("session", "run", after_sequence=1)
