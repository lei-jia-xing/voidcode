"""Strict plugin configuration for workspace skills."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Annotated, Self

from pydantic import BaseModel, ConfigDict, Field, model_validator

from voidcode.sdk.plugin import parse_plugin_config

DEFAULT_SKILL_SEARCH_PATHS: tuple[str, ...] = (".voidcode/skills",)


class SkillEnableRule(BaseModel):
    """Select a skill by exact name or by file/directory path."""

    model_config = ConfigDict(extra="forbid", strict=True, frozen=True, hide_input_in_errors=True, str_strip_whitespace=True, str_min_length=1)

    name: str | None = None
    path: str | None = None
    enabled: bool = True

    @model_validator(mode="after")
    def _one_selector(self) -> Self:
        if (self.name is None) == (self.path is None):
            raise ValueError("skill config rule requires exactly one of 'name' or 'path'")
        return self


class _SkillsInput(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, hide_input_in_errors=True)

    enabled: bool = False
    paths: list[Annotated[str, Field(pattern=r"\S")]] = Field(default_factory=lambda: list(DEFAULT_SKILL_SEARCH_PATHS))
    config: list[SkillEnableRule] = Field(default_factory=list)


@dataclass(frozen=True, slots=True)
class SkillsConfig:
    enabled: bool = False
    paths: tuple[str, ...] = DEFAULT_SKILL_SEARCH_PATHS
    rules: tuple[SkillEnableRule, ...] = ()


def parse_skills_config(config: Mapping[str, object] | None) -> SkillsConfig:
    parsed = parse_plugin_config(config, "skills", _SkillsInput)
    return SkillsConfig(enabled=parsed.enabled, paths=tuple(parsed.paths), rules=tuple(parsed.config))
