"""Bounded scans of resource identifiers in opaque stored bytes."""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path
from re import Pattern

_READ_SIZE = 1024 * 1024


def file_matches(path: Path, pattern: Pattern[bytes], *, overlap: int) -> Iterator[bytes]:
    with path.open("rb") as stream:
        tail = b""
        while chunk := stream.read(_READ_SIZE):
            data = tail + chunk
            for match in pattern.finditer(data):
                yield match[1]
            tail = data[-overlap:] if overlap else b""
