"""Claim background actions and track their cancellation and worker lifetime."""

from __future__ import annotations

import os
import threading
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Literal, Protocol
from uuid import uuid4

from ..sdk.hooks import StopCause
from .storage.store import ContinuationRecord, ContinuationStatus, SessionRecord, SqliteStore, StoreConflict

if TYPE_CHECKING:
    from .background_execution import BackgroundExecution


@dataclass(slots=True)
class _Driver:
    abort: threading.Event = field(default_factory=threading.Event)
    cause: StopCause | None = None

    def cancel(self, cause: StopCause) -> None:
        self.cause = cause
        self.abort.set()


class BackgroundActionHost(Protocol):
    """The core capabilities the registry may use, stated explicitly."""

    @property
    def workspace(self) -> Path: ...

    @property
    def store(self) -> SqliteStore: ...

    @property
    def closed(self) -> bool: ...

    def ensure_open(self) -> None: ...

    def session(self, session_id: str) -> SessionRecord: ...

    @property
    def background_execution(self) -> BackgroundExecution: ...

    def sweep_expired_asks(self) -> None: ...

    def cancel_foreground_tool_requests(
        self,
        session_id: str,
        composition_id: str,
        *,
        status: Literal["cancelled", "interrupted", "core_lost", "budget_exhausted"],
        stop_cause: StopCause | None,
        reason: str,
    ) -> None: ...


class BackgroundActionRegistry:
    """Own the claim loop and every live-driver handle for one core process."""

    def __init__(self, host: BackgroundActionHost) -> None:
        self._host = host
        self._live: dict[str, _Driver] = {}
        self._claiming = False
        self._workers = 0
        self._cond = threading.Condition()
        self._tool_wait_cond = threading.Condition()
        self._identity = {"pid": os.getpid(), "core": uuid4().hex}

    def notify(self) -> None:
        with self._cond:
            self._cond.notify_all()

    def notify_tool_waiters(self) -> None:
        with self._tool_wait_cond:
            self._tool_wait_cond.notify_all()

    def claim_live(self, record: ContinuationRecord) -> bool:
        """Whether one claimed background row is driven by this process right now."""
        return self.is_live(record.continuation_id)

    def is_live(self, action_id: str) -> bool:
        with self._cond:
            return action_id in self._live

    def abort_event(self, action_id: str) -> threading.Event | None:
        with self._cond:
            driver = self._live.get(action_id)
            return driver.abort if driver else None

    def abort_cause(self, action_id: str) -> StopCause | None:
        with self._cond:
            driver = self._live.get(action_id)
            return driver.cause if driver else None

    def stop_cause(self, action_id: str) -> StopCause:
        return self.abort_cause(action_id) or "shutdown"

    def park(self) -> None:
        """Give live plugin drivers a bounded window to stop before activation."""
        self.signal_stop()
        with self._cond:
            self._cond.wait_for(lambda: not self._live, timeout=30.0)

    def quiesce(self) -> None:
        """After the claim loop exits, wait through the last parent resumption."""
        with self._cond:
            self._cond.wait_for(lambda: not self._workers)

    def signal_stop(self) -> None:
        with self._cond:
            for driver in self._live.values():
                driver.cancel("shutdown")
            self._cond.notify_all()
        self.notify_tool_waiters()

    def settle_driver(self, action_id: str) -> None:
        """Forget one finished driver and wake every lifecycle/tool waiter."""
        with self._cond:
            self._live.pop(action_id, None)
            self._cond.notify_all()
        self.notify_tool_waiters()

    def wait_for_tool_outcome[T](self, check: Callable[[], T | None]) -> T | None:
        """Atomically check for a tool-wait outcome and wait one notification for it."""
        with self._tool_wait_cond:
            outcome = check()
            if outcome is not None:
                return outcome
            self._tool_wait_cond.wait()
            return check()

    def start(self) -> threading.Thread:
        """Start the claim loop and return its worker thread."""
        worker = threading.Thread(target=self._loop, name="CoreBackgroundLoop", daemon=True)
        worker.start()
        return worker

    def _loop(self) -> None:
        """Claim pending background actions and drive each on its own thread."""
        host = self._host
        while True:
            with self._cond:
                if host.closed:
                    return
                self._claiming = True
            try:
                try:
                    claimed = host.store.claim_background_action(workspace=str(host.workspace), claim_identity=self._identity)
                except StoreConflict:
                    claimed = None
                if claimed is not None:
                    self._start_driver(claimed)
                    continue
            finally:
                with self._cond:
                    self._claiming = False
                    self._cond.notify_all()
            with self._cond:
                if host.closed:
                    return
                self._cond.wait(timeout=1.0)
            if not host.closed:
                host.sweep_expired_asks()

    def _start_driver(self, claimed: ContinuationRecord) -> None:
        driver = _Driver()
        worker = threading.Thread(
            target=self._drive,
            args=(claimed, driver),
            name=f"CoreBackground-{claimed.continuation_id[:8]}",
            daemon=True,
        )
        with self._cond:
            if self._host.closed:
                driver.cancel("shutdown")
            self._live[claimed.continuation_id] = driver
            try:
                worker.start()
            except BaseException:
                self._live.pop(claimed.continuation_id)
                raise
            self._workers += 1

    def _drive(self, claimed: ContinuationRecord, driver: _Driver) -> None:
        try:
            self._host.background_execution.drive(claimed, driver.abort)
        finally:
            with self._cond:
                self._workers -= 1
                self._cond.notify_all()

    def cancel_action(self, session_id: str, owner: str, action_id: str, reason: str = "owner cancellation") -> bool:
        """Cancel one live or pending foreground composition and its deferred tool requests."""
        host = self._host
        host.ensure_open()
        record = host.store.background_action(action_id)
        if record is None or record.owner != owner or record.session_id != session_id:
            return False
        if record.status in (ContinuationStatus.COMPLETED, ContinuationStatus.FAILED, ContinuationStatus.CANCELLED):
            return False
        with self._cond:
            driver = self._live.get(action_id)
            if driver is not None:
                driver.cancel("owner_cancel")
                self._cond.notify_all()
        if driver is not None:
            self.notify_tool_waiters()
        host.cancel_foreground_tool_requests(
            session_id,
            action_id,
            status="cancelled",
            stop_cause="owner_cancel",
            reason=reason,
        )
        if driver is not None:
            return True
        try:
            host.store.complete_background_action(action_id, status=ContinuationStatus.CANCELLED)
        except StoreConflict:
            return False
        with self._cond:
            self._cond.notify_all()
        self.notify_tool_waiters()
        return True

    def has_active_workers(self) -> bool:
        """Whether any foreground-composition worker is claiming, running, or adopting."""
        with self._cond:
            return self._workers > 0 or self._claiming > 0
