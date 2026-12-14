"""Shared scoped approval-policy pattern normalization, matching, and suggestion."""

from __future__ import annotations

import shlex
from collections.abc import Mapping
from pathlib import PurePosixPath

_SHELL_UNSAFE_MARKERS: tuple[str, ...] = ("\x00", "\n", "\r", ";", "|", "&", ">", "<", "`", "$(", "${")


def _split_safe_command_tokens(command: str) -> list[str] | None:
    """Split a shell command into POSIX tokens, rejecting injection metacharacters."""
    if not command or not command.strip():
        return None
    if any(marker in command for marker in _SHELL_UNSAFE_MARKERS):
        return None
    try:
        tokens = shlex.split(command, posix=True)
    except ValueError:
        return None
    return tokens or None


def _normalize_policy_path(raw: str) -> tuple[bool, tuple[str, ...]] | None:
    """Normalize a path for policy prefix checks, rejecting NUL bytes and ``..`` traversal."""
    if not raw or "\x00" in raw:
        return None
    posix = raw.replace("\\", "/")
    is_abs = posix.startswith("/")
    raw_segments = [seg for seg in posix.split("/") if seg and seg != "."]
    if any(seg == ".." for seg in raw_segments):
        return None
    parts = PurePosixPath("/" + "/".join(raw_segments) if is_abs else "/".join(raw_segments)).parts
    normalized = tuple(p for p in parts if p not in ("", "/", "."))
    if not normalized and not is_abs:
        return None
    return is_abs, normalized


def _command_matches_prefix(command: str, prefix: str) -> bool:
    """Match a shell command against an allowed token prefix, refusing shell chaining/injection."""
    cmd_tokens = _split_safe_command_tokens(command)
    prefix_tokens = _split_safe_command_tokens(prefix)
    if cmd_tokens is None or prefix_tokens is None or len(cmd_tokens) < len(prefix_tokens):
        return False
    return cmd_tokens[: len(prefix_tokens)] == prefix_tokens


def _path_matches_prefix(raw_path: str, raw_prefix: str) -> bool:
    """Match a path on normalized segment boundaries (never partial directory names or traversal)."""
    parsed_path = _normalize_policy_path(raw_path)
    parsed_prefix = _normalize_policy_path(raw_prefix)
    if parsed_path is None or parsed_prefix is None:
        return False
    path_abs, path_parts = parsed_path
    prefix_abs, prefix_parts = parsed_prefix
    if path_abs != prefix_abs or len(path_parts) < len(prefix_parts):
        return False
    return path_parts[: len(prefix_parts)] == prefix_parts


def suggest_scoped_policy_pattern(arguments: Mapping[str, object]) -> str | None:
    """Derive a safe command or directory prefix rule from approval arguments, or None."""
    raw_cmd = arguments.get("command")
    if isinstance(raw_cmd, str) and (tokens := _split_safe_command_tokens(raw_cmd)) is not None:
        if len(tokens) >= 2 and not tokens[1].startswith("-") and "/" not in tokens[1] and not tokens[1].startswith("."):
            return f"cmd:{tokens[0]} {tokens[1]}"
        return f"cmd:{tokens[0]}"
    raw_path = arguments.get("path")
    if isinstance(raw_path, str) and (parsed := _normalize_policy_path(raw_path)) is not None:
        is_abs, segments = parsed
        if segments:
            prefix = "/" if is_abs else ""
            if len(segments) >= 2:
                return f"path:{prefix}{'/'.join(segments[:-1])}/"
            return f"path:{prefix}{segments[0]}"
    return None


def matches_approval_policy_pattern(
    pattern: str,
    arguments: Mapping[str, object],
    *,
    path_argument_keys: tuple[str, ...] = ("path",),
) -> bool:
    """Evaluate one scoped approval-policy pattern strictly against command or declared path arguments."""
    if not pattern or not pattern.strip():
        return False
    effective_path_keys = path_argument_keys if path_argument_keys else ("path",)
    if pattern.startswith("cmd:"):
        cmd_prefix = pattern[4:].strip()
        command = arguments.get("command")
        return isinstance(command, str) and _command_matches_prefix(command, cmd_prefix)
    if pattern.startswith("path:"):
        path_prefix = pattern[5:].strip()
        for key in effective_path_keys:
            raw_val = arguments.get(key)
            if isinstance(raw_val, str) and _path_matches_prefix(raw_val, path_prefix):
                return True
        return False
    command = arguments.get("command")
    if isinstance(command, str) and _command_matches_prefix(command, pattern):
        return True
    for key in effective_path_keys:
        raw_val = arguments.get(key)
        if isinstance(raw_val, str) and _path_matches_prefix(raw_val, pattern):
            return True
    return False
