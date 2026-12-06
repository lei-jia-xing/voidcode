"""Process-local logging correlation context propagated across turns, tools, and RPC."""

from __future__ import annotations

import logging
from collections.abc import Generator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass

__all__ = ["LogContext", "LogContextFilter", "bind_log_context", "current_log_context"]


@dataclass(frozen=True, slots=True)
class LogContext:
    """Correlation identifiers attached to log records within an active call scope."""

    session_id: str | None = None
    run_id: str | None = None
    revision_id: str | None = None
    invocation_id: str | None = None


_EMPTY_LOG_CONTEXT = LogContext()
_LOG_CONTEXT: ContextVar[LogContext | None] = ContextVar("voidcode_log_context", default=None)


def current_log_context() -> LogContext:
    """Return the active logging correlation context for the current task or thread."""
    active = _LOG_CONTEXT.get()
    return _EMPTY_LOG_CONTEXT if active is None else active


@contextmanager
def bind_log_context(
    *,
    session_id: str | None = None,
    run_id: str | None = None,
    revision_id: str | None = None,
    invocation_id: str | None = None,
    clear: bool = False,
) -> Generator[LogContext]:
    """Bind non-null correlation fields onto the active context until scope exit."""
    base = _EMPTY_LOG_CONTEXT if clear else current_log_context()
    merged = LogContext(
        session_id=session_id if session_id is not None else base.session_id,
        run_id=run_id if run_id is not None else base.run_id,
        revision_id=revision_id if revision_id is not None else base.revision_id,
        invocation_id=invocation_id if invocation_id is not None else base.invocation_id,
    )
    token = _LOG_CONTEXT.set(merged)
    try:
        yield merged
    finally:
        _LOG_CONTEXT.reset(token)


class LogContextFilter(logging.Filter):
    """Stamp active correlation identifiers onto ``LogRecord`` instances without overriding explicit extras."""

    def filter(self, record: logging.LogRecord) -> bool:
        ctx = current_log_context()
        for field_name, value in (
            ("session_id", ctx.session_id),
            ("run_id", ctx.run_id),
            ("revision_id", ctx.revision_id),
            ("invocation_id", ctx.invocation_id),
        ):
            current = getattr(record, field_name, None)
            if current is None:
                setattr(record, field_name, value or "-")
        return True
