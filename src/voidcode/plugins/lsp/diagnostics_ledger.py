"""Per-session LSP diagnostics deduplication ledger."""

from __future__ import annotations

import re
import threading
from collections.abc import Mapping, Sequence
from pathlib import Path

_DIAGNOSTIC_LOCATION_PREFIX_RE = re.compile(r"^.*?:\d+:\d+\s+")


def diagnostic_identity(message: str) -> str:
    """Normalize a formatted diagnostic message by stripping its leading location."""
    return _DIAGNOSTIC_LOCATION_PREFIX_RE.sub("", message)


class DiagnosticsLedger:
    """Tracks previously surfaced diagnostics per session, resolved file path, and server process.

    Entries are keyed by the reporting server's process id, so a restarted language
    server never has its diagnostics suppressed by what the retired process reported.
    Each report replaces the path's entry: sources absent from it are dropped.
    """

    def __init__(self) -> None:
        self._seen: dict[tuple[str, str], dict[str, frozenset[str]]] = {}
        self._lock = threading.Lock()

    def reduce(self, session_id: str, path: Path, messages_by_source: Mapping[str, Sequence[str]]) -> tuple[str, ...]:
        """Record current diagnostics and return only newly introduced ones."""
        key = (session_id, path.resolve().as_posix())
        with self._lock:
            previous = self._seen.get(key, {})
            current: dict[str, frozenset[str]] = {}
            fresh: list[str] = []
            for source, messages in messages_by_source.items():
                seen = previous.get(source, frozenset())
                identities: set[str] = set()
                for message in messages:
                    identity = diagnostic_identity(message)
                    identities.add(identity)
                    if identity not in seen:
                        fresh.append(message)
                if identities:
                    current[source] = frozenset(identities)
            if current:
                self._seen[key] = current
            else:
                self._seen.pop(key, None)
            return tuple(fresh)

    def clear(self, session_id: str, path: Path) -> None:
        key = (session_id, path.resolve().as_posix())
        with self._lock:
            self._seen.pop(key, None)
