"""Ownership and writer leases for Core-managed process logs."""

from __future__ import annotations

import importlib
import os
import stat
from collections.abc import Generator, Sequence
from contextlib import ExitStack, contextmanager
from pathlib import Path
from typing import BinaryIO, Protocol, runtime_checkable

PROCESS_SPOOL_DIRECTORY = "process-spool"
SPOOL_MARKER_SUFFIX = ".spool"
SPOOL_DATA_SUFFIXES = (".effects.json", ".stdout.log", ".stderr.log")
_DELETE_ACCESS = 0x00010000
_FILE_SHARE_DELETE = 4
_OPEN_EXISTING = 3
_FILE_FLAG_OPEN_REPARSE_POINT = 0x00200000


@runtime_checkable
class _PosixFileLocks(Protocol):
    LOCK_SH: int
    LOCK_EX: int
    LOCK_NB: int

    def flock(self, descriptor: int, operation: int, /) -> None: ...


@runtime_checkable
class _WindowsFileHandles(Protocol):
    def CreateFile(self, name: str, access: int, share: int, security: int, creation: int, flags: int, template: int, /) -> int: ...

    def CloseHandle(self, handle: int, /) -> None: ...


def _posix_locks() -> _PosixFileLocks:
    module = importlib.import_module("fcntl")
    if not isinstance(module, _PosixFileLocks):
        raise RuntimeError("process spool file locking is unavailable")
    return module


def open_spool_log(path: Path, root: Path | None) -> BinaryIO:
    stream = path.open("ab")
    try:
        if os.name != "nt" and root is not None and path.resolve().parent == root.resolve():
            locks = _posix_locks()
            # The shared lock follows the inherited stdout/stderr descriptor into the child.
            locks.flock(stream.fileno(), locks.LOCK_SH)
    except BaseException:
        stream.close()
        raise
    return stream


def mark_spool_pair(root: Path | None, identifier: str, stdout: Path, stderr: Path) -> None:
    """Record the managed pair while its writer descriptors are already secured."""
    if root is None or Path(identifier).name != identifier:
        return
    root = root.resolve()
    if (stdout.resolve(), stderr.resolve()) != (root / f"{identifier}.stdout.log", root / f"{identifier}.stderr.log"):
        return
    marker = root / f"{identifier}{SPOOL_MARKER_SUFFIX}"
    try:
        descriptor = os.open(marker, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    except FileExistsError as exc:
        entry = marker.lstat()
        if not stat.S_ISREG(entry.st_mode) or entry.st_nlink != 1 or entry.st_size != 0:
            raise OSError(f"invalid managed spool marker: {marker}") from exc
        os.utime(marker, follow_symlinks=False)
    else:
        os.close(descriptor)


def _acquire_windows(stack: ExitStack, paths: Sequence[Path]) -> bool:
    handles = importlib.import_module("_winapi")
    if not isinstance(handles, _WindowsFileHandles):
        raise RuntimeError("process spool file locking is unavailable")
    for path in paths:
        try:
            # DELETE access conflicts with ordinary writer handles. Permit this sweep's unlink.
            handle = handles.CreateFile(str(path), _DELETE_ACCESS, _FILE_SHARE_DELETE, 0, _OPEN_EXISTING, _FILE_FLAG_OPEN_REPARSE_POINT, 0)
        except OSError as exc:
            if getattr(exc, "winerror", None) in (32, 33):
                return False
            raise
        stack.callback(handles.CloseHandle, handle)
    return True


def _acquire_posix(stack: ExitStack, paths: Sequence[Path]) -> bool:
    locks = _posix_locks()
    for path in paths:
        descriptor = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
        stack.callback(os.close, descriptor)
        try:
            locks.flock(descriptor, locks.LOCK_EX | locks.LOCK_NB)
        except BlockingIOError:
            return False
    return True


@contextmanager
def spool_delete_lease(paths: Sequence[Path]) -> Generator[bool]:
    """Hold deletion access to the complete group during a sweep."""
    with ExitStack() as resources:
        acquire = _acquire_windows if os.name == "nt" else _acquire_posix
        yield acquire(resources, paths)
