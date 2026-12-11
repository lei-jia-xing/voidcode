"""Centralized standard-library logging setup, formatting, rotation, and credential redaction."""

from __future__ import annotations

import json
import logging
import logging.handlers
import os
import re
import sys
from collections.abc import Mapping
from contextlib import suppress
from dataclasses import dataclass
from datetime import UTC, datetime
from io import TextIOWrapper
from pathlib import Path
from typing import Literal

from .core.log_context import LogContextFilter

__all__ = [
    "LOG_BACKUP_COUNT",
    "LOG_FILENAME",
    "LOG_MAX_BYTES",
    "LOG_PACKAGE",
    "JsonLogFormatter",
    "LogFormat",
    "LoggingSettings",
    "TextLogFormatter",
    "configure_logging",
    "redact_log_text",
    "reset_logging",
]

LOG_PACKAGE = "voidcode"
LOG_FILENAME = "voidcode.log"
LOG_MAX_BYTES = 5 * 1024 * 1024
LOG_BACKUP_COUNT = 3
_MANAGED_HANDLER_ATTR = "_voidcode_log_managed"

type LogFormat = Literal["text", "json"]

_LEVEL_MAP: Mapping[str, int] = {
    "DEBUG": logging.DEBUG,
    "INFO": logging.INFO,
    "WARNING": logging.WARNING,
    "WARN": logging.WARNING,
    "ERROR": logging.ERROR,
    "CRITICAL": logging.CRITICAL,
}
_VALID_FORMATS: frozenset[str] = frozenset({"text", "json"})

_AUTH_HEADER_RE = re.compile(r"(?i)\b(Bearer|Basic)\s+[A-Za-z0-9._~+/=-]{4,}")
_URL_USERINFO_RE = re.compile(r"([a-zA-Z][a-zA-Z0-9+.-]*://)([^\s/@:]+:[^\s/@]*@)")
_SECRET_KV_RE = re.compile(
    r"(?i)\b(api[_-]?key|access[_-]?token|refresh[_-]?token|client[_-]?secret|password|passwd|secret|credential|auth(?:orization)?|token)"
    # Optional closing quote covers JSON-shaped logs: `"api_key": "sk-..."`.
    r"""(\s*["']?\s*[:=]\s*)(?!\[REDACTED\]|(?:Bearer|Basic)\s+\[REDACTED\])(?:"[^"\r\n]*"|'[^'\r\n]*'|[^\s&"'`,;)}\]]+)"""
)


def redact_log_text(text: str) -> str:
    """Scrub bearer tokens, URL credentials, and common secret key-value pairs."""
    if not text:
        return text
    cleaned = _AUTH_HEADER_RE.sub(lambda m: f"{m.group(1)} [REDACTED]", text)
    cleaned = _URL_USERINFO_RE.sub(lambda m: f"{m.group(1)}[REDACTED]@", cleaned)
    return _SECRET_KV_RE.sub(lambda m: f"{m.group(1)}{m.group(2)}[REDACTED]", cleaned)


def _utc_iso(created: float, msecs: float) -> str:
    dt = datetime.fromtimestamp(created, tz=UTC)
    return f"{dt.strftime('%Y-%m-%dT%H:%M:%S')}.{int(msecs):03d}Z"


def _record_context(record: logging.LogRecord) -> dict[str, str]:
    fields: dict[str, str] = {}
    for key in ("session_id", "run_id", "revision_id", "invocation_id"):
        val = getattr(record, key, None)
        if isinstance(val, str) and val and val != "-":
            fields[key] = val
    return fields


class TextLogFormatter(logging.Formatter):
    """Compact UTC text formatter with bound correlation identifiers and secret redaction."""

    def formatException(self, ei) -> str:
        return redact_log_text(super().formatException(ei))

    def formatStack(self, stack_info: str) -> str:
        return redact_log_text(super().formatStack(stack_info))

    def format(self, record: logging.LogRecord) -> str:
        timestamp = _utc_iso(record.created, record.msecs)
        ctx = _record_context(record)
        ctx_part = f" [{' '.join(f'{k}={v}' for k, v in ctx.items())}]" if ctx else ""
        message = redact_log_text(record.getMessage())
        line = f"{timestamp} {record.levelname} {record.name}{ctx_part}: {message}"
        if record.exc_info and not record.exc_text:
            record.exc_text = self.formatException(record.exc_info)
        if record.exc_text:
            line = f"{line}\n{redact_log_text(record.exc_text)}"
        if record.stack_info:
            line = f"{line}\n{self.formatStack(record.stack_info)}"
        return line


class JsonLogFormatter(logging.Formatter):
    """Single-line JSON formatter with bound correlation identifiers and secret redaction."""

    def formatException(self, ei) -> str:
        return redact_log_text(super().formatException(ei))

    def formatStack(self, stack_info: str) -> str:
        return redact_log_text(super().formatStack(stack_info))

    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, object] = {
            "ts": _utc_iso(record.created, record.msecs),
            "level": record.levelname,
            "logger": record.name,
            "message": redact_log_text(record.getMessage()),
        }
        for key, value in _record_context(record).items():
            payload[key] = value
        if record.exc_info and not record.exc_text:
            record.exc_text = self.formatException(record.exc_info)
        if record.exc_text:
            payload["exception"] = redact_log_text(record.exc_text)
        if record.stack_info:
            payload["stack"] = self.formatStack(record.stack_info)
        return json.dumps(payload, ensure_ascii=False, allow_nan=False)


class _PrivateRotatingFileHandler(logging.handlers.RotatingFileHandler):
    """Rotating log file handler enforcing private permissions on created log files."""

    def _open(self) -> TextIOWrapper:
        stream = super()._open()
        with suppress(OSError):
            os.chmod(self.baseFilename, 0o600)
        return stream


@dataclass(frozen=True, slots=True)
class LoggingSettings:
    """Resolved runtime logging configuration."""

    level: int
    log_format: LogFormat
    log_file: Path | None
    console_stderr: bool


def _parse_level(raw: str | None) -> int | None:
    if raw is None or not raw.strip():
        return None
    token = raw.strip().upper()
    level = _LEVEL_MAP.get(token)
    if level is None:
        raise ValueError(f"Invalid VOIDCODE_LOG_LEVEL: {raw!r} (expected one of DEBUG, INFO, WARNING, ERROR, CRITICAL)")
    return level


def _parse_format(raw: str | None) -> LogFormat:
    if raw is None or not raw.strip():
        return "text"
    token = raw.strip().lower()
    if token == "text":
        return "text"
    if token == "json":
        return "json"
    raise ValueError(f"Invalid VOIDCODE_LOG_FORMAT: {raw!r} (expected 'text' or 'json')")


def _resolve_log_file(
    *,
    raw_override: str | None,
    explicit_override: Path | None,
    state_dir: Path | None,
    workspace: Path | None,
) -> Path | None:
    target: Path | None
    if explicit_override is not None:
        target = explicit_override
    elif raw_override is not None and raw_override.strip():
        target = Path(raw_override.strip()).expanduser()
    elif state_dir is not None:
        resolved_state = state_dir.resolve()
        if workspace is not None and resolved_state.is_relative_to(workspace.resolve()):
            return None
        target = resolved_state / "logs" / LOG_FILENAME
    else:
        return None

    if "\0" in str(target):
        raise ValueError("VOIDCODE_LOG_FILE must not contain NUL")
    if target.is_symlink():
        raise ValueError(f"log file target must not be a symlink: {target}")
    if target.parent.exists() and target.parent.is_symlink():
        raise ValueError(f"log directory must not be a symlink: {target.parent}")
    return target


def _make_formatter(log_format: LogFormat) -> logging.Formatter:
    return JsonLogFormatter() if log_format == "json" else TextLogFormatter()


def _remove_managed_handlers(pkg_logger: logging.Logger) -> None:
    for handler in list(pkg_logger.handlers):
        if getattr(handler, _MANAGED_HANDLER_ATTR, False):
            pkg_logger.removeHandler(handler)
            with suppress(Exception):
                handler.close()


def reset_logging() -> None:
    """Remove VoidCode-managed logging handlers and restore default propagation."""
    pkg_logger = logging.getLogger(LOG_PACKAGE)
    _remove_managed_handlers(pkg_logger)
    pkg_logger.setLevel(logging.NOTSET)
    pkg_logger.propagate = True


def configure_logging(
    *,
    state_dir: Path | None = None,
    workspace: Path | None = None,
    console_stderr: bool = True,
    level_override: int | None = None,
    format_override: LogFormat | None = None,
    log_file_override: Path | None = None,
    env: Mapping[str, str] | None = None,
) -> LoggingSettings:
    """Configure the ``voidcode`` logger hierarchy from validated env/call settings.

    Interactive TUI sessions set ``console_stderr=False`` so logs rotate into
    ``state_dir/logs/voidcode.log`` without corrupting terminal screen output.
    """
    source_env = os.environ if env is None else env
    env_level = _parse_level(source_env.get("VOIDCODE_LOG_LEVEL"))
    log_format = format_override if format_override is not None else _parse_format(source_env.get("VOIDCODE_LOG_FORMAT"))
    log_file = _resolve_log_file(
        raw_override=source_env.get("VOIDCODE_LOG_FILE"),
        explicit_override=log_file_override,
        state_dir=state_dir,
        workspace=workspace,
    )

    explicit_level = level_override if level_override is not None else env_level
    effective_level = explicit_level if explicit_level is not None else (logging.INFO if log_file is not None else logging.WARNING)

    context_filter = LogContextFilter()
    formatter = _make_formatter(log_format)
    new_handlers: list[logging.Handler] = []

    if log_file is not None:
        log_file.parent.mkdir(parents=True, exist_ok=True)
        with suppress(OSError):
            os.chmod(log_file.parent, 0o700)
        file_handler = _PrivateRotatingFileHandler(
            log_file,
            maxBytes=LOG_MAX_BYTES,
            backupCount=LOG_BACKUP_COUNT,
            encoding="utf-8",
        )
        file_handler.setLevel(effective_level)
        file_handler.setFormatter(formatter)
        file_handler.addFilter(context_filter)
        setattr(file_handler, _MANAGED_HANDLER_ATTR, True)
        new_handlers.append(file_handler)

    if console_stderr:
        stderr_level = effective_level if explicit_level is not None else logging.WARNING
        stderr_handler = logging.StreamHandler(sys.stderr)
        stderr_handler.setLevel(stderr_level)
        stderr_handler.setFormatter(formatter)
        stderr_handler.addFilter(context_filter)
        setattr(stderr_handler, _MANAGED_HANDLER_ATTR, True)
        new_handlers.append(stderr_handler)

    pkg_logger = logging.getLogger(LOG_PACKAGE)
    _remove_managed_handlers(pkg_logger)
    for handler in new_handlers:
        pkg_logger.addHandler(handler)
    pkg_logger.setLevel(effective_level if new_handlers else logging.NOTSET)
    # Interactive TUI disables propagation so lastResort never writes raw warnings over the terminal UI.
    pkg_logger.propagate = not new_handlers

    return LoggingSettings(
        level=effective_level,
        log_format=log_format,
        log_file=log_file,
        console_stderr=console_stderr,
    )
