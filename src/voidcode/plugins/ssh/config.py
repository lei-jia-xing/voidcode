"""Strict configuration models and parsing for the optional ``ssh`` plugin."""

from __future__ import annotations

import re
from collections.abc import Mapping

from pydantic import BaseModel, ConfigDict, Field, ValidationInfo, field_validator

from voidcode.sdk.plugin import strict_plugin_config

_ALIAS_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")


def _clean_ssh_token(value: str, *, field_name: str) -> str:
    if not value or any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in value):
        raise ValueError(f"ssh {field_name} cannot be empty or contain whitespace/control characters")
    if value.startswith("-"):
        raise ValueError(f"ssh {field_name} cannot start with '-'")
    return value


def _clean_ssh_path(value: str, *, field_name: str, reject_leading_dash: bool = False) -> str:
    if not value or "\x00" in value or "\n" in value or "\r" in value:
        raise ValueError(f"ssh {field_name} cannot be empty or contain NUL/newlines")
    if reject_leading_dash and value.startswith("-"):
        raise ValueError(f"ssh {field_name} cannot start with '-'")
    return value


class SshHostConfig(BaseModel):
    """Explicit allowlisted SSH host entry declared in ``voidcode.toml``."""

    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)

    host: str = Field(min_length=1)
    user: str | None = Field(default=None, min_length=1)
    port: int | None = Field(default=None, ge=1, le=65535)
    identity_file: str | None = Field(default=None, min_length=1)
    known_hosts_file: str | None = Field(default=None, min_length=1)
    connect_timeout: int = Field(default=10, ge=1, le=120)
    default_cwd: str | None = Field(default=None, min_length=1)
    read_only: bool = False

    @field_validator("host")
    @classmethod
    def _validate_host(cls, value: str) -> str:
        return _clean_ssh_token(value, field_name="host")

    @field_validator("user")
    @classmethod
    def _validate_user(cls, value: str | None) -> str | None:
        return None if value is None else _clean_ssh_token(value, field_name="user")

    @field_validator("identity_file", "known_hosts_file", "default_cwd")
    @classmethod
    def _validate_path_field(cls, value: str | None, info: ValidationInfo) -> str | None:
        if value is None:
            return None
        return _clean_ssh_path(value, field_name=info.field_name or "path")

    @property
    def destination(self) -> str:
        return f"{self.user}@{self.host}" if self.user is not None else self.host


class SshPluginConfig(BaseModel):
    """Validated ``[plugins.ssh.config]`` settings."""

    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)

    ssh_binary: str = Field(default="ssh", min_length=1)
    default_timeout: int = Field(default=30, ge=1, le=300)
    control_persist: int = Field(default=60, ge=0, le=3600)
    hosts: dict[str, SshHostConfig] = Field(default_factory=dict)

    @field_validator("ssh_binary")
    @classmethod
    def _validate_ssh_binary(cls, value: str) -> str:
        return _clean_ssh_path(value, field_name="ssh_binary", reject_leading_dash=True)

    @field_validator("hosts")
    @classmethod
    def _validate_hosts(cls, value: dict[str, SshHostConfig]) -> dict[str, SshHostConfig]:
        for alias in value:
            if _ALIAS_PATTERN.fullmatch(alias) is None:
                raise ValueError(f"invalid ssh host alias {alias!r}: must start with ASCII alphanumeric and match [A-Za-z0-9._-] (max 64 chars)")
        return dict(sorted(value.items()))


def parse_ssh_config(raw: Mapping[str, object] | None) -> SshPluginConfig:
    """Strictly parse ``plugins.ssh.config`` while tolerating core-injected keys."""
    filtered = strict_plugin_config(raw, "ssh", allowed=tuple(SshPluginConfig.model_fields))
    return SshPluginConfig.model_validate(filtered)
