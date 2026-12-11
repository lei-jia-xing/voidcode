"""Injected wall clock drives storage stamps and the wakeup ticker's default now."""

from __future__ import annotations

from pathlib import Path

from tests.fixtures.clock import FakeClock
from tests.fixtures.core_factory import open_core_for_test
from voidcode.core.engine._lifecycle import WakeupTickOutcome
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


def test_wakeup_tick_default_now_comes_from_the_injected_clock(tmp_path: Path) -> None:
    clock = FakeClock(_EPOCH_MS)
    core = open_core_for_test(tmp_path, clock=clock)
    real_tick = core.tick

    def _idle(now_ms: int | None = None, **_kwargs: object) -> WakeupTickOutcome:
        return WakeupTickOutcome(fired=None)

    core.tick = _idle  # type: ignore[method-assign]
    try:
        session_id = core.create_session("sess").session_id
        core.store.schedule_wakeup(
            "wake-clock",
            "cron",
            str(core.workspace),
            session_id,
            {"text": "hi", "kind": "cron"},
            _EPOCH_MS + 5_000,
            role="user",
        )

        # Default tick now derives from the fake clock: not yet due.
        assert real_tick().fired is None

        clock.advance(5_000)
        outcome = real_tick()
        assert outcome.fired == "wake-clock"
    finally:
        core.tick = real_tick  # type: ignore[method-assign]
