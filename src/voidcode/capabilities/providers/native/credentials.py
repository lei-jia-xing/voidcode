"""Stored provider credential types and validation.

Pure domain data: the machine-global file store that persists these types
lives in the product layer (``voidcode.auth_store``); capabilities depend
only on this module and the SDK.
"""

from __future__ import annotations

import math
import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Literal, Protocol

from voidcode.sdk.json_values import own_json_object

_PROVIDER_ID = re.compile(r"^[a-z][a-z0-9_-]*$")


class AuthStoreError(ValueError):
    """The stored credential file exists but is not a valid credential store."""


@dataclass(frozen=True, slots=True)
class ApiKeyCredential:
    """A stored API key, optionally carrying provider-scoped env values."""

    key: str | None = field(default=None, repr=False)
    env: Mapping[str, str] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if self.key is not None and not isinstance(self.key, str):
            raise AuthStoreError("api_key credential 'key' must be a string")
        for name, value in self.env.items():
            if not isinstance(name, str) or not name or not isinstance(value, str):
                raise AuthStoreError("api_key credential 'env' must map non-empty names to strings")
        object.__setattr__(self, "env", dict(self.env))


@dataclass(frozen=True, slots=True)
class OAuthCredential:
    """A stored OAuth token set. ``extra`` preserves provider-specific fields."""

    access: str = field(repr=False)
    refresh: str = field(repr=False)
    expires: int | float = 0
    extra: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not isinstance(self.access, str) or not self.access:
            raise AuthStoreError("oauth credential 'access' must be a non-empty string")
        if not isinstance(self.refresh, str):
            raise AuthStoreError("oauth credential 'refresh' must be a string")
        if isinstance(self.expires, bool) or not isinstance(self.expires, (int, float)):
            raise AuthStoreError("oauth credential 'expires' must be a number")
        if isinstance(self.expires, float) and not math.isfinite(self.expires):
            raise AuthStoreError("oauth credential 'expires' must be finite")
        object.__setattr__(self, "extra", own_json_object(self.extra))


type Credential = ApiKeyCredential | OAuthCredential
type CredentialType = Literal["api_key", "oauth"]


@dataclass(frozen=True, slots=True)
class CredentialInfo:
    """Non-secret credential metadata for status enumeration."""

    provider_id: str
    type: CredentialType


def credential_type(credential: Credential) -> CredentialType:
    return "api_key" if isinstance(credential, ApiKeyCredential) else "oauth"


def canonical_provider_id(provider_id: str) -> str:
    """The stored provider id: trimmed, lowercase, pattern-checked."""
    canonical = provider_id.strip().lower()
    if _PROVIDER_ID.fullmatch(canonical) is None:
        raise AuthStoreError(f"invalid provider id {provider_id!r}: expected [a-z][a-z0-9_-]*")
    return canonical


class CredentialStore(Protocol):
    """The store surface OAuth refresh needs; the product ``AuthStore`` implements it."""

    def read(self, provider_id: str) -> Credential | None: ...

    def modify(
        self,
        provider_id: str,
        fn: Callable[[Credential | None], Credential | None],
    ) -> Credential | None: ...
