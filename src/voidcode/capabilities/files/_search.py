"""Filesystem traversal shared by glob and grep."""

from __future__ import annotations

import stat
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path, PurePath

from voidcode.sdk.provider import ProviderAbortSignal

from .gitignore import GitIgnoreMatcher
from .paths import DEFAULT_IGNORE_PATTERNS, full_match_path, has_hidden_component


@dataclass(frozen=True, slots=True)
class SearchFile:
    path: Path
    relative: str
    mtime: float


def _fail_walk(error: OSError) -> None:
    raise error


def _glob_prefix(root: Path, pattern: str) -> tuple[tuple[str, ...], Path]:
    # Normalized literal segments opt into default-ignored directories such as logs/.
    explicit = PurePath(pattern).parts[:-1]
    for index, part in enumerate(explicit):
        if any(ch in part for ch in "*?["):
            explicit = explicit[:index]
            break

    # Only narrow the walk when the original pattern names a literal directory.
    parts: list[str] = []
    for part in pattern.split("/")[:-1]:
        if part in ("", ".", "..") or any(ch in part for ch in "*?[{"):
            break
        parts.append(part)
    return explicit, root.joinpath(*parts) if parts else root


def search_files(
    root: Path,
    *,
    project_root: Path,
    signal: ProviderAbortSignal | None,
    include_hidden: bool,
    gitignore: GitIgnoreMatcher | None,
    pattern: str | None = None,
) -> Iterator[SearchFile]:
    """Match the pattern below root. Apply hidden and Git rules relative to the project."""
    if signal is not None and signal.cancelled:
        return
    if pattern is None:
        metadata = root.stat()
        if stat.S_ISREG(metadata.st_mode):
            # An explicit file may be outside the workspace and bypasses directory rules.
            relative = root.relative_to(project_root) if root.is_relative_to(project_root) else root
            yield SearchFile(root, relative.as_posix(), metadata.st_mtime)
            return
        explicit_prefix, narrowed = (), root
    else:
        explicit_prefix, narrowed = _glob_prefix(root, pattern)

    prefix = root.relative_to(project_root)

    def project_path(scanned: PurePath) -> PurePath:
        return prefix / scanned if prefix.parts else scanned

    def excluded(relative: PurePath, *, is_directory: bool) -> bool:
        return (not include_hidden and has_hidden_component(relative)) or (
            gitignore is not None and gitignore.is_ignored(relative.as_posix(), is_directory=is_directory)
        )

    def prune_directory(scanned: PurePath) -> bool:
        # The top-down walk has already checked all parent directories.
        if scanned.name in DEFAULT_IGNORE_PATTERNS and scanned.parts != explicit_prefix[: len(scanned.parts)]:
            return True
        return excluded(project_path(scanned), is_directory=True)

    walk_root = root
    if narrowed != root:
        if narrowed.is_dir() and not narrowed.is_symlink():
            if prune_directory(narrowed.relative_to(root)):
                return
            walk_root = narrowed
        elif not narrowed.exists():
            return

    for directory, dirnames, filenames in walk_root.walk(on_error=_fail_walk):
        if signal is not None and signal.cancelled:
            return
        scanned_dir = directory.relative_to(root)
        dirnames[:] = sorted(name for name in dirnames if not prune_directory(scanned_dir / name))
        for name in sorted(filenames):
            if signal is not None and signal.cancelled:
                return
            scanned = scanned_dir / name
            if pattern is not None and not full_match_path(scanned, pattern):
                continue
            relative = project_path(scanned)
            if excluded(relative, is_directory=False):
                continue
            path = directory / name
            try:
                metadata = path.stat()
            except OSError:
                continue
            if stat.S_ISREG(metadata.st_mode):
                yield SearchFile(path, relative.as_posix(), metadata.st_mtime)
