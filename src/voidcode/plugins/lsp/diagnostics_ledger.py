"""Per-session LSP diagnostics deduplication ledger."""

from __future__ import annotations

import re
import threading
from collections.abc import Sequence
from pathlib import Path

_DIAGNOSTIC_LOCATION_PREFIX_RE = re.compile(r"^.*?:\d+:\d+\s+")


def diagnostic_identity(message: str) -> str:
    """Normalize a formatted diagnostic message by stripping its leading location."""
    return _DIAGNOSTIC_LOCATION_PREFIX_RE.sub("", message)


class DiagnosticsLedger:
    """Tracks previously surfaced diagnostics per session and resolved file path."""

    def __init__(self) -> None:
        self._seen: dict[tuple[str, str], set[str]] = {}
        self._lock = threading.Lock()

    def reduce(self, session_id: str, path: Path, messages: Sequence[str]) -> tuple[str, ...]:
        """Record current diagnostics and return only newly introduced ones."""
        key = (session_id, path.resolve().as_posix())
        with self._lock:
            previous = self._seen.get(key)
            current_identities: set[str] = set()
            fresh: list[str] = []
            for message in messages:
                identity = diagnostic_identity(message)
                current_identities.add(identity)
                if previous is None or identity not in previous:
                    fresh.append(message)
            if not current_identities:
                self._seen.pop(key, None)
            else:
                self._seen[key] = current_identities
            return tuple(fresh)

    def clear(self, session_id: str, path: Path) -> None:
        key = (session_id, path.resolve().as_posix())
        with self._lock:
            self._seen.pop(key, None)
