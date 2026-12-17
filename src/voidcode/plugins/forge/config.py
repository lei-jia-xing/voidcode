"""Repository selection and credential-free configuration for forge readers."""

from __future__ import annotations

import os
import re
import subprocess
from pathlib import Path
from typing import Literal, Self
from urllib.parse import urlsplit

import httpx
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from voidcode.sdk.resources import ResourceDependencyUnavailable

type ForgeProvider = Literal["github", "gitlab"]


def _slug(value: str) -> str:
    segments = value.split("/")
    if len(segments) < 2 or any(not re.fullmatch(r"[A-Za-z0-9_.-]+", segment) or segment in (".", "..") for segment in segments):
        raise ValueError("forge requires a repository slug such as owner/repo")
    return value


class ForgeConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True, hide_input_in_errors=True)

    provider: ForgeProvider = "github"
    repo: str | None = None
    api_base_url: str | None = None
    token_env: str | None = Field(default=None, pattern=r"^[A-Za-z_][A-Za-z0-9_]*$")
    backend: Literal["auto", "http", "cli"] = "auto"
    timeout_seconds: float = Field(default=20.0, gt=0.0, le=120.0)

    @field_validator("api_base_url")
    @classmethod
    def _validate_base(cls, value: str | None) -> str | None:
        if value is None:
            return None
        try:
            url = httpx.URL(value)
        except httpx.InvalidURL:
            raise ValueError("invalid forge API URL") from None
        local = url.scheme == "http" and url.host in {"localhost", "127.0.0.1", "::1"}
        if not url.host or (url.scheme != "https" and not local) or url.userinfo or url.query or url.fragment:
            raise ValueError("forge requires an HTTPS API base without credentials, query or fragment. HTTP is allowed only on loopback.")
        return str(url).rstrip("/")

    @model_validator(mode="after")
    def _validate_options(self) -> Self:
        if self.repo is not None:
            self.validate_slug(self.repo)
        if self.backend == "cli" and (self.provider != "github" or self.api_base_url is not None):
            raise ValueError("backend='cli' requires github.com. Use backend='http' for other hosts.")
        return self

    def validate_slug(self, value: str) -> str:
        if self.provider == "github" and value.count("/") != 1:
            raise ValueError("GitHub requires an owner/repo slug")
        return _slug(value)


def parse_remote_repo_slug(remote_url: str, cfg: ForgeConfig) -> str:
    """Only infer a repository from its own forge. Never echo credentials in origin URLs."""
    text = remote_url.strip()
    if text.startswith(("http://", "https://", "ssh://")):
        try:
            remote = urlsplit(text)
            host, path = remote.hostname, remote.path
        except ValueError:
            raise ValueError("invalid git origin. Set plugins.forge.config.repo explicitly.") from None
    elif match := re.fullmatch(r"(?:[^@/:]+@)?([\w.-]+):(.+)", text):
        host, path = match.groups()
    else:
        raise ValueError("set plugins.forge.config.repo or configure an HTTPS/SSH git origin")
    if cfg.api_base_url is not None:
        allowed = {httpx.URL(cfg.api_base_url).host}
    else:
        allowed = {"github.com", "ssh.github.com"} if cfg.provider == "github" else {"gitlab.com", "altssh.gitlab.com"}
    if not host or host.lower().rstrip(".") not in allowed:
        raise ValueError("git origin does not match the forge API host. Check provider and api_base_url or set repo explicitly.")
    return cfg.validate_slug(path.strip("/").removesuffix(".git"))


def resolve_repo_slug(workspace: Path, cfg: ForgeConfig) -> str:
    if cfg.repo is not None:
        return cfg.repo
    try:
        proc = subprocess.run(
            ["git", "-C", str(workspace), "remote", "get-url", "origin"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            timeout=cfg.timeout_seconds,
            check=False,
        )
    except FileNotFoundError:
        raise ResourceDependencyUnavailable("forge needs git to find origin. Set plugins.forge.config.repo or install git.") from None
    except subprocess.TimeoutExpired:
        raise TimeoutError("timed out reading git origin") from None
    if proc.returncode:
        raise ValueError("set plugins.forge.config.repo or configure git remote origin")
    return parse_remote_repo_slug(proc.stdout.decode("utf-8", errors="replace"), cfg)


def resolve_token(cfg: ForgeConfig) -> tuple[str, str] | None:
    """Custom API endpoints only receive credentials explicitly selected for them."""
    names = ("GH_TOKEN", "GITHUB_TOKEN") if cfg.provider == "github" else ("GITLAB_TOKEN", "CI_JOB_TOKEN")
    if cfg.token_env is not None:
        names = (cfg.token_env,)
    elif cfg.api_base_url is not None:
        return None
    for name in names:
        token = os.environ.get(name, "").strip()
        if token:
            if not token.isascii() or not token.isprintable() or " " in token:
                raise PermissionError("invalid forge token in the environment")
            return name, token
    if cfg.token_env is not None:
        raise PermissionError(f"set the configured forge token variable {cfg.token_env}")
    return None
