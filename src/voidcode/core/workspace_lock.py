"""Cross-platform non-blocking exclusive workspace leases."""

from __future__ import annotations

import errno
import hashlib
import importlib
import os
import stat
import sys
import tempfile
from collections.abc import Generator
from contextlib import contextmanager, suppress
from pathlib import Path
from typing import Protocol, runtime_checkable


@runtime_checkable
class _FlockModule(Protocol):
    LOCK_EX: int
    LOCK_NB: int

    def flock(self, fd: int, operation: int) -> None: ...


@runtime_checkable
class _MsvcrtModule(Protocol):
    LK_NBLCK: int
    LK_UNLCK: int

    def locking(self, fd: int, mode: int, nbytes: int) -> None: ...


def _windows_lock_root(workspace: Path) -> Path:
    base = next(
        (Path(raw) for key in ("LOCALAPPDATA", "XDG_STATE_HOME") if (raw := os.environ.get(key)) and Path(raw).is_absolute()),
        Path.home() / ".local" / "state",
    )
    candidate = base / "voidcode" / "locks"
    try:
        resolved_candidate = candidate.resolve(strict=False)
        if resolved_candidate.is_relative_to(workspace):
            return Path(tempfile.gettempdir()) / "voidcode-locks"
    except OSError:
        return Path(tempfile.gettempdir()) / "voidcode-locks"
    return candidate


def _refuse_symlink_ancestors(path: Path) -> None:
    if path.is_symlink():
        raise OSError(f"refusing symlink workspace lock path: {path}")
    if path.parent.exists() and path.parent.is_symlink():
        raise OSError(f"refusing symlink workspace lock directory: {path.parent}")


class WorkspaceLease:
    """Exclusive non-blocking process lease over a workspace directory."""

    def __init__(self, fd: int, *, windows_msvcrt: _MsvcrtModule | None = None) -> None:
        self._fd: int | None = fd
        self._windows_msvcrt = windows_msvcrt

    def release(self) -> None:
        fd = self._fd
        if fd is None:
            return
        self._fd = None
        try:
            if self._windows_msvcrt is not None:
                with suppress(OSError):
                    os.lseek(fd, 0, os.SEEK_SET)
                    self._windows_msvcrt.locking(fd, self._windows_msvcrt.LK_UNLCK, 1)
        finally:
            os.close(fd)

    def __enter__(self) -> WorkspaceLease:
        return self

    def __exit__(self, *_exc: object) -> None:
        self.release()


def acquire_workspace_lock(workspace: Path) -> WorkspaceLease:
    """Acquire an exclusive non-blocking lease on ``workspace`` without mutating it."""
    resolved = workspace.resolve(strict=True)
    if not resolved.is_dir():
        raise NotADirectoryError(errno.ENOTDIR, os.strerror(errno.ENOTDIR), str(resolved))

    if sys.platform != "win32":
        fcntl_mod = importlib.import_module("fcntl")
        if not isinstance(fcntl_mod, _FlockModule):
            raise RuntimeError("POSIX fcntl module is unavailable")
        o_directory = getattr(os, "O_DIRECTORY", 0)
        descriptor = os.open(resolved, os.O_RDONLY | o_directory)
        try:
            fcntl_mod.flock(descriptor, fcntl_mod.LOCK_EX | fcntl_mod.LOCK_NB)
        except BlockingIOError as exc:
            os.close(descriptor)
            raise RuntimeError("another process owns this workspace") from exc
        except BaseException:
            os.close(descriptor)
            raise
        return WorkspaceLease(descriptor)

    msvcrt_mod = importlib.import_module("msvcrt")
    if not isinstance(msvcrt_mod, _MsvcrtModule):
        raise RuntimeError("Windows msvcrt locking module is unavailable")
    lock_root = _windows_lock_root(resolved)
    if lock_root.is_symlink():
        raise OSError(f"refusing symlink workspace lock directory: {lock_root}")
    lock_root.mkdir(parents=True, exist_ok=True)
    with suppress(OSError):
        os.chmod(lock_root, 0o700)
    digest = hashlib.sha256(os.fsencode(resolved)).hexdigest()
    lock_path = lock_root / f"{digest}.lock"
    _refuse_symlink_ancestors(lock_path)
    descriptor = os.open(lock_path, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        mode = os.fstat(descriptor).st_mode
        if not stat.S_ISREG(mode):
            raise OSError(f"workspace lock target is not a regular file: {lock_path}")
        os.lseek(descriptor, 0, os.SEEK_SET)
        try:
            msvcrt_mod.locking(descriptor, msvcrt_mod.LK_NBLCK, 1)
        except OSError as exc:
            contended_errnos = {errno.EACCES, errno.EDEADLOCK, getattr(errno, "EAGAIN", errno.EACCES)}
            if isinstance(exc, BlockingIOError | PermissionError) or exc.errno in contended_errnos:
                raise RuntimeError("another process owns this workspace") from exc
            raise
    except BaseException:
        os.close(descriptor)
        raise
    return WorkspaceLease(descriptor, windows_msvcrt=msvcrt_mod)


@contextmanager
def workspace_lease(workspace: Path) -> Generator[WorkspaceLease]:
    """Context manager holding an exclusive non-blocking workspace lease."""
    lease = acquire_workspace_lock(workspace)
    try:
        yield lease
    finally:
        lease.release()
