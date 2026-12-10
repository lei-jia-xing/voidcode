"""Stored provider credentials: the login store behind ``voidcode auth``.

One machine-global file, ``<state-root>/auth.json`` (mode 0600, beside the
per-workspace state directories), holding at most one credential per
provider id — the pi-style single login shared by every workspace, shaped
like pi's ``auth.json``::

    {"anthropic": {"type": "api_key", "key": "sk-..."},
     "google": {"type": "oauth", "access": "...", "refresh": "...", "expires": 0}}

Writes are serialized per store instance and cross-process through a lock
file, and every mutation is a read-modify-write under that lock
(``modify``), so a future OAuth refresh cannot double-spend a rotated
refresh token. ``modify`` returning ``None`` leaves the entry unchanged;
``delete`` is the only removal path. The core never sees this module: the
product layer resolves stored credentials into the recorded snapshot at
admission, exactly like environment credentials.
"""

from __future__ import annotations

import json
import math
import os
import re
import threading
import uuid
from collections.abc import Callable, Generator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal

from ._paths import state_root
from .sdk.json_values import own_json_object

try:
    import fcntl
except ImportError:  # pragma: no cover - non-POSIX platforms fall back to the thread lock
    fcntl = None  # type: ignore[assignment]

AUTH_FILENAME = "auth.json"
_LOCK_FILENAME = "auth.json.lock"
_MAX_STORE_BYTES = 1024 * 1024
_PROVIDER_ID = re.compile(r"^[a-z][a-z0-9_-]*$")


def auth_path() -> Path:
    """The machine-global auth store, shared across workspaces (``--state-dir`` does not move it)."""
    return state_root() / AUTH_FILENAME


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


def _parse_credential(provider_id: str, raw: object) -> Credential:
    if not isinstance(raw, dict):
        raise AuthStoreError(f"auth store entry {provider_id!r} must be an object")
    kind = raw.get("type")
    if kind == "api_key":
        unknown = set(raw) - {"type", "key", "env"}
        if unknown:
            raise AuthStoreError(f"auth store entry {provider_id!r} has unsupported fields: {sorted(unknown)}")
        env_raw = raw.get("env", {})
        if not isinstance(env_raw, dict) or any(not isinstance(v, str) for v in env_raw.values()):
            raise AuthStoreError(f"auth store entry {provider_id!r} 'env' must map names to strings")
        return ApiKeyCredential(key=raw.get("key"), env=dict(env_raw))
    if kind == "oauth":
        access = raw.get("access")
        refresh = raw.get("refresh")
        expires = raw.get("expires")
        if not isinstance(access, str) or not access:
            raise AuthStoreError(f"auth store entry {provider_id!r} oauth 'access' must be a non-empty string")
        if not isinstance(refresh, str):
            raise AuthStoreError(f"auth store entry {provider_id!r} oauth 'refresh' must be a string")
        if isinstance(expires, bool) or not isinstance(expires, (int, float)):
            raise AuthStoreError(f"auth store entry {provider_id!r} oauth 'expires' must be a number")
        extra = {name: value for name, value in raw.items() if name not in {"type", "access", "refresh", "expires"}}
        return OAuthCredential(access=access, refresh=refresh, expires=expires, extra=extra)
    raise AuthStoreError(f"auth store entry {provider_id!r} has unknown credential type {kind!r}")


def _credential_payload(credential: Credential) -> dict[str, object]:
    if isinstance(credential, ApiKeyCredential):
        payload: dict[str, object] = {"type": "api_key"}
        if credential.key is not None:
            payload["key"] = credential.key
        if credential.env:
            payload["env"] = dict(credential.env)
        return payload
    return {
        "type": "oauth",
        "access": credential.access,
        "refresh": credential.refresh,
        "expires": credential.expires,
        **own_json_object(credential.extra),
    }


class AuthStore:
    """File-backed credential store with serialized read-modify-write."""

    def __init__(self, path: Path) -> None:
        self._path = path
        self._thread_lock = threading.RLock()

    @property
    def path(self) -> Path:
        return self._path

    @contextmanager
    def _locked(self) -> Generator[None]:
        fcntl_module = fcntl
        with self._thread_lock:
            lock_descriptor: int | None = None
            try:
                if fcntl_module is not None:
                    self._path.parent.mkdir(parents=True, exist_ok=True)
                    lock_descriptor = os.open(self._path.parent / _LOCK_FILENAME, os.O_CREAT | os.O_RDWR, 0o600)
                    fcntl_module.flock(lock_descriptor, fcntl_module.LOCK_EX)
                yield
            finally:
                if lock_descriptor is not None and fcntl_module is not None:
                    try:
                        fcntl_module.flock(lock_descriptor, fcntl_module.LOCK_UN)
                    finally:
                        os.close(lock_descriptor)

    def _load(self) -> dict[str, Credential]:
        if not self._path.exists():
            return {}
        if self._path.stat().st_size > _MAX_STORE_BYTES:
            raise AuthStoreError(f"auth store {self._path} is too large")
        try:
            text = self._path.read_bytes().decode("utf-8-sig")
        except UnicodeDecodeError as exc:
            raise AuthStoreError(f"auth store {self._path} is not valid UTF-8: {exc}") from exc
        try:
            raw = json.loads(text)
        except json.JSONDecodeError as exc:
            raise AuthStoreError(f"auth store {self._path} is not valid JSON: {exc}") from exc
        if not isinstance(raw, dict):
            raise AuthStoreError(f"auth store {self._path} must hold a JSON object")
        credentials: dict[str, Credential] = {}
        for provider_id, entry in raw.items():
            canonical = canonical_provider_id(provider_id)
            if canonical in credentials:
                raise AuthStoreError(f"auth store {self._path} duplicates provider {canonical!r}")
            credentials[canonical] = _parse_credential(canonical, entry)
        return credentials

    def _save(self, credentials: Mapping[str, Credential]) -> None:
        directory = self._path.parent
        directory.mkdir(parents=True, exist_ok=True)
        os.chmod(directory, 0o700)
        payload = {provider_id: _credential_payload(credentials[provider_id]) for provider_id in sorted(credentials)}
        text = json.dumps(payload, ensure_ascii=False, sort_keys=True) + "\n"
        temporary = directory / f".auth.{os.getpid()}.{uuid.uuid4().hex}.tmp"
        descriptor = os.open(temporary, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        try:
            with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
                stream.write(text)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, self._path)
        finally:
            temporary.unlink(missing_ok=True)

    def read_all(self) -> dict[str, Credential]:
        with self._locked():
            return self._load()

    def read(self, provider_id: str) -> Credential | None:
        return self.read_all().get(canonical_provider_id(provider_id))

    def list(self) -> tuple[CredentialInfo, ...]:
        """Stored credential metadata, without exposing secret values."""
        return tuple(
            CredentialInfo(provider_id=provider_id, type=credential_type(credential)) for provider_id, credential in sorted(self.read_all().items())
        )

    def modify(
        self,
        provider_id: str,
        fn: Callable[[Credential | None], Credential | None],
    ) -> Credential | None:
        """Serialized read-modify-write; ``fn`` returning ``None`` leaves the entry unchanged."""
        canonical = canonical_provider_id(provider_id)
        with self._locked():
            credentials = self._load()
            current = credentials.get(canonical)
            result = fn(current)
            if result is not None:
                credentials[canonical] = result
                self._save(credentials)
                return result
            return current

    def put(self, provider_id: str, credential: Credential) -> Credential:
        """Store ``credential`` for one provider, replacing any previous entry."""
        stored = self.modify(provider_id, lambda _current: credential)
        assert stored is not None  # modify returns the credential fn produced
        return stored

    def delete(self, provider_id: str) -> bool:
        """Remove one stored credential; ``False`` when nothing was stored."""
        canonical = canonical_provider_id(provider_id)
        with self._locked():
            credentials = self._load()
            if canonical not in credentials:
                return False
            del credentials[canonical]
            self._save(credentials)
            return True


__all__ = [
    "AUTH_FILENAME",
    "ApiKeyCredential",
    "AuthStore",
    "AuthStoreError",
    "Credential",
    "CredentialInfo",
    "CredentialType",
    "OAuthCredential",
    "auth_path",
    "canonical_provider_id",
    "credential_type",
]
