"""Injected wall clock drives storage timestamps deterministically."""

from __future__ import annotations

from pathlib import Path

from tests.fixtures.clock import FakeClock
from voidcode.core.storage.store import SqliteStore

_EPOCH_MS = 1_700_000_000_000


def test_store_timestamps_come_from_the_injected_clock(tmp_path: Path) -> None:
    clock = FakeClock(_EPOCH_MS)
    with SqliteStore(":memory:", clock=clock) as store:
        rev = store.put_revision({})
        store.record_workspace_revision(str(tmp_path), rev)
        # SessionRecord does not project created_at; read the stored column.
        store.create_session("s1", str(tmp_path), rev)
        created = store._connection.execute("SELECT created_at FROM sessions WHERE session_id = 's1'").fetchone()[0]
        assert created == _EPOCH_MS

        clock.advance(60_000)
        store.create_session("s2", str(tmp_path), rev)
        created2 = store._connection.execute("SELECT created_at FROM sessions WHERE session_id = 's2'").fetchone()[0]
        assert created2 == _EPOCH_MS + 60_000
