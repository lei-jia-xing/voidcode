"""Remote HTTP MCP authentication: strict env-ref template validation and runtime resolution."""

from __future__ import annotations

import os
import re
from collections.abc import Mapping

_ENV_VAR_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_HEADER_NAME_RE = re.compile(r"^[!#$%&'*+.^_`|~0-9A-Za-z-]+$")
_PLACEHOLDER_TOKEN_RE = re.compile(r"\$\{([^}]*)\}")


def _validate_env_name(name: str, *, field: str) -> None:
    if not _ENV_VAR_RE.fullmatch(name):
        raise ValueError(f"{field} must be a valid environment variable name ([A-Za-z_][A-Za-z0-9_]*)")


def _validate_header_template(name: str, template: str) -> None:
    if not _HEADER_NAME_RE.fullmatch(name):
        raise ValueError(f"invalid HTTP header name {name!r}")
    if "\0" in template or "\r" in template or "\n" in template:
        raise ValueError(f"header {name!r} template must not contain NUL or newline characters")
    for match in _PLACEHOLDER_TOKEN_RE.finditer(template):
        var_name = match.group(1)
        if not _ENV_VAR_RE.fullmatch(var_name):
            raise ValueError(f"header {name!r} contains invalid env var reference '${{{var_name}}}'")
    remainder = _PLACEHOLDER_TOKEN_RE.sub("", template)
    if "${" in remainder:
        raise ValueError(f"header {name!r} contains unclosed env var reference")


def validate_remote_http_auth(*, bearer_token_env: str | None, headers: Mapping[str, str]) -> None:
    """Validate remote-http auth config without reading process environment or leaking secrets."""
    if bearer_token_env is not None:
        _validate_env_name(bearer_token_env, field="bearer_token_env")
    seen_lower: set[str] = set()
    for name, template in headers.items():
        _validate_header_template(name, template)
        lowered = name.lower()
        if lowered in seen_lower:
            raise ValueError(f"duplicate HTTP header {name!r} (case-insensitive)")
        seen_lower.add(lowered)
        if bearer_token_env is not None and lowered == "authorization":
            raise ValueError("remote-http servers cannot specify both bearer_token_env and an Authorization header")


def resolve_remote_http_headers(
    *,
    server_name: str,
    bearer_token_env: str | None,
    headers: Mapping[str, str],
    environment: Mapping[str, str] | None = None,
) -> dict[str, str] | None:
    """Resolve ``bearer_token_env`` and ``${ENV_VAR}`` header templates strictly at connect time.

    Never echoes resolved header values in exceptions; missing or invalid env vars
    fail visibly before any transport connection is opened.
    """
    validate_remote_http_auth(bearer_token_env=bearer_token_env, headers=headers)
    env = os.environ if environment is None else environment
    resolved: dict[str, str] = {}
    if bearer_token_env is not None:
        token = env.get(bearer_token_env)
        if token is None or not token.strip():
            raise ValueError(f"MCP[{server_name}]: bearer_token_env {bearer_token_env!r} is missing or empty")
        if "\0" in token or "\r" in token or "\n" in token:
            raise ValueError(f"MCP[{server_name}]: bearer_token_env {bearer_token_env!r} contains control characters")
        resolved["Authorization"] = f"Bearer {token.strip()}"
    for name, template in headers.items():

        def _replace(match: re.Match[str], *, header_name: str = name) -> str:
            var_name = match.group(1)
            value = env.get(var_name)
            if value is None or not value.strip():
                raise ValueError(f"MCP[{server_name}]: header {header_name!r} env var {var_name!r} is missing or empty")
            if "\0" in value or "\r" in value or "\n" in value:
                raise ValueError(f"MCP[{server_name}]: header {header_name!r} env var {var_name!r} contains control characters")
            return value

        resolved[name] = _PLACEHOLDER_TOKEN_RE.sub(_replace, template)
    return resolved or None
