"""Owner-scheduled wakeup claiming, driving, and the core-owned ticker.

A due wakeup is claimed durably, delivered as a fact, driven as a governed run
under its session lock, and settled at the run terminal. The manager owns the
ticker thread state (tick report, dispatch mode, worker threads); the host
supplies locks, the store, and run driving.
"""

from __future__ import annotations

import logging
import threading
from collections.abc import Sequence
from contextlib import AbstractContextManager
from dataclasses import dataclass
from pathlib import Path
from threading import Lock
from typing import TYPE_CHECKING, Literal, Protocol
from uuid import uuid4

from ..cancellation import Cancellation
from ..events import EventType
from ..execution import _Cursor, _Execution, bound_session_events, committed_event
from ..fact_delivery import FactDelivery
from ..log_context import bind_log_context
from ..plugins import PluginRuntime
from ..storage.store import SessionRecord, SessionStatus, SqliteStore, StoreConflict, WakeupRecord, WakeupSkip
from ._turn_contracts import CoreRunStatus
from .turn_execution import CoreResult

if TYPE_CHECKING:
    from .turn_execution import TurnDriver

logger = logging.getLogger(__name__)

#: Bound asynchronous wakeup workers so a due backlog cannot create one thread per row.
#: Explicit `tick()` calls remain synchronous and are not subject to this budget.
MAX_ACTIVE_WAKEUP_RUNS = 8


@dataclass(frozen=True, slots=True)
class WakeupTickStatus:
    """Last wakeup tick's bounded claim/skip/error report (never a delivery log)."""

    at_ms: int | None
    claimed: tuple[str, ...]
    skipped: tuple[WakeupSkip, ...]
    error: str | None


@dataclass(frozen=True, slots=True)
class WakeupDriveOutcome:
    """Terminal report of one claimed wakeup's driven run."""

    fired: str
    session_id: str
    status: CoreRunStatus
    wakeup_status: str


@dataclass(frozen=True, slots=True)
class WakeupTickOutcome:
    """What one tick claimed and drove; ``fired`` names the first driven wakeup."""

    fired: str | None
    fired_ids: tuple[str, ...] = ()
    session_id: str | None = None
    status: CoreRunStatus | Literal["dispatched"] | None = None
    wakeup_status: str | None = None
    skipped: tuple[WakeupSkip, ...] = ()
    results: tuple[WakeupDriveOutcome, ...] = ()


class WakeupHost(Protocol):
    """Core capabilities required by the wakeup ticker and driver."""

    @property
    def turn_driver(self) -> TurnDriver: ...

    @property
    def store(self) -> SqliteStore: ...

    @property
    def workspace(self) -> Path: ...

    @property
    def revision_id(self) -> str: ...

    @property
    def plugin_runtime(self) -> PluginRuntime: ...

    @property
    def fact_delivery(self) -> FactDelivery: ...

    @property
    def session_locks_guard(self) -> Lock: ...

    @property
    def closed(self) -> bool: ...

    @property
    def shutdown_event(self) -> threading.Event: ...

    def ensure_open(self) -> None: ...

    def now_ms(self) -> int: ...

    def notify_commit(self) -> None: ...

    def session_lock(self, session_id: str) -> AbstractContextManager[None]: ...

    def register_run(self, session_id: str, run_id: str | None, abort: Cancellation) -> None: ...

    def unregister_run(self, session_id: str) -> None: ...


class WakeupManager:
    """Owner-scheduled wakeup claiming, driving, and the core-owned ticker."""

    def __init__(self, host: WakeupHost) -> None:
        self._host = host
        self._tick_lock = Lock()
        self._tick_state = WakeupTickStatus(at_ms=None, claimed=(), skipped=(), error=None)
        self._tick_mode = threading.local()
        self._workers: list[threading.Thread] = []

    def wakeup_tick_status(self) -> WakeupTickStatus:
        """Last wakeup tick's bounded claim/skip/error report (never a delivery log)."""
        with self._tick_lock:
            return self._tick_state

    def stop(self) -> None:
        """Join every async wakeup worker launched so far."""
        with self._host.session_locks_guard:
            workers, self._workers = self._workers, []
        for worker in workers:
            worker.join()

    def _record_wakeup_tick(
        self,
        *,
        claimed: Sequence[str],
        skipped: Sequence[WakeupSkip],
        error: str | None,
    ) -> None:
        with self._tick_lock:
            self._tick_state = WakeupTickStatus(
                at_ms=self._host.now_ms(),
                claimed=tuple(claimed)[:32],
                skipped=tuple(skipped)[:32],
                error=None if error is None else error[:500],
            )

    def tick(self, now_ms: int | None = None) -> WakeupTickOutcome:
        """Claim every currently due wakeup and drive the ones whose sessions can start.

        Explicit calls run each claimed turn synchronously. The core's own ticker
        marks its thread-local dispatch mode and launches each claimed turn on its
        own worker under that session's lock, so a long run never blocks the ticker
        or another due session.
        """
        self._host.ensure_open()
        now = self._host.now_ms() if now_ms is None else now_ms
        if type(now) is not int or now < 0:
            raise ValueError("now_ms must be a non-negative integer")
        async_dispatch = bool(getattr(self._tick_mode, "async_dispatch", False))
        claim_limit: int | None = None
        if async_dispatch:
            with self._host.session_locks_guard:
                self._workers = [worker for worker in self._workers if worker.is_alive()]
                active_workers = len(self._workers)
            claim_limit = MAX_ACTIVE_WAKEUP_RUNS - active_workers
            if claim_limit <= 0:
                self._record_wakeup_tick(claimed=(), skipped=(), error=None)
                return WakeupTickOutcome(fired=None)
        claims, skipped = self._host.store.claim_due_wakeups(
            str(self._host.workspace),
            now,
            revision_id=self._host.revision_id,
            eligible_owners=self._host.plugin_runtime.observer_owners.get("wakeup_fired", ()),
            limit=claim_limit,
        )
        skipped_tuple = tuple(skipped)[:32]
        self._record_wakeup_tick(claimed=[wakeup.wakeup_id for wakeup, _session in claims], skipped=skipped, error=None)
        if not claims:
            return WakeupTickOutcome(fired=None, skipped=skipped_tuple)
        self._host.notify_commit()
        if async_dispatch:
            for wakeup, session in claims:
                self._launch_claimed_wakeup(wakeup, session)
            first_wakeup, first_session = claims[0]
            return WakeupTickOutcome(
                fired=first_wakeup.wakeup_id,
                fired_ids=tuple(wakeup.wakeup_id for wakeup, _session in claims),
                session_id=first_session.session_id,
                status="dispatched",
                wakeup_status="claimed",
                skipped=skipped_tuple,
            )
        results = tuple(self._drive_claimed_wakeup(wakeup, session) for wakeup, session in claims)
        first = results[0]
        return WakeupTickOutcome(
            fired=first.fired,
            fired_ids=tuple(wakeup.wakeup_id for wakeup, _session in claims),
            session_id=first.session_id,
            status=first.status,
            wakeup_status=first.wakeup_status,
            skipped=skipped_tuple,
            results=results if len(results) > 1 else (),
        )

    def _launch_claimed_wakeup(self, wakeup: WakeupRecord, session: SessionRecord) -> None:
        """Run one already-claimed wakeup turn on its own worker."""
        worker = threading.Thread(
            target=self.drive_claimed_wakeup_safely,
            args=(wakeup, session),
            name=f"CoreWakeup:{session.session_id[:16]}",
            daemon=True,
        )
        with self._host.session_locks_guard:
            live = [item for item in self._workers if item.is_alive()]
            live.append(worker)
            self._workers = live
        worker.start()

    def drive_claimed_wakeup_safely(self, wakeup: WakeupRecord, session: SessionRecord) -> None:
        try:
            self._drive_claimed_wakeup(wakeup, session)
        except Exception as exc:
            message = f"wakeup {wakeup.wakeup_id} run failed: {type(exc).__name__}: {exc}"
            try:
                self._host.store.abandon_claimed_wakeup(
                    wakeup.wakeup_id,
                    reason=message,
                    eligible_owners=self._host.plugin_runtime.observer_owners.get("run_finished", ()),
                )
            except Exception as recovery_exc:
                logger.error("wakeup %s claim cleanup failed: %s: %s", wakeup.wakeup_id, type(recovery_exc).__name__, recovery_exc)
            # The newly committed terminal event still needs its fact delivery; leaving it
            # only for startup replay would delay the owner's settlement indefinitely.
            try:
                self._host.fact_delivery.replay_pending()
            except Exception as delivery_exc:
                logger.warning("wakeup %s finish replay failed: %s: %s", wakeup.wakeup_id, type(delivery_exc).__name__, delivery_exc)
            self._record_wakeup_tick(claimed=(), skipped=(), error=message)
            logger.warning("%s", message)

    def _drive_claimed_wakeup(self, wakeup: WakeupRecord, session: SessionRecord) -> WakeupDriveOutcome:
        """Drive one claimed wakeup under its session lock and report its terminal status."""
        wakeup_id = wakeup.wakeup_id
        root_id = wakeup.root_id
        run_id = wakeup.claim_run_id or session.run_id or ""
        wakeup_sequence = session.last_event_sequence
        logical_turn = uuid4().hex
        abort = Cancellation()
        self._host.register_run(session.session_id, run_id, abort)
        try:
            with (
                bind_log_context(session_id=session.session_id, run_id=run_id, revision_id=session.active_revision_id),
                self._host.session_lock(session.session_id),
            ):
                self._host.ensure_open()
                # Commands may commit beside this run without a session run lock. Re-read
                # the tip under the lock so the driver's in-memory prefix matches durable
                # order; the claim event itself stays addressed by its recorded sequence.
                current = self._host.store.session(session.session_id)
                if current.run_id != run_id:
                    raise StoreConflict(f"wakeup {wakeup_id!r} claim was superseded by run {current.run_id!r}")
                cursor = _Cursor(root_id=root_id, logical_turn=logical_turn)
                execution = _Execution(current, cursor, bound_session_events(self._host.store, current), run_id)
                self._host.fact_delivery.deliver(
                    execution,
                    (committed_event(execution, wakeup_sequence, EventType.WAKEUP_FIRED),),
                )
                result = self._host.turn_driver.drive(execution)
        finally:
            self._host.unregister_run(session.session_id)
        terminal = self._wakeup_terminal_status(result)
        if terminal is not None:
            # The run-finished commit already settled the claim atomically; this
            # idempotent call keeps the explicit tick contract when a driver
            # returns a terminal result without a new claim row.
            self._host.store.complete_wakeup(wakeup_id, terminal)
        return WakeupDriveOutcome(
            fired=wakeup_id,
            session_id=session.session_id,
            status=result.status,
            wakeup_status=terminal if terminal is not None else "claimed",
        )

    @staticmethod
    def _wakeup_terminal_status(result: CoreResult) -> Literal["completed", "failed", "cancelled"] | None:
        """The wakeup settlement a run result implies, or None while the run is parked."""
        if result.status in ("completed", "idle"):
            return "completed"
        if result.status == "failed":
            return "failed"
        if result.status in (SessionStatus.WAITING, SessionStatus.RUNNING, "waiting", "running", "queued"):
            return None
        if result.stop_cause in ("user_stop", "owner_cancel"):
            return "cancelled"
        return "failed"

    def loop(self) -> None:
        """Core-owned tick: claim every due wakeup, launch each run, never replay slots."""
        self._tick_mode.async_dispatch = True
        last_error: str | None = None
        try:
            while not self._host.closed:
                try:
                    outcome = self.tick()
                except Exception as exc:
                    message = f"{type(exc).__name__}: {exc}"
                    self._record_wakeup_tick(claimed=(), skipped=(), error=message)
                    if message != last_error:
                        logger.warning("wakeup tick failed: %s", message)
                        last_error = message
                    if self._host.shutdown_event.wait(1.0):
                        return
                    continue
                last_error = None
                if outcome.fired is not None:
                    continue
                with self._host.session_locks_guard:
                    self._workers = [item for item in self._workers if item.is_alive()]
                if self._host.shutdown_event.wait(1.0):
                    return
        finally:
            self._tick_mode.async_dispatch = False
