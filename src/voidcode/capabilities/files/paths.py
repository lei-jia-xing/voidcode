"""Shared bounds, path utilities, diff helpers, and argument validators for file capabilities."""

from __future__ import annotations

import difflib
import re
from collections.abc import Sequence
from io import StringIO
from pathlib import Path, PurePath

from pydantic import ValidationInfo

from voidcode.sdk.tools import LOCAL_URI_PREFIX

#: Upper bound for an explicit ``limit`` so one call cannot materialize an
#: unbounded match list.
MAX_RESULT_LIMIT = 5000

#: Maximum UTF-8 bytes of caller-supplied replacement text in one mutation call.
#:
#: The bound is on what the caller sends (``write.content``, the text edits'
#: ``newString``, or the range edits' ``newText``), never on the size of the
#: resulting file: editing a large file stays possible, while one call cannot
#: inject an unbounded payload.
MAX_MUTATION_CONTENT_BYTES = 64 * 1024

#: Directory names file-discovery tools never descend into by default.
#:
#: Entries are exact directory names matched at any depth, never globs or path
#: fragments, and they apply only while walking below the requested search
#: root: an explicit ``path`` that names one of these directories is searched,
#: because the caller asked for it directly.
DEFAULT_IGNORE_PATTERNS = frozenset(
    {
        "node_modules",
        "__pycache__",
        ".git",
        "dist",
        "build",
        "target",
        "vendor",
        ".venv",
        "venv",
        ".idea",
        ".vscode",
        ".coverage",
        "coverage",
        "tmp",
        "temp",
        ".cache",
        ".pytest_cache",
        ".ruff_cache",
        ".mypy_cache",
        ".hypothesis",
        ".codegraph",
        ".next",
        "htmlcov",
        "logs",
    }
)


def is_default_ignored(relative: PurePath, *, is_directory: bool) -> bool:
    """True when a directory component of ``relative`` is default-ignored.

    Only directory components count: a regular file named like an entry (for
    example ``build``) is not hidden from directory listings.
    """
    parts = relative.parts if is_directory else relative.parts[:-1]
    return any(part in DEFAULT_IGNORE_PATTERNS for part in parts)


def has_hidden_component(relative: PurePath) -> bool:
    """True when any component of ``relative`` starts with ``.``."""
    return any(part.startswith(".") for part in relative.parts)


def full_match_path(relative_path: str | PurePath, pattern: str, *, basename_any_depth: bool = False) -> bool:
    """One glob dialect for every file-discovery tool.

    ``pathlib`` ``full_match`` semantics. With ``basename_any_depth`` a pattern
    without a separator is anchored to the basename at any depth (ripgrep-like
    filters: ``*.py`` selects every Python file); otherwise the pattern is
    anchored to the given path, which is what ``glob``'s search-relative
    patterns mean. Callers choose which path to match (the search-relative path
    for ``glob``, the workspace-relative path for ``grep``'s filters).
    """
    if basename_any_depth and "/" not in pattern and not pattern.startswith("**/"):
        pattern = f"**/{pattern}"
    path = PurePath(relative_path) if isinstance(relative_path, str) else relative_path
    return path.full_match(pattern)


def matches_path_filters(relative: str, *, include: Sequence[str] | None, exclude: Sequence[str] | None) -> bool:
    """Filter workspace-relative paths before reading files or parsing symbols."""
    if include and not any(full_match_path(relative, pattern, basename_any_depth=True) for pattern in include):
        return False
    return not exclude or not any(full_match_path(relative, pattern, basename_any_depth=True) for pattern in exclude)


def validate_non_empty(value: str, info: ValidationInfo) -> str:
    if not value.strip():
        raise ValueError(f"{info.field_name} must not be empty")
    return value


def validate_glob_patterns(value: list[str] | None) -> list[str] | None:
    if value is None:
        return None
    if not all(item.strip() for item in value):
        raise ValueError("glob patterns must be non-empty strings")
    return value


def to_display_path(path: Path, workspace_root: Path) -> str:
    """Format path as relative to workspace root when inside, or as_posix() when external."""
    resolved_workspace = workspace_root.resolve()
    resolved_path = path.resolve()
    if resolved_path.is_relative_to(resolved_workspace):
        return resolved_path.relative_to(resolved_workspace).as_posix()
    return resolved_path.as_posix()


class PathEscapesWorkspaceError(ValueError):
    """A resolved path lies outside the workspace and the caller forbade it."""


def resolve_workspace_path(
    workspace: Path,
    raw_path: str | Path,
    *,
    allow_outside_workspace: bool = True,
) -> tuple[Path, str]:
    """Resolve candidate path against workspace root and format display path.

    Returns:
        tuple[Path, str]: The fully resolved absolute target Path and its display string
        (relative to workspace root if inside workspace, else absolute posix path).
    """
    workspace_root = workspace.resolve()
    requested = Path(raw_path)
    candidate = (requested if requested.is_absolute() else workspace_root / requested).resolve()
    is_external = not candidate.is_relative_to(workspace_root)
    if not allow_outside_workspace and is_external:
        raise PathEscapesWorkspaceError(f"Path escapes workspace: {raw_path}")
    display_path = candidate.as_posix() if is_external else candidate.relative_to(workspace_root).as_posix()
    return candidate, display_path


def parse_local_relative(raw_path: str) -> str | None:
    """Return relative path inside ``local://``, ``''`` for root, or ``None`` if not ``local://``."""
    if not raw_path.startswith(LOCAL_URI_PREFIX):
        return None
    suffix = raw_path[len(LOCAL_URI_PREFIX) :]
    if "\0" in suffix:
        raise ValueError("embedded null character in local:// path")
    return suffix.lstrip("/")


def literal_target_path(workspace: Path, raw_path: str, *, local_root: Path | None = None) -> Path:
    """Unresolved target path for leaf-symlink checks across workspace and ``local://`` roots."""
    rel = parse_local_relative(raw_path)
    if rel is not None:
        if local_root is None:
            raise ValueError("session local:// storage is unavailable")
        return local_root / rel if rel else local_root
    requested = Path(raw_path)
    return requested if requested.is_absolute() else workspace / requested


def resolve_target_path(
    workspace: Path,
    raw_path: str,
    *,
    local_root: Path | None = None,
    allow_outside_workspace: bool = True,
    allow_empty_local: bool = False,
) -> tuple[Path, str, bool]:
    """Resolve either a workspace path or a ``local://`` URI into ``(candidate, display_path, is_local)``."""
    rel = parse_local_relative(raw_path)
    if rel is not None:
        if local_root is None:
            raise ValueError("session local:// storage is unavailable")
        if not rel and not allow_empty_local:
            raise PathEscapesWorkspaceError(f"local:// URI requires a path: {raw_path}")
        root = local_root.resolve()
        candidate = root if not rel else (root / rel).resolve()
        if not candidate.is_relative_to(root):
            raise PathEscapesWorkspaceError(f"Path escapes local:// root: {raw_path}")
        display = LOCAL_URI_PREFIX if not rel else f"{LOCAL_URI_PREFIX}{candidate.relative_to(root).as_posix()}"
        return candidate, display, True
    candidate, display = resolve_workspace_path(workspace, raw_path, allow_outside_workspace=allow_outside_workspace)
    return candidate, display, False


def summarize_diff(*, path: Path | str, before: str, after: str) -> tuple[str, int, int]:
    """Calculate unified diff and line addition/deletion counts between two text states."""
    lines = list(
        difflib.unified_diff(
            StringIO(before, newline="").readlines(),
            StringIO(after, newline="").readlines(),
            fromfile=str(path),
            tofile=str(path),
        )
    )
    additions = sum(line.startswith("+") for line in lines[2:])
    deletions = sum(line.startswith("-") for line in lines[2:])
    diff = "".join(line if line.endswith(("\r", "\n")) else line + "\n\\ No newline at end of file\n" for line in lines)
    return diff, additions, deletions


_LINE_ENDING_PATTERN = re.compile(r"\r\n|\r|\n")


def normalize_line_endings(text: str) -> str:
    """Normalize CRLF and CR to standard LF."""
    return text.replace("\r\n", "\n").replace("\r", "\n")


def line_ending_kinds(text: str) -> frozenset[str]:
    """The distinct line-ending tokens present: LF, CRLF, and/or lone CR."""
    return frozenset(_LINE_ENDING_PATTERN.findall(text))


def encode_line_endings(text: str, ending: str | None) -> str:
    """Re-encode LF text with one uniform file ending; ``None`` keeps LF."""
    if ending is None or ending == "\n":
        return text
    return text.replace("\n", ending)


__all__ = [
    "DEFAULT_IGNORE_PATTERNS",
    "MAX_MUTATION_CONTENT_BYTES",
    "MAX_RESULT_LIMIT",
    "PathEscapesWorkspaceError",
    "encode_line_endings",
    "full_match_path",
    "has_hidden_component",
    "is_default_ignored",
    "line_ending_kinds",
    "normalize_line_endings",
    "resolve_workspace_path",
    "summarize_diff",
    "to_display_path",
    "validate_glob_patterns",
    "validate_non_empty",
]
