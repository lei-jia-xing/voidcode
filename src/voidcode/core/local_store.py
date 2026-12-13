"""Core-owned per-session scratch directory backing ``local://`` URIs."""

from __future__ import annotations

import os
import shutil
from pathlib import Path
from typing import Final

from ..sdk._client_common import validated_session_id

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


def collect_orphaned_local_dirs(local_root: Path, *, live_session_ids: set[str], apply: bool) -> tuple[str, ...]:
    """Return (and when *apply* is true, delete) ``local/`` directories without live sessions."""
    if not local_root.is_dir():
        return ()
    root = local_root.resolve()
    removed: list[str] = []
    for entry in sorted(root.iterdir()):
        if not entry.is_dir() or entry.is_symlink():
            continue
        if entry.name in live_session_ids:
            continue
        removed.append(entry.name)
        if apply:
            shutil.rmtree(entry)
    return tuple(removed)
