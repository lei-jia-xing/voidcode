"""Explicit narrowing for test values decoded from JSON-shaped payloads.

Tests that walk dynamic payloads use these instead of casts: a wrong shape
fails the test loudly at the exact key, and the narrowed type is carried on.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence


def as_mapping(value: object, *, what: str = "value") -> Mapping[str, object]:
    assert isinstance(value, Mapping), f"expected an object for {what}, got {type(value).__name__}"
    return value


def as_dict(value: object, *, what: str = "value") -> dict[str, object]:
    assert isinstance(value, dict), f"expected a mutable object for {what}, got {type(value).__name__}"
    return value


def as_sequence(value: object, *, what: str = "value") -> Sequence[object]:
    assert isinstance(value, Sequence) and not isinstance(value, (str, bytes)), f"expected a sequence for {what}, got {type(value).__name__}"
    return value


def at_path(value: object, *keys: str | int) -> object:
    """Follow object keys or sequence indexes, asserting the shape at every step."""
    for key in keys:
        if isinstance(key, int):
            value = as_sequence(value, what=str(key))[key]
        else:
            value = as_mapping(value, what=key)[key]
    return value


__all__ = ["as_dict", "as_mapping", "as_sequence", "at_path"]
