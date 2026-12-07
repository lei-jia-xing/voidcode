"""User argv hook configuration and the tool/path/argument rule matcher."""

from __future__ import annotations

import fnmatch
import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

#: Hard ceiling for one configured hook command. The executor also clamps, so a
#: directly constructed config can never turn into an unbounded wait.
MAX_TIMEOUT_SECONDS = 600.0
_PATH_ARGUMENT_KEYS: tuple[str, ...] = ("path", "file_path", "file", "target", "target_path", "directory", "dir")


@dataclass(frozen=True, slots=True)
class HookToolRule:
    """Fine-grained rule group scoping hook commands by tool globs, workspace paths, and arguments."""

    commands: tuple[tuple[str, ...], ...]
    tools: tuple[str, ...] = ()
    paths: tuple[str, ...] = ()
    arguments: tuple[tuple[str, tuple[str, ...]], ...] = ()


@dataclass(frozen=True, slots=True)
class RuntimeHooksConfig:
    enabled: bool | None = True
    timeout_seconds: float = 30.0
    pre_tool: tuple[tuple[str, ...], ...] = ()
    #: Optional tool-name glob filters for the tool-hook surfaces. Empty means
    #: "match every tool" (backcompat); non-empty filters with stdlib fnmatch.
    pre_tool_match: tuple[str, ...] = ()
    pre_tool_rules: tuple[HookToolRule, ...] = ()
    post_tool: tuple[tuple[str, ...], ...] = ()
    post_tool_match: tuple[str, ...] = ()
    post_tool_rules: tuple[HookToolRule, ...] = ()
    on_session_start: tuple[tuple[str, ...], ...] = ()
    on_session_end: tuple[tuple[str, ...], ...] = ()


def hook_tool_matches(patterns: Sequence[str], tool_name: str) -> bool:
    """Return True when ``tool_name`` passes the surface glob filter.

    Wired into ``run_tool_hooks`` for the ``pre_tool``/``post_tool`` surfaces;
    that loop calls this with the surface's ``*_match`` tuple before running
    any command. Empty patterns match all (backcompat), otherwise stdlib
    ``fnmatch.fnmatchcase`` applies and is case-sensitive.
    """
    if not patterns:
        return True
    return any(fnmatch.fnmatchcase(tool_name, pattern) for pattern in patterns)


def _normalize_rel_posix(raw: str, workspace: Path) -> str | None:
    if not raw or "\0" in raw:
        return None
    ws = workspace.resolve()
    candidate = Path(raw)
    resolved = candidate.resolve() if candidate.is_absolute() else (ws / candidate).resolve()
    try:
        rel = resolved.relative_to(ws)
    except ValueError:
        return None
    return "." if not rel.parts else PurePosixPath(*rel.parts).as_posix()


def _extract_tool_paths(arguments: Mapping[str, object], workspace: Path) -> tuple[str, ...]:
    extracted: list[str] = []
    for key in _PATH_ARGUMENT_KEYS:
        raw = arguments.get(key)
        if isinstance(raw, str):
            norm = _normalize_rel_posix(raw, workspace)
            if norm is not None:
                extracted.append(norm)
    raw_many = arguments.get("paths")
    if isinstance(raw_many, (list, tuple)):
        for item in raw_many:
            if isinstance(item, str):
                norm = _normalize_rel_posix(item, workspace)
                if norm is not None:
                    extracted.append(norm)
    return tuple(extracted)


def _argument_match_text(value: object) -> str | None:
    if value is None:
        return None
    if isinstance(value, str):
        return value
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return str(value)
    if isinstance(value, (Mapping, Sequence)):
        return json.dumps(value, sort_keys=True, ensure_ascii=False)
    return str(value)


def hook_rule_matches(
    rule: HookToolRule,
    tool_name: str,
    arguments: Mapping[str, object],
    *,
    workspace: Path,
) -> bool:
    """Return True when ``tool_name``, extracted workspace paths, and configured arguments all match ``rule``."""
    if rule.tools and not hook_tool_matches(rule.tools, tool_name):
        return False
    if rule.paths:
        target_paths = _extract_tool_paths(arguments, workspace)
        if not target_paths:
            return False
        if not any(PurePosixPath(rel).full_match(pattern) for rel in target_paths for pattern in rule.paths):
            return False
    for key, globs in rule.arguments:
        text = _argument_match_text(arguments.get(key))
        if text is None:
            return False
        if not any(fnmatch.fnmatchcase(text, pattern) for pattern in globs):
            return False
    return True


__all__ = [
    "MAX_TIMEOUT_SECONDS",
    "HookToolRule",
    "RuntimeHooksConfig",
    "hook_rule_matches",
    "hook_tool_matches",
]
