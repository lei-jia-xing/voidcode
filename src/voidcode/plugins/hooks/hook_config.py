"""User argv hook configuration and the tool/path/argument rule matcher."""

from __future__ import annotations

import fnmatch
import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Annotated

from pydantic import AfterValidator, BaseModel, ConfigDict, Field, field_validator

from voidcode.sdk.json_values import json_wire_value
from voidcode.sdk.plugin import parse_plugin_config

MAX_TIMEOUT_SECONDS = 600.0
_PATH_ARGUMENT_KEYS: tuple[str, ...] = ("path", "file_path", "file", "target", "target_path", "directory", "dir")


def _nonblank(value: str) -> str:
    if not value.strip():
        raise ValueError("hook patterns must not be blank")
    return value


type _Word = Annotated[str, Field(min_length=1, pattern=r"^[^\x00]+$")]
type _Glob = Annotated[_Word, AfterValidator(_nonblank)]
type _Command = Annotated[list[_Word], Field(min_length=1)]


class _Rule(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, hide_input_in_errors=True)

    commands: list[_Command] = Field(min_length=1)
    tools: list[_Glob] = Field(default_factory=list)
    paths: list[_Glob] = Field(default_factory=list)
    arguments: dict[_Word, Annotated[list[_Word], Field(min_length=1)]] = Field(default_factory=dict)

    @field_validator("paths")
    @classmethod
    def _relative_paths(cls, paths: list[str]) -> list[str]:
        return [_nonblank(path.removeprefix("./")) for path in paths]


class _HooksConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, hide_input_in_errors=True)

    enabled: bool = True
    timeout_seconds: float = Field(default=30.0, gt=0, le=MAX_TIMEOUT_SECONDS, allow_inf_nan=False)
    pre_tool: list[_Command] = Field(default_factory=list)
    pre_tool_match: list[_Glob] = Field(default_factory=list)
    pre_tool_rules: list[_Rule] = Field(default_factory=list)
    post_tool: list[_Command] = Field(default_factory=list)
    post_tool_match: list[_Glob] = Field(default_factory=list)
    post_tool_rules: list[_Rule] = Field(default_factory=list)
    session_start: list[_Command] = Field(default_factory=list)
    session_end: list[_Command] = Field(default_factory=list)


@dataclass(frozen=True, slots=True)
class HookToolRule:
    commands: tuple[tuple[str, ...], ...]
    tools: tuple[str, ...] = ()
    paths: tuple[str, ...] = ()
    arguments: tuple[tuple[str, tuple[str, ...]], ...] = ()


@dataclass(frozen=True, slots=True)
class RuntimeHooksConfig:
    enabled: bool
    timeout_seconds: float
    pre_tool_rules: tuple[HookToolRule, ...]
    post_tool_rules: tuple[HookToolRule, ...]
    on_session_start: tuple[tuple[str, ...], ...]
    on_session_end: tuple[tuple[str, ...], ...]


def _rules(commands: list[list[str]], tools: list[str], rules: list[_Rule]) -> tuple[HookToolRule, ...]:
    """Flat commands run before matching rule groups, with their own tool filter."""
    groups = [HookToolRule(tuple(map(tuple, commands)), tuple(tools))] if commands else []
    groups.extend(
        HookToolRule(
            commands=tuple(map(tuple, rule.commands)),
            tools=tuple(rule.tools),
            paths=tuple(rule.paths),
            arguments=tuple((key, tuple(patterns)) for key, patterns in rule.arguments.items()),
        )
        for rule in rules
    )
    return tuple(groups)


def parse_hooks_config(config: Mapping[str, object] | None) -> RuntimeHooksConfig:
    parsed = parse_plugin_config(config, "hooks", _HooksConfig)
    return RuntimeHooksConfig(
        enabled=parsed.enabled,
        timeout_seconds=parsed.timeout_seconds,
        pre_tool_rules=_rules(parsed.pre_tool, parsed.pre_tool_match, parsed.pre_tool_rules),
        post_tool_rules=_rules(parsed.post_tool, parsed.post_tool_match, parsed.post_tool_rules),
        on_session_start=tuple(map(tuple, parsed.session_start)),
        on_session_end=tuple(map(tuple, parsed.session_end)),
    )


def _extract_tool_paths(arguments: Mapping[str, object], workspace: Path) -> tuple[PurePosixPath, ...]:
    values = [arguments.get(key) for key in _PATH_ARGUMENT_KEYS]
    paths = arguments.get("paths")
    if isinstance(paths, list | tuple):
        values.extend(paths)
    root = workspace.resolve()
    extracted: list[PurePosixPath] = []
    for raw in values:
        if not isinstance(raw, str) or not raw or "\0" in raw:
            continue
        resolved = (root / raw).resolve()
        if resolved.is_relative_to(root):
            extracted.append(PurePosixPath(*resolved.relative_to(root).parts))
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
        return json.dumps(json_wire_value(value), sort_keys=True, ensure_ascii=False)
    return str(value)


def hook_rule_matches(
    rule: HookToolRule,
    tool_name: str,
    arguments: Mapping[str, object],
    *,
    workspace: Path,
) -> bool:
    """Return True when ``tool_name``, extracted workspace paths, and configured arguments all match ``rule``."""
    if rule.tools and not any(fnmatch.fnmatchcase(tool_name, pattern) for pattern in rule.tools):
        return False
    if rule.paths:
        target_paths = _extract_tool_paths(arguments, workspace)
        if not any(path.full_match(pattern) for path in target_paths for pattern in rule.paths):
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
    "parse_hooks_config",
]
