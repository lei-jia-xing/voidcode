"""Core-owned per-session scratch directory backing ``local://`` URIs."""

from __future__ import annotations

import os
import shutil
import stat
from collections.abc import Iterator
from pathlib import Path
from typing import Final

from ..sdk._client_common import validated_session_id
from ..sdk.maintenance import LocalScratchGarbage

LOCAL_DIRECTORY: Final = "local"


def session_local_dir(local_root: Path, session_id: str, *, create: bool = False) -> Path:
    """Resolve ``local_root/<session_id>`` with strict single-segment containment."""
    sid = validated_session_id(session_id)
    root = local_root.resolve()
    target = (root / sid).resolve()
    if target.parent != root:
        raise ValueError(f"session local directory escapes root: {session_id!r}")
    if create:
        root_existed = root.exists()
        root.mkdir(parents=True, exist_ok=True)
        if not root_existed:
            os.chmod(root, 0o700)
        target_existed = target.exists()
        target.mkdir(parents=True, exist_ok=True)
        if not target_existed:
            os.chmod(target, 0o700)
    return target


def copy_session_local_dir(local_root: Path, source_session_id: str, target_session_id: str) -> None:
    """Copy existing regular files from a forked source session's ``local/`` directory."""
    source = session_local_dir(local_root, source_session_id, create=False)
    if not source.is_dir():
        return
    entries = list(source.iterdir())
    if not entries:
        return
    target = session_local_dir(local_root, target_session_id, create=True)
    for item in entries:
        dest = target / item.name
        if item.is_symlink():
            continue
        if item.is_dir():
            shutil.copytree(item, dest, symlinks=False, ignore=lambda _dir, names: [n for n in names if (Path(_dir) / n).is_symlink()])
        elif item.is_file():
            shutil.copy2(item, dest)


def delete_session_local_dir(local_root: Path, session_id: str) -> None:
    """Remove a pruned or orphaned session's ``local/`` directory when present."""
    target = session_local_dir(local_root, session_id, create=False)
    if target.is_dir() and not target.is_symlink():
        shutil.rmtree(target)


def _local_gc_fd_supported() -> bool:
    """Whether local cleanup can pin a non-followed root and unlink below it."""
    return bool(
        getattr(os, "O_DIRECTORY", 0) and getattr(os, "O_NOFOLLOW", 0) and os.scandir in os.supports_fd and shutil.rmtree.avoids_symlink_attacks
    )


def _same_directory(left: os.stat_result, right: os.stat_result) -> bool:
    return stat.S_ISDIR(left.st_mode) and stat.S_ISDIR(right.st_mode) and os.path.samestat(left, right)


def _clear_orphan_contents(descriptor: int) -> None:
    """Remove entries only below the already pinned orphan directory."""
    with os.scandir(descriptor) as entries:
        children = tuple((entry.name, entry.is_dir(follow_symlinks=False)) for entry in entries)
    for name, is_directory in children:
        if is_directory:
            shutil.rmtree(name, dir_fd=descriptor)
        else:
            os.unlink(name, dir_fd=descriptor)


def _raise_walk_error(error: OSError) -> None:
    raise error


def _scratch_file_sizes(path: Path, *, descriptor: int | None) -> Iterator[int]:
    """Count logical regular-file sizes without following links."""
    if descriptor is not None:
        # Walk the pinned orphan directory, not its mutable name.
        for _, _, files, directory_fd in os.fwalk(".", onerror=_raise_walk_error, follow_symlinks=False, dir_fd=descriptor):
            for file in files:
                info = os.stat(file, dir_fd=directory_fd, follow_symlinks=False)
                if stat.S_ISREG(info.st_mode):
                    yield info.st_size
        return
    # Preview only on platforms without fd-safe removal.
    for directory, children, files in path.walk(on_error=_raise_walk_error):
        children[:] = [child for child in children if not (directory / child).is_junction()]
        for file in files:
            info = (directory / file).lstat()
            if stat.S_ISREG(info.st_mode):
                yield info.st_size


def _scratch_garbage(local_root: Path, name: str, *, descriptor: int | None = None) -> LocalScratchGarbage:
    files = size = 0
    for length in _scratch_file_sizes(local_root / name, descriptor=descriptor):
        files += 1
        size += length
    return LocalScratchGarbage(name, files, size)


def collect_orphaned_local_dirs(local_root: Path, *, live_session_ids: set[str], apply: bool) -> tuple[LocalScratchGarbage, ...]:
    """Find or safely remove orphan scratch dirs; never follow linked roots or children."""
    try:
        parent_info = local_root.parent.lstat()
    except FileNotFoundError:
        return ()
    if not stat.S_ISDIR(parent_info.st_mode) or local_root.parent.is_junction():
        raise OSError(f"local scratch parent must be a regular directory: {local_root.parent}")
    try:
        root_info = local_root.lstat()
    except FileNotFoundError:
        return ()
    if not stat.S_ISDIR(root_info.st_mode) or local_root.is_junction():
        raise OSError(f"local scratch root must be a regular directory: {local_root}")

    if not _local_gc_fd_supported():
        # Preview is still useful without a no-follow directory handle, but
        # recursive removal must not depend on a check-then-follow path.
        orphaned = tuple(
            entry.name
            for entry in sorted(local_root.iterdir())
            if entry.name not in live_session_ids and not entry.is_symlink() and not entry.is_junction() and entry.is_dir()
        )
        if not _same_directory(parent_info, local_root.parent.lstat()) or not _same_directory(root_info, local_root.lstat()):
            raise OSError(f"local scratch root changed during garbage collection: {local_root}")
        if apply and orphaned:
            raise OSError("Cannot safely remove orphan local scratch directories on this platform; no scratch files removed.")
        garbage = tuple(_scratch_garbage(local_root, name) for name in orphaned)
        if not _same_directory(parent_info, local_root.parent.lstat()) or not _same_directory(root_info, local_root.lstat()):
            raise OSError(f"local scratch root changed during garbage collection: {local_root}")
        return garbage

    # Never synthesize a follow-capable open if either flag is unavailable.
    directory_flag = getattr(os, "O_DIRECTORY", 0)
    nofollow_flag = getattr(os, "O_NOFOLLOW", 0)
    if not directory_flag or not nofollow_flag:
        raise OSError("Cannot safely remove local scratch without nonfollowing directory flags.")
    flags = os.O_RDONLY | directory_flag | nofollow_flag
    parent_fd = os.open(local_root.parent, flags)
    try:
        if not _same_directory(parent_info, os.fstat(parent_fd)):
            raise OSError(f"local scratch parent changed during garbage collection: {local_root.parent}")
        descriptor = os.open(local_root.name, flags, dir_fd=parent_fd)
        try:
            if not _same_directory(root_info, os.fstat(descriptor)):
                raise OSError(f"local scratch root changed during garbage collection: {local_root}")
            with os.scandir(descriptor) as entries:
                orphaned = sorted(
                    (entry.name, info)
                    for entry in entries
                    if entry.name not in live_session_ids and stat.S_ISDIR((info := entry.stat(follow_symlinks=False)).st_mode)
                )
            garbage: list[LocalScratchGarbage] = []
            for name, scanned in orphaned:
                if not _same_directory(parent_info, local_root.parent.lstat()) or not _same_directory(root_info, local_root.lstat()):
                    raise OSError(f"local scratch root changed during garbage collection: {local_root}")
                child_fd = os.open(name, flags, dir_fd=descriptor)
                try:
                    if not _same_directory(scanned, os.fstat(child_fd)) or not _same_directory(
                        scanned, os.stat(name, dir_fd=descriptor, follow_symlinks=False)
                    ):
                        raise OSError(f"orphan scratch directory changed during garbage collection: {name}")
                    item = _scratch_garbage(local_root, name, descriptor=child_fd)
                    if not _same_directory(parent_info, local_root.parent.lstat()) or not _same_directory(root_info, local_root.lstat()):
                        raise OSError(f"local scratch root changed during garbage collection: {local_root}")
                    if not _same_directory(scanned, os.stat(name, dir_fd=descriptor, follow_symlinks=False)):
                        raise OSError(f"orphan scratch directory changed during garbage collection: {name}")
                    if apply:
                        # Count and clear only the same pinned original. Never
                        # recursively delete a new object at the orphan name.
                        _clear_orphan_contents(child_fd)
                        if not _same_directory(scanned, os.stat(name, dir_fd=descriptor, follow_symlinks=False)):
                            raise OSError(f"orphan scratch directory changed during garbage collection: {name}")
                        os.rmdir(name, dir_fd=descriptor)
                    garbage.append(item)
                finally:
                    os.close(child_fd)
            return tuple(garbage)
        finally:
            os.close(descriptor)
    finally:
        os.close(parent_fd)
