"""Reclaim expired, unreferenced log groups with no live writers."""

from __future__ import annotations

import os
import re
import stat
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from ..sdk.maintenance import SpoolGarbage
from ._file_references import file_matches
from .processes._spool import SPOOL_DATA_SUFFIXES, SPOOL_MARKER_SUFFIX, spool_delete_lease
from .storage._references import DOCUMENTS

if TYPE_CHECKING:
    import sqlite3

_PERSISTED_TEXT = f"""
    SELECT term.key, term.atom
    FROM ({DOCUMENTS}) AS documents, json_tree(documents.document) AS term
    WHERE typeof(term.key) = 'text' OR term.type = 'text'
"""


@dataclass(frozen=True, slots=True)
class _SpoolGroup:
    paths: tuple[Path, ...]
    bytes: int


def _group(root: Path, process_id: str, cutoff_ns: int) -> _SpoolGroup | None:
    paths: list[Path] = []
    size = 0
    for suffix in (*SPOOL_DATA_SUFFIXES, SPOOL_MARKER_SUFFIX):
        path = root / (process_id + suffix)
        try:
            info = path.lstat()
        except FileNotFoundError:
            if suffix == SPOOL_MARKER_SUFFIX:
                return None
            continue
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_mtime_ns > cutoff_ns:
            return None
        if suffix == SPOOL_MARKER_SUFFIX and info.st_size:
            return None
        paths.append(path)
        size += info.st_size
    return _SpoolGroup(tuple(paths), size)


def _unreferenced_groups(candidates: dict[str, _SpoolGroup], connection: sqlite3.Connection, reference_files: Iterable[Path]) -> tuple[str, ...]:
    names = {os.fsencode(process_id + suffix): process_id for process_id in candidates for suffix in SPOOL_DATA_SUFFIXES}
    pattern = re.compile(b"(" + b"|".join(re.escape(name) for name in sorted(names, key=lambda name: (-len(name), name))) + b")")
    referenced: set[str] = set()
    for row in connection.execute(_PERSISTED_TEXT):
        for value in row:
            if isinstance(value, str):
                if value in candidates:
                    referenced.add(value)
                referenced.update(names[match[1]] for match in pattern.finditer(os.fsencode(value)))
        if len(referenced) == len(candidates):
            return ()
    overlap = max(map(len, names)) - 1
    for path in reference_files:
        try:
            referenced.update(names[name] for name in file_matches(path, pattern, overlap=overlap))
        except FileNotFoundError:
            continue
        if len(referenced) == len(candidates):
            return ()
    return tuple(sorted(candidates.keys() - referenced))


def collect_expired_spool(
    root: Path, connection: sqlite3.Connection, *, cutoff_ns: int, reference_files: Iterable[Path], apply: bool
) -> tuple[SpoolGarbage, ...]:
    try:
        info = root.lstat()
    except FileNotFoundError:
        return ()
    if not stat.S_ISDIR(info.st_mode) or root.is_junction():
        raise OSError(f"process spool must be a regular directory: {root}")
    candidates: dict[str, _SpoolGroup] = {}
    for path in root.iterdir():
        if path.name.endswith(SPOOL_MARKER_SUFFIX):
            process_id = path.name.removesuffix(SPOOL_MARKER_SUFFIX)
            if process_id and (group := _group(root, process_id, cutoff_ns)) is not None:
                candidates[process_id] = group
    if not candidates:
        return ()
    garbage: list[SpoolGarbage] = []
    for process_id in _unreferenced_groups(candidates, connection, reference_files):
        candidate = candidates[process_id]
        if not apply:
            garbage.append(SpoolGarbage(process_id, len(candidate.paths), candidate.bytes))
            continue
        with spool_delete_lease(candidate.paths) as available:
            current = _group(root, process_id, cutoff_ns)
            if not available or current is None or current.paths != candidate.paths:
                continue
            for path in current.paths:
                path.unlink()
            garbage.append(SpoolGarbage(process_id, len(current.paths), current.bytes))
    return tuple(garbage)
