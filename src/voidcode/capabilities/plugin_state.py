"""Typed plugin state with optimistic writes in a session or workspace."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING

from voidcode.sdk.services import StateConflict

if TYPE_CHECKING:
    from voidcode.sdk.plugin import StateScope
    from voidcode.sdk.services import StateServices

MAX_STATE_WRITE_ATTEMPTS = 3


def require_keys(
    data: Mapping[str, object],
    keys: frozenset[str],
    *,
    unknown: Callable[[list[str]], str],
    missing: Callable[[list[str]], str] | None = None,
) -> None:
    """Reject unknown keys, then missing required keys when requested."""
    extra = sorted(str(key) for key in data if key not in keys)
    if extra:
        raise ValueError(unknown(extra))
    if missing is not None:
        absent = sorted(keys - data.keys())
        if absent:
            raise ValueError(missing(absent))


@dataclass(frozen=True, slots=True)
class PluginStateStore[T]:
    services: StateServices
    parse: Callable[[Mapping[str, object]], T]
    serialize: Callable[[T], dict[str, object]]
    empty: Callable[[], T]
    scope: StateScope = "session"

    def load(self) -> tuple[T, int]:
        data, version = self.services.get_state(self.scope)
        return (self.empty() if data is None else self.parse(data)), version

    def save(self, state: T, expected_version: int) -> int:
        return self.services.replace_state(self.serialize(state), expected_version=expected_version, scope=self.scope)

    def update[R](self, transform: Callable[[T], tuple[T, R]]) -> R:
        """Retry only pure state changes. Returning the current object skips the write."""
        attempts = 0
        while True:
            current, version = self.load()
            updated, result = transform(current)
            if updated is current:
                return result
            attempts += 1
            try:
                self.save(updated, version)
                return result
            except StateConflict:
                if attempts >= MAX_STATE_WRITE_ATTEMPTS:
                    raise
