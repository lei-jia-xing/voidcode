"""Claim background actions and track their cancellation and worker lifetime."""

from __future__ import annotations

import os
import threading
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Literal, Protocol
from uuid import uuid4

from ..sdk.hooks import StopCause
from .plugins import PluginRuntime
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


@dataclass(frozen=True, slots=True)
class BackgroundActionWaitEntry:
    """One settled (or timed-out) background action as reported to waiters.

    ``status`` is the stored continuation status, or ``"interrupted"`` for the
    derived report of a claimed-but-unattended row (never a stored status).
    """

    action_id: str
    status: ContinuationStatus | Literal["interrupted"]
    error: str | None = None

    def as_payload(self) -> dict[str, object]:
        payload: dict[str, object] = {
            "action_id": self.action_id,
            "status": self.status.value if isinstance(self.status, ContinuationStatus) else self.status,
        }
        if self.error is not None:
            payload["error"] = self.error
        return payload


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

    def cancel_background_tool_requests(
        self,
        session_id: str,
        action_id: str,
        *,
        status: Literal["cancelled", "interrupted", "core_lost", "budget_exhausted"],
        stop_cause: StopCause | None,
        reason: str,
    ) -> None: ...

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

    def wire(self, runtime: PluginRuntime) -> None:
        """Bind one runtime's background projections to this process's live driver registry."""
        runtime.background_action_notify_callback = self.notify
        runtime.background_claim_live_callback = self.claim_live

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
        """Cancel one owner action and only its own queued or in-flight tool requests."""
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
        action = record.payload.get("action")
        foreground = isinstance(action, Mapping) and action.get("kind") == "foreground_composition"
        cancel_requests = host.cancel_foreground_tool_requests if foreground else host.cancel_background_tool_requests
        cancel_requests(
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

    def wait_actions(
        self,
        session_id: str,
        *,
        action_id: str | None = None,
        timeout_seconds: float = 300.0,
    ) -> tuple[BackgroundActionWaitEntry, ...]:
        """Wait until this session's background actions settle; raise when one failed."""
        host = self._host
        host.ensure_open()
        host.session(session_id)
        if action_id is not None:
            return (self._wait_one(session_id, action_id, timeout_seconds=timeout_seconds),)
        deadline = time.monotonic() + max(0.0, float(timeout_seconds))
        while True:
            pending = host.store.pending_background_actions(session_id)
            with self._cond:
                live = set(self._live)
            waited = [record for record in pending if record.status is ContinuationStatus.PENDING or record.continuation_id in live]
            if not waited:
                # A claimed row outside the live set is stale — unless a claim is
                # in flight, in which case its completion notifies this cond.
                with self._cond:
                    if self._claiming:
                        self._cond.wait(timeout=max(0.0, deadline - time.monotonic()))
                pending = host.store.pending_background_actions(session_id)
                with self._cond:
                    live = set(self._live)
                waited = [record for record in pending if record.status is ContinuationStatus.PENDING or record.continuation_id in live]
                if waited:
                    continue
                return tuple(_stale_action_entry(record) for record in pending)
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return tuple(BackgroundActionWaitEntry(action_id=record.continuation_id, status=record.status) for record in waited)
            with self._cond:
                self._cond.wait(timeout=min(remaining, 0.2))
            # One round settled (or was notified): surface failures before waiting further,
            # so a failed action never hides behind a longer-running sibling.
            for record in waited:
                current = host.store.background_action(record.continuation_id)
                if current is None or current.status is not ContinuationStatus.FAILED:
                    continue
                raise RuntimeError(f"background action {current.continuation_id!r} failed" + _action_error_suffix(current))

    def _wait_one(self, session_id: str, action_id: str, *, timeout_seconds: float) -> BackgroundActionWaitEntry:
        """Wait for one exact action receipt, however it settled — even before this call."""
        store = self._host.store
        record = store.background_action(action_id)
        if record is None or record.session_id != session_id:
            raise ValueError(f"background action {action_id!r} does not belong to session {session_id!r}")
        deadline = time.monotonic() + max(0.0, float(timeout_seconds))
        while True:
            current = store.background_action(action_id)
            assert current is not None  # background rows are never deleted
            if current.status in (ContinuationStatus.COMPLETED, ContinuationStatus.FAILED, ContinuationStatus.CANCELLED):
                if current.status is ContinuationStatus.FAILED:
                    raise RuntimeError(f"background action {action_id!r} failed" + _action_error_suffix(current))
                return BackgroundActionWaitEntry(action_id=action_id, status=current.status)
            with self._cond:
                live = action_id in self._live
            if current.status is ContinuationStatus.CLAIMED and not live:
                with self._cond:
                    if self._claiming:
                        self._cond.wait(timeout=max(0.0, deadline - time.monotonic()))
                reconfirmed = store.background_action(action_id)
                assert reconfirmed is not None
                with self._cond:
                    live = action_id in self._live
                if reconfirmed.status is ContinuationStatus.CLAIMED and not live:
                    return _stale_action_entry(reconfirmed)
                continue
            if time.monotonic() >= deadline:
                return BackgroundActionWaitEntry(action_id=action_id, status=current.status)
            with self._cond:
                self._cond.wait(timeout=0.2)

    def has_active_workers(self) -> bool:
        """Whether any background or foreground-composition worker is claiming, running, or adopting."""
        with self._cond:
            return self._workers > 0 or self._claiming > 0


def _stale_action_entry(record: ContinuationRecord) -> BackgroundActionWaitEntry:
    """The honest report for a claimed-but-unattended row: interrupted, never success."""
    error = record.payload.get("error")
    return BackgroundActionWaitEntry(
        action_id=record.continuation_id,
        status="interrupted",
        error=error if isinstance(error, str) else None,
    )


def _action_error_suffix(record: ContinuationRecord) -> str:
    """The recorded driver error of one failed row, as a raise suffix (empty when absent)."""
    error = record.payload.get("error")
    if isinstance(error, str) and error:
        return f": {error}"
    return ""
