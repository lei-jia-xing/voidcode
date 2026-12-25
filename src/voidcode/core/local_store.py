"""Core-owned per-session scratch directory backing ``local://`` URIs."""

from __future__ import annotations

import os
import shutil
import stat
from collections.abc import Callable, Generator, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Final

from ..sdk._client_common import validated_session_id
from ..sdk.maintenance import LocalScratchGarbage

LOCAL_DIRECTORY: Final = "local"


def _owned_directory_info(path: Path, *, label: str) -> os.stat_result | None:
    """Inspect a single directory entry without resolving links or junctions."""
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    if not stat.S_ISDIR(info.st_mode) or path.is_junction():
        raise OSError(f"{label} must be a regular directory: {path}")
    return info


def _ensure_owned_directory(path: Path, *, label: str, parents: bool = False) -> None:
    """Create private scratch without chmod'ing a followed destination."""
    if _owned_directory_info(path, label=label) is None:
        path.mkdir(mode=0o700, parents=parents, exist_ok=True)
    if _owned_directory_info(path, label=label) is None:
        raise OSError(f"{label} is unavailable: {path}")


def session_local_dir(local_root: Path, session_id: str, *, create: bool = False) -> Path:
    """Return only the actual directory owned by this session under the selected state root."""
    sid = validated_session_id(session_id)
    # The state location may itself be explicitly relocated, but neither the
    # core-owned scratch root nor a session child may redirect elsewhere.
    root = local_root.parent.resolve() / local_root.name
    target = root / sid
    _owned_directory_info(root, label="local scratch root")
    _owned_directory_info(target, label="session scratch directory")
    if create:
        _ensure_owned_directory(root, label="local scratch root", parents=True)
        _ensure_owned_directory(target, label="session scratch directory")
        # Recheck both before returning a newly created path. Directory
        # identity may be changed by a non-cooperating filesystem process.
        if (
            _owned_directory_info(root, label="local scratch root") is None
            or _owned_directory_info(target, label="session scratch directory") is None
        ):
            raise OSError(f"session scratch directory is unavailable: {target}")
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
    # A fork owns a new scratch directory. Never merge with stale contents
    # from another scratch lifetime (including a link to an outside file).
    if any(target.iterdir()):
        raise FileExistsError(f"fork target scratch directory must be empty: {target}")
    for item in entries:
        dest = target / item.name
        if item.is_symlink() or item.is_junction():
            continue
        if item.is_dir():
            shutil.copytree(
                item,
                dest,
                symlinks=False,
                ignore=lambda _dir, names: [n for n in names if (Path(_dir) / n).is_symlink() or (Path(_dir) / n).is_junction()],
            )
        elif item.is_file():
            # Exclusive creation also refuses any leaf that appeared since
            # the empty-directory check, including a dangling symlink.
            with item.open("rb") as reader, dest.open("xb") as writer:
                shutil.copyfileobj(reader, writer)
            shutil.copystat(item, dest)


def delete_session_local_dir(local_root: Path, session_id: str) -> None:
    """Remove a pruned or orphaned session's ``local/`` directory when present."""
    with prepare_session_local_cleanup(local_root, {session_id}) as cleanup:
        cleanup.collect(apply=True)


def _local_gc_fd_supported() -> bool:
    """Whether local cleanup can pin a non-followed root and unlink below it."""
    return bool(
        getattr(os, "O_DIRECTORY", 0) and getattr(os, "O_NOFOLLOW", 0) and os.scandir in os.supports_fd and shutil.rmtree.avoids_symlink_attacks
    )


def _local_gc_open_flags() -> int:
    directory_flag = getattr(os, "O_DIRECTORY", 0)
    nofollow_flag = getattr(os, "O_NOFOLLOW", 0)
    if not directory_flag or not nofollow_flag:
        raise OSError("Cannot safely remove local scratch without nonfollowing directory flags.")
    return os.O_RDONLY | directory_flag | nofollow_flag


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


@dataclass(frozen=True, slots=True)
class LocalScratchCleanup:
    """A snapshot of selected directory identities, valid while its context holds the fds."""

    local_root: Path
    parent_info: os.stat_result | None
    root_info: os.stat_result | None
    descriptor: int | None
    candidates: tuple[tuple[str, os.stat_result], ...]

    def _check_root(self) -> None:
        if (
            self.parent_info is None
            or self.root_info is None
            or not _same_directory(self.parent_info, self.local_root.parent.lstat())
            or not _same_directory(self.root_info, self.local_root.lstat())
        ):
            raise OSError(f"local scratch root changed during garbage collection: {self.local_root}")

    def collect(self, *, apply: bool) -> tuple[LocalScratchGarbage, ...]:
        if not self.candidates:
            return ()
        self._check_root()
        if self.descriptor is None:
            # Preview is useful without a no-follow directory handle, but
            # recursive removal must not rely on a check-then-follow path.
            if apply:
                raise OSError("Cannot safely remove orphan local scratch directories on this platform; no scratch files removed.")
            garbage = tuple(_scratch_garbage(self.local_root, name) for name, _ in self.candidates)
            self._check_root()
            return garbage

        flags = _local_gc_open_flags()
        garbage: list[LocalScratchGarbage] = []
        for name, scanned in self.candidates:
            self._check_root()
            child_fd = os.open(name, flags, dir_fd=self.descriptor)
            try:
                if not _same_directory(scanned, os.fstat(child_fd)) or not _same_directory(
                    scanned, os.stat(name, dir_fd=self.descriptor, follow_symlinks=False)
                ):
                    raise OSError(f"orphan scratch directory changed during garbage collection: {name!r}")
                item = _scratch_garbage(self.local_root, name, descriptor=child_fd)
                self._check_root()
                if not _same_directory(scanned, os.stat(name, dir_fd=self.descriptor, follow_symlinks=False)):
                    raise OSError(f"orphan scratch directory changed during garbage collection: {name!r}")
                if apply:
                    # Count and clear only the same pinned original. Never
                    # recursively delete a new object at the orphan name.
                    _clear_orphan_contents(child_fd)
                    if not _same_directory(scanned, os.stat(name, dir_fd=self.descriptor, follow_symlinks=False)):
                        raise OSError(f"orphan scratch directory changed during garbage collection: {name!r}")
                    os.rmdir(name, dir_fd=self.descriptor)
                garbage.append(item)
            finally:
                os.close(child_fd)
        return tuple(garbage)


@contextmanager
def _plan_local_cleanup(local_root: Path, *, selected: Callable[[str], bool], require_owned: bool) -> Generator[LocalScratchCleanup]:
    """Select only the requested directories, pinning the workspace state root."""
    empty = LocalScratchCleanup(local_root, None, None, None, ())
    parent_info = _owned_directory_info(local_root.parent, label="local scratch parent")
    if parent_info is None:
        yield empty
        return
    root_info = _owned_directory_info(local_root, label="local scratch root")
    if root_info is None:
        yield empty
        return

    def check_entry(name: str, info: os.stat_result, *, junction: bool = False) -> bool:
        if stat.S_ISDIR(info.st_mode) and not junction:
            return True
        if require_owned:
            raise OSError(f"local scratch entry must be a regular directory: {name!r}")
        return False

    if not _local_gc_fd_supported():
        found: list[tuple[str, os.stat_result]] = []
        for entry in sorted(local_root.iterdir()):
            if selected(entry.name):
                info = entry.lstat()
                if check_entry(entry.name, info, junction=entry.is_junction()):
                    found.append((entry.name, info))
        if require_owned and found:
            raise OSError("Cannot safely remove selected local scratch directories on this platform.")
        yield LocalScratchCleanup(local_root, parent_info, root_info, None, tuple(found))
        return

    flags = _local_gc_open_flags()
    parent_fd = os.open(local_root.parent, flags)
    try:
        if not _same_directory(parent_info, os.fstat(parent_fd)):
            raise OSError(f"local scratch parent changed during garbage collection: {local_root.parent}")
        descriptor = os.open(local_root.name, flags, dir_fd=parent_fd)
        try:
            if not _same_directory(root_info, os.fstat(descriptor)):
                raise OSError(f"local scratch root changed during garbage collection: {local_root}")
            with os.scandir(descriptor) as entries:
                candidates = tuple(
                    sorted(
                        (entry.name, info)
                        for entry in entries
                        if selected(entry.name) and check_entry(entry.name, (info := entry.stat(follow_symlinks=False)))
                    )
                )
            yield LocalScratchCleanup(local_root, parent_info, root_info, descriptor, candidates)
        finally:
            os.close(descriptor)
    finally:
        os.close(parent_fd)


def collect_orphaned_local_dirs(local_root: Path, *, live_session_ids: set[str], apply: bool) -> tuple[LocalScratchGarbage, ...]:
    """Find or safely remove orphan scratch dirs; never follow linked roots or children."""
    with _plan_local_cleanup(local_root, selected=lambda name: name not in live_session_ids, require_owned=False) as cleanup:
        return cleanup.collect(apply=apply)


@contextmanager
def prepare_session_local_cleanup(local_root: Path, session_ids: set[str]) -> Generator[LocalScratchCleanup]:
    """Prepare cleanup for exact session IDs; refuse unsafe targeted entries before history mutation."""
    selected = {validated_session_id(session_id) for session_id in session_ids}
    with _plan_local_cleanup(local_root, selected=selected.__contains__, require_owned=True) as cleanup:
        yield cleanup
