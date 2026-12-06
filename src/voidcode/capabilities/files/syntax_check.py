"""Optional tree-sitter parse degradation warnings (warn-only, never rewrites)."""

from __future__ import annotations

import importlib
from collections.abc import Mapping
from pathlib import Path
from typing import Protocol

_MAX_SYNTAX_CHECK_BYTES = 512 * 1024

_EXTENSION_LANGUAGES: Mapping[str, str] = {
    ".py": "python",
    ".pyi": "python",
    ".js": "javascript",
    ".mjs": "javascript",
    ".cjs": "javascript",
    ".jsx": "javascript",
    ".ts": "typescript",
    ".mts": "typescript",
    ".cts": "typescript",
    ".tsx": "tsx",
    ".rs": "rust",
    ".go": "go",
    ".json": "json",
    ".toml": "toml",
    ".yaml": "yaml",
    ".yml": "yaml",
    ".c": "c",
    ".h": "c",
    ".cc": "cpp",
    ".cpp": "cpp",
    ".cxx": "cpp",
    ".hpp": "cpp",
    ".java": "java",
    ".rb": "ruby",
    ".sh": "bash",
    ".bash": "bash",
}

#: Normalize kernel / notebook metadata language names to tree-sitter identifiers.
_LANGUAGE_ALIASES: Mapping[str, str] = {
    "python": "python",
    "python3": "python",
    "javascript": "javascript",
    "typescript": "typescript",
    "rust": "rust",
    "go": "go",
    "bash": "bash",
    "sh": "bash",
    "ruby": "ruby",
    "c": "c",
    "cpp": "cpp",
    "c++": "cpp",
    "java": "java",
}


class _Point(Protocol):
    row: int
    column: int


class _Node(Protocol):
    @property
    def type(self) -> str: ...
    @property
    def has_error(self) -> bool: ...
    @property
    def is_error(self) -> bool: ...
    @property
    def is_missing(self) -> bool: ...
    @property
    def start_point(self) -> _Point: ...
    @property
    def children(self) -> tuple[_Node, ...] | list[_Node]: ...


class _Tree(Protocol):
    @property
    def root_node(self) -> _Node: ...


class _Parser(Protocol):
    def parse(self, source: bytes) -> _Tree: ...


def _load_parser(language: str) -> _Parser | None:
    """Return a parser from optional ``tree_sitter_language_pack``, else ``None``."""
    try:
        pack = importlib.import_module("tree_sitter_language_pack")
    except ImportError:
        return None
    get_parser = getattr(pack, "get_parser", None)
    if not callable(get_parser):
        return None
    try:
        parser = get_parser(language)
    except Exception:
        return None
    return parser if hasattr(parser, "parse") else None


def syntax_language_for_path(path: Path | str, *, explicit_language: str | None = None) -> str | None:
    """Infer tree-sitter language name from an explicit tag or file extension."""
    if explicit_language:
        normalized = explicit_language.strip().lower()
        return _LANGUAGE_ALIASES.get(normalized, normalized)
    return _EXTENSION_LANGUAGES.get(Path(path).suffix.lower())


def tree_sitter_warnings(
    path: Path | str,
    text: str,
    *,
    language: str | None = None,
    max_warnings: int = 5,
) -> tuple[str, ...]:
    """Return parse-degradation warnings when optional tree-sitter reports syntax errors."""
    raw = text.encode("utf-8", errors="ignore")
    if not raw or len(raw) > _MAX_SYNTAX_CHECK_BYTES:
        return ()
    lang = syntax_language_for_path(path, explicit_language=language)
    if lang is None:
        return ()
    parser = _load_parser(lang)
    if parser is None:
        return ()
    try:
        root = parser.parse(raw).root_node
    except Exception:
        return ()
    if not root.has_error:
        return ()

    display = Path(path).as_posix()
    warnings: list[str] = []
    stack: list[_Node] = [root]
    while stack and len(warnings) < max_warnings:
        node = stack.pop()
        line = node.start_point.row + 1
        col = node.start_point.column + 1
        if node.is_missing:
            warnings.append(f"syntax warning ({lang}): missing token '{node.type}' at {display}:{line}:{col}")
            continue
        if node.is_error:
            warnings.append(f"syntax warning ({lang}): syntax parse error at {display}:{line}:{col}")
            continue
        if node.has_error:
            children = node.children
            stack.extend(reversed(children))

    if not warnings:
        warnings.append(f"syntax warning ({lang}): syntax error detected in {display}")
    return tuple(warnings)
