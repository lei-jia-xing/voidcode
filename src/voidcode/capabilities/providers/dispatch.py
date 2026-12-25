"""Registered provider entry points for the ``providers`` plugin.

The core selects one registered provider name and hands it a turn request.
This module owns the policy behind that name: which native adapter serves the
configured provider, with which endpoint and credential, the gateway's own
per-model wire routing, and the catalog cost of the reported usage.
"""

from __future__ import annotations

import time
from collections.abc import Callable, Iterator, Mapping
from contextlib import ExitStack
from dataclasses import dataclass
from pathlib import Path
from threading import Lock
from typing import ClassVar

from voidcode.sdk.provider import (
    ModelContextLimits,
    ModelLimitsProvider,
    ProviderConfigurationMode,
    ProviderExecutionError,
    ProviderStreamEvent,
    ProviderTurnRequest,
    ProviderTurnResult,
    StreamableTurnProvider,
    TurnProvider,
)

from .native.config import (
    AnthropicProviderConfig,
    CopilotProviderConfig,
    GoogleProviderConfig,
    OpenAICompatibleProviderConfig,
    OpenAIProviderConfig,
    ProviderConfigEntry,
    ProviderConfigs,
    ProviderEndpointConfig,
    openai_compatible_endpoint_config,
    parse_provider_configs_payload,
)
from .native.credentials import CredentialStore, OAuthCredential
from .native.file_store import FileCredentialStore
from .native.model_catalog import catalog_model_limits
from .native.naming import UnknownProviderIdError, canonical_provider_id
from .native.provider_config import copilot_provider_config, endpoint_provider_config, vendor_endpoint_config
from .pricing import price_event, price_result
from .registry import PROVIDER_TABLE, PROVIDER_TABLE_BY_ID
from .retry import DEFAULT_RETRY_POLICY, RetryPolicy

#: Provider names this plugin registers with the plugin host: every built-in
#: provider the shipped table declares. The configured name is the selection and
#: the core never learns which vendor policy answers it.
DECLARED_PROVIDER_NAMES: tuple[str, ...] = tuple(sorted(row.id for row in PROVIDER_TABLE))


def _entry_payload(provider_name: str, entry: Mapping[str, object]) -> dict[str, object]:
    """One configured provider entry in the vendor's own configuration shape."""
    payload = dict(entry)
    row = PROVIDER_TABLE_BY_ID.get(provider_name)
    if row is None or row.config_kind not in ("google", "copilot"):
        return payload
    credential = payload.pop("api_key", None)
    if "auth" in payload:
        if credential is not None:
            raise ValueError(f"provider '{provider_name}' must not combine api_key with explicit auth")
        return payload
    field = "api_key" if row.config_kind == "google" else "token"
    auth: dict[str, object] = {"method": field}
    if credential is not None:
        auth[field] = credential
    payload["auth"] = auth
    return payload


def _provider_entries(config: Mapping[str, object]) -> dict[str, Mapping[str, object]]:
    """Own provider names once without interpreting any vendor's payload."""
    raw = config.get("providers")
    if raw is not None and not isinstance(raw, Mapping):
        raise ValueError("providers config must be an object")
    entries: dict[str, Mapping[str, object]] = {}
    for raw_name, raw_entry in (raw or {}).items():
        if not isinstance(raw_name, str) or not raw_name.strip():
            raise ValueError("provider names must be non-empty strings")
        name = canonical_provider_id(raw_name)
        if name in entries:
            raise ValueError(f"duplicate provider id '{name}': provider ids are case-insensitive")
        if not isinstance(raw_entry, Mapping):
            raise ValueError(f"provider '{name}' config must be an object")
        entries[name] = raw_entry
    return entries


def native_provider_inputs(config: Mapping[str, object]) -> dict[str, object]:
    """The builtin factory owns only its registered native provider entries.

    Other provider plugins receive the original opaque configuration from
    the Core. Do not infer a native HTTP wire for a third-party entry.
    """
    return {**config, "providers": {name: entry for name, entry in _provider_entries(config).items() if name in PROVIDER_TABLE_BY_ID}}


def provider_configs(config: Mapping[str, object]) -> ProviderConfigs:
    """Build the typed native adapter configuration from explicitly supplied entries.

    This also supports explicit custom endpoint configuration used by native
    adapter utilities; the bundled plugin passes only its registered IDs.
    """
    payload: dict[str, object] = {}
    custom: dict[str, object] = {}
    for name, raw_entry in _provider_entries(config).items():
        entry = _entry_payload(name, raw_entry)
        if name in PROVIDER_TABLE_BY_ID:
            payload[name] = entry
        else:
            custom[name] = entry
    if custom:
        payload["custom"] = custom
    parsed = parse_provider_configs_payload(payload, source="providers config")
    return parsed if parsed is not None else ProviderConfigs()


def _entry_for(configs: ProviderConfigs, provider_name: str) -> ProviderConfigEntry | None:
    entry = configs.entry(provider_name)
    if entry is not None:
        return entry
    return configs.custom.get(canonical_provider_id(provider_name))


def _materialize(provider_name: str, configuration: ProviderConfigEntry | None) -> TurnProvider:
    """Build the adapter a configured provider id runs on.

    Mirrors the product's provider dispatch: the named gateways and first-party
    vendors keep their own endpoint resolution, every remaining built-in id runs
    on the wire its table row declares, and an unknown id is only reachable as a
    declared custom endpoint.
    """
    entry = configuration
    match provider_name:
        case "opencode-zen" if entry is None or isinstance(entry, ProviderEndpointConfig):
            from .native.opencode import OpenCodeZenModelProvider

            return OpenCodeZenModelProvider(config=entry).turn_provider()
        case "openai" if entry is None or isinstance(entry, OpenAIProviderConfig):
            from .native.openai_native import OpenAIChatCompletionsProvider

            return OpenAIChatCompletionsProvider(config=entry)
        case "google" | "google-vertex" if entry is None or isinstance(entry, GoogleProviderConfig):
            from .native.google_native import GoogleGenAIProvider

            return GoogleGenAIProvider(name=provider_name, config=entry)
        case "github-copilot" if entry is None or isinstance(entry, CopilotProviderConfig):
            from .native.oauth_copilot import COPILOT_CHAT_HEADERS
            from .native.openai_native import OpenAIChatCompletionsProvider

            return OpenAIChatCompletionsProvider(
                name=provider_name, config=copilot_provider_config(entry), extra_request_headers=dict(COPILOT_CHAT_HEADERS)
            )
        case "abliteration" if entry is None or isinstance(entry, ProviderEndpointConfig):
            # Responses-only gateway: the endpoint shape carries the selection,
            # and this named row pins it (a completions request would 404/400).
            from dataclasses import replace

            from .native.openai_native import OpenAIChatCompletionsProvider

            endpoint = replace(vendor_endpoint_config(entry, base_url=PROVIDER_TABLE_BY_ID["abliteration"].default_base_url), api="responses")
            return OpenAIChatCompletionsProvider(name=provider_name, config=endpoint)
        case "endpoint" if entry is None or isinstance(entry, ProviderEndpointConfig):
            from .native.openai_native import OpenAIChatCompletionsProvider

            return OpenAIChatCompletionsProvider(name=provider_name, config=endpoint_provider_config(entry))
        case "openrouter" if entry is None or isinstance(entry, ProviderEndpointConfig):
            from .native.openrouter import OpenRouterModelProvider

            return OpenRouterModelProvider(config=entry).turn_provider()
        case "opencode-go" if entry is None or isinstance(entry, OpenAICompatibleProviderConfig):
            from .native.opencode_go import OpenCodeGoModelProvider

            return OpenCodeGoModelProvider(config=entry).turn_provider()
        case "opencode-zen" | "openai" | "google" | "github-copilot" | "endpoint" | "openrouter" | "opencode-go" | "abliteration":
            raise ValueError(f"provider configuration has the wrong type for {provider_name!r}")
    row = PROVIDER_TABLE_BY_ID.get(provider_name)
    if row is not None:
        if row.config_kind == "anthropic" and (entry is None or isinstance(entry, AnthropicProviderConfig)):
            from .native.anthropic_native import AnthropicMessagesProvider

            return AnthropicMessagesProvider(name=provider_name, config=entry)
        if row.config_kind == "openai_compatible" and (entry is None or isinstance(entry, OpenAICompatibleProviderConfig)):
            from .native.openai_native import OpenAIChatCompletionsProvider

            return OpenAIChatCompletionsProvider(name=provider_name, config=openai_compatible_endpoint_config(provider_name, entry))
        raise ValueError(f"provider configuration has the wrong type for {provider_name!r}")
    if isinstance(entry, ProviderEndpointConfig):
        from .native.openai_native import OpenAIChatCompletionsProvider

        return OpenAIChatCompletionsProvider(name=provider_name, config=endpoint_provider_config(entry))
    raise UnknownProviderIdError(provider_name)


_REDACTED = "[redacted]"


def _redact_text(value: str, secrets: tuple[str, ...]) -> str:
    for secret in sorted(secrets, key=len, reverse=True):
        if secret:
            value = value.replace(secret, _REDACTED)
    return value


def _redact_value(value: object, secrets: tuple[str, ...]) -> object:
    if isinstance(value, str):
        return _redact_text(value, secrets)
    if isinstance(value, Mapping):
        return {_redact_text(str(key), secrets): _redact_value(item, secrets) for key, item in value.items()}
    if isinstance(value, list):
        return [_redact_value(item, secrets) for item in value]
    if isinstance(value, tuple):
        return tuple(_redact_value(item, secrets) for item in value)
    return value


def _is_auth_failure(exc: ProviderExecutionError) -> bool:
    if exc.kind == "missing_auth":
        return True
    details = exc.details
    if not isinstance(details, Mapping):
        return False
    for key in ("status_code", "status"):
        raw = details.get(key)
        if type(raw) is int and raw == 401:
            return True
    return False


def _redacted_execution_error(error: ProviderExecutionError, secrets: tuple[str, ...]) -> ProviderExecutionError:
    """The same provider error with every configured credential removed.

    The provider's own response text is preserved for diagnosis, but a gateway
    that echoes a key must not turn a recorded error into a credential leak.
    """
    if not secrets:
        return error
    error.message = _redact_text(error.message, secrets)
    if error.details is not None:
        redacted = _redact_value(error.details, secrets)
        if isinstance(redacted, dict):
            error.details = redacted
    return error


#: Refresh margin before token expiry (kept in sync with ``oauth_flows.REFRESH_MARGIN_MS``).
_OAUTH_REFRESH_MARGIN_MS = 5 * 60 * 1000


@dataclass(slots=True)
class _OAuthProviderTrack:
    expires: int | float
    explicit_base_url: bool = False


def _extract_raw_access_token(provider_name: str, entry: Mapping[str, object]) -> str | None:
    row = PROVIDER_TABLE_BY_ID.get(provider_name)
    if row is not None and row.config_kind in ("google", "copilot"):
        auth = entry.get("auth")
        field = "access_token" if row.config_kind == "google" else "token"
        key = auth.get(field) if isinstance(auth, Mapping) else None
    else:
        key = entry.get("api_key")
    return key if isinstance(key, str) and key else None


def _apply_refreshed_oauth_token(
    provider_name: str,
    entry: Mapping[str, object],
    credential: OAuthCredential,
    *,
    explicit_base_url: bool,
) -> dict[str, object]:
    """Update one raw provider config dict with a newly refreshed OAuth access token."""
    updated = dict(entry)
    row = PROVIDER_TABLE_BY_ID.get(provider_name)
    if row is not None and row.config_kind == "google":
        updated["api_key"] = None
        updated["auth"] = {"method": "oauth", "access_token": credential.access}
        return updated
    if row is not None and row.config_kind == "copilot":
        updated["api_key"] = None
        updated["auth"] = {"method": "oauth", "token": credential.access}
        if not explicit_base_url:
            from .native.oauth_copilot import copilot_base_url

            enterprise_raw = credential.extra.get("enterpriseUrl")
            derived = copilot_base_url(credential.access, enterprise_raw if isinstance(enterprise_raw, str) else None)
            updated["base_url"] = derived
        return updated
    updated["api_key"] = credential.access
    return updated


class OAuthSessionRefresher:
    """Thread-safe mid-session OAuth token refresher shared across a generation's providers."""

    def __init__(
        self,
        *,
        store: CredentialStore,
        tracks: Mapping[str, _OAuthProviderTrack],
        raw_providers: Mapping[str, Mapping[str, object]],
        initial_configs: ProviderConfigs,
        clock_ms: Callable[[], int] | None = None,
    ) -> None:
        self._store = store
        self._tracks: dict[str, _OAuthProviderTrack] = {
            canonical_provider_id(name): _OAuthProviderTrack(expires=meta.expires, explicit_base_url=meta.explicit_base_url)
            for name, meta in tracks.items()
        }
        self._raw_providers: dict[str, dict[str, object]] = {canonical_provider_id(name): dict(val) for name, val in raw_providers.items()}
        self._configs = initial_configs
        self._known_secrets: set[str] = set(initial_configs.credential_values())
        self._clock_ms = clock_ms if clock_ms is not None else (lambda: int(time.time() * 1000))
        self._lock = Lock()

    def tracks(self, provider_name: str) -> bool:
        return canonical_provider_id(provider_name) in self._tracks

    @property
    def configs(self) -> ProviderConfigs:
        with self._lock:
            return self._configs

    def secret_values(self) -> tuple[str, ...]:
        with self._lock:
            return tuple(self._known_secrets)

    def current_access(self, provider_name: str) -> str | None:
        canonical = canonical_provider_id(provider_name)
        with self._lock:
            raw = self._raw_providers.get(canonical)
            return None if raw is None else _extract_raw_access_token(canonical, raw)

    def refresh_if_needed(
        self,
        provider_name: str,
        *,
        force: bool = False,
        stale_access: str | None = None,
    ) -> tuple[ProviderConfigs, bool]:
        """Refresh ``provider_name`` when nearing expiry or forced after 401.

        Returns ``(latest_configs, rotated)`` where ``rotated`` is ``True`` only
        when the active access token actually changed and cached adapters must be
        rebuilt. Raises ``ProviderExecutionError(kind="missing_auth")`` if the
        OAuth refresh request itself fails.
        """
        canonical = canonical_provider_id(provider_name)
        track = self._tracks.get(canonical)
        if track is None:
            return self.configs, False
        now_ms = self._clock_ms()
        if not force and now_ms + _OAUTH_REFRESH_MARGIN_MS < track.expires:
            return self.configs, False

        with self._lock:
            track = self._tracks.get(canonical)
            if track is None:
                return self._configs, False
            now_ms = self._clock_ms()
            if not force and now_ms + _OAUTH_REFRESH_MARGIN_MS < track.expires:
                return self._configs, False
            raw_entry = self._raw_providers.get(canonical)
            if raw_entry is None:
                return self._configs, False
            before_access = stale_access if stale_access is not None else _extract_raw_access_token(canonical, raw_entry)
            try:
                from .native.oauth_flows import refresh_credential

                refreshed = refresh_credential(
                    self._store,
                    canonical,
                    now_ms=now_ms,
                    force=force,
                    stale_access=before_access if force else None,
                )
            except Exception as exc:
                raise _redacted_execution_error(
                    ProviderExecutionError(
                        kind="missing_auth",
                        provider_name=canonical,
                        model_name="",
                        message=f"mid-session OAuth refresh failed for '{canonical}': {exc}. Run `voidcode auth login {canonical}` to sign in again.",
                        retryable=False,
                    ),
                    tuple(self._known_secrets),
                ) from None
            if not isinstance(refreshed, OAuthCredential):
                return self._configs, False
            track.expires = refreshed.expires
            if refreshed.access == before_access:
                return self._configs, False
            self._known_secrets.add(refreshed.access)
            updated_entry = _apply_refreshed_oauth_token(
                canonical,
                raw_entry,
                refreshed,
                explicit_base_url=track.explicit_base_url,
            )
            self._raw_providers[canonical] = updated_entry
            self._configs = provider_configs({"providers": self._raw_providers})
            self._known_secrets.update(self._configs.credential_values())
            return self._configs, True


def _build_oauth_refresher(
    config: Mapping[str, object],
    initial_configs: ProviderConfigs,
) -> OAuthSessionRefresher | None:
    raw_oauth = config.get("oauth_refresh")
    if not isinstance(raw_oauth, Mapping):
        return None
    raw_path = raw_oauth.get("auth_store_path")
    raw_tracks = raw_oauth.get("providers")
    if not isinstance(raw_path, str) or not raw_path or not isinstance(raw_tracks, Mapping) or not raw_tracks:
        return None
    raw_providers_obj = config.get("providers")
    if not isinstance(raw_providers_obj, Mapping):
        return None
    raw_providers: dict[str, Mapping[str, object]] = {
        str(k): v for k, v in raw_providers_obj.items() if isinstance(k, str) and isinstance(v, Mapping)
    }
    tracks: dict[str, _OAuthProviderTrack] = {}
    for raw_name, meta in raw_tracks.items():
        if not isinstance(raw_name, str) or not isinstance(meta, Mapping):
            continue
        expires = meta.get("expires")
        if isinstance(expires, bool) or not isinstance(expires, (int, float)):
            continue
        tracks[canonical_provider_id(raw_name)] = _OAuthProviderTrack(
            expires=expires,
            explicit_base_url=bool(meta.get("explicit_base_url", False)),
        )
    if not tracks:
        return None
    return OAuthSessionRefresher(
        store=FileCredentialStore(Path(raw_path)),
        tracks=tracks,
        raw_providers=raw_providers,
        initial_configs=initial_configs,
    )


class RegisteredProvider:
    """One provider name the core can select; requests route by their own provider id."""

    configuration_mode: ClassVar[ProviderConfigurationMode] = "workspace"

    def __init__(
        self,
        name: str,
        configs: ProviderConfigs,
        *,
        oauth_refresher: OAuthSessionRefresher | None = None,
    ) -> None:
        self._name = name
        self._configs = configs
        self._oauth = oauth_refresher
        self._providers: dict[str, TurnProvider] = {}
        self._lock = Lock()

    @property
    def name(self) -> str:
        return self._name

    def retry_policy_for(self, provider_name: str) -> RetryPolicy:
        """Resolve per-provider retry overrides onto the default policy."""
        canonical = canonical_provider_id(provider_name) if isinstance(provider_name, str) and provider_name.strip() else ""
        entry = _entry_for(self._current_configs(), canonical) if canonical else None
        cfg = None if entry is None else entry.retry
        if cfg is None:
            return DEFAULT_RETRY_POLICY
        return RetryPolicy(
            max_attempts=DEFAULT_RETRY_POLICY.max_attempts if cfg.max_attempts is None else cfg.max_attempts,
            backoff_base_seconds=(DEFAULT_RETRY_POLICY.backoff_base_seconds if cfg.backoff_base_seconds is None else cfg.backoff_base_seconds),
            backoff_cap_seconds=DEFAULT_RETRY_POLICY.backoff_cap_seconds if cfg.backoff_cap_seconds is None else cfg.backoff_cap_seconds,
            max_retry_after_seconds=(
                DEFAULT_RETRY_POLICY.max_retry_after_seconds if cfg.max_retry_after_seconds is None else cfg.max_retry_after_seconds
            ),
        )

    def _current_configs(self) -> ProviderConfigs:
        return self._oauth.configs if self._oauth is not None else self._configs

    def _secrets(self) -> tuple[str, ...]:
        if self._oauth is not None:
            return self._oauth.secret_values()
        return self._configs.credential_values()

    def _evict_provider(self, canonical: str) -> None:
        with self._lock:
            stale = self._providers.pop(canonical, None)
        if stale is not None:
            closer = getattr(stale, "close", None)
            if callable(closer):
                closer()

    def _sync_oauth(self, canonical: str, *, force: bool = False, stale_access: str | None = None) -> bool:
        if self._oauth is None or not self._oauth.tracks(canonical):
            return False
        configs, rotated = self._oauth.refresh_if_needed(canonical, force=force, stale_access=stale_access)
        self._configs = configs
        if rotated:
            self._evict_provider(canonical)
        return rotated

    def _provider_for(self, provider_name: str) -> TurnProvider:
        canonical = canonical_provider_id(provider_name)
        configs = self._current_configs()
        with self._lock:
            if configs is not self._configs:
                stale = self._providers.pop(canonical, None)
                self._configs = configs
                if stale is not None:
                    closer = getattr(stale, "close", None)
                    if callable(closer):
                        closer()
            provider = self._providers.get(canonical)
            if provider is None:
                try:
                    provider = _materialize(canonical, _entry_for(self._configs, canonical))
                except UnknownProviderIdError as exc:
                    raise ProviderExecutionError(
                        kind="not_configured",
                        provider_name=canonical,
                        model_name="",
                        message=str(exc),
                    ) from None
                self._providers[canonical] = provider
            return provider

    def _selected(self, request: ProviderTurnRequest) -> TurnProvider:
        provider_name = request.provider_name
        if not isinstance(provider_name, str) or not provider_name.strip():
            raise ProviderExecutionError(
                kind="not_configured",
                provider_name="unknown",
                model_name=request.model_name or "",
                message="request.provider_name is required; no silent fallback allowed",
            )
        return self._provider_for(provider_name)

    def list_models(self) -> tuple[str, ...] | None:
        if _entry_for(self._current_configs(), self._name) is None:
            return None
        from .native.openai_native import OpenAIChatCompletionsProvider

        provider = self._provider_for(self._name)
        return provider.list_models() if isinstance(provider, OpenAIChatCompletionsProvider) else None

    def model_limits(self, model_name: str) -> ModelContextLimits | None:
        """Advertised limits for one model of this registered provider; ``None`` when unknown.

        Limits are advisory input to projection sizing: an unusable provider or a
        failing probe degrades to unknown rather than breaking dispatch assembly.
        """
        if not isinstance(model_name, str) or not model_name.strip():
            return None
        canonical = canonical_provider_id(self._name)
        with self._lock:
            materialized = self._providers.get(canonical)
        if materialized is not None:
            if not isinstance(materialized, ModelLimitsProvider):
                return None
            try:
                limits = materialized.model_limits(model_name)
            except Exception:
                return None
            return limits if isinstance(limits, ModelContextLimits) or limits is None else None
        entry = _entry_for(self._current_configs(), canonical)
        if canonical not in PROVIDER_TABLE_BY_ID and entry is None:
            return None
        raw_map = getattr(entry, "model_map", None)
        resolved = raw_map.get(model_name) if isinstance(raw_map, Mapping) else None
        target_model = resolved if isinstance(resolved, str) and resolved else model_name
        return catalog_model_limits(canonical, target_model)

    def propose_turn(self, request: ProviderTurnRequest) -> ProviderTurnResult:
        raw_provider = request.provider_name
        canonical = canonical_provider_id(raw_provider) if isinstance(raw_provider, str) and raw_provider.strip() else None
        try:
            if canonical is not None:
                self._sync_oauth(canonical)
            used_access = self._oauth.current_access(canonical) if (canonical is not None and self._oauth is not None) else None
            try:
                return price_result(request, self._selected(request).propose_turn(request))
            except ProviderExecutionError as exc:
                if _is_auth_failure(exc) and canonical is not None and self._sync_oauth(canonical, force=True, stale_access=used_access):
                    return price_result(request, self._selected(request).propose_turn(request))
                raise
        except ProviderExecutionError as exc:
            raise _redacted_execution_error(exc, self._secrets()) from None

    def stream_turn(self, request: ProviderTurnRequest) -> Iterator[ProviderStreamEvent]:
        raw_provider = request.provider_name
        canonical = canonical_provider_id(raw_provider) if isinstance(raw_provider, str) and raw_provider.strip() else None
        try:
            if canonical is not None:
                self._sync_oauth(canonical)
            for attempt in range(2):
                used_access = self._oauth.current_access(canonical) if (canonical is not None and self._oauth is not None) else None
                provider = self._selected(request)
                if not isinstance(provider, StreamableTurnProvider):
                    raise ProviderExecutionError(
                        kind="unsupported_feature",
                        provider_name=request.provider_name or self._name,
                        model_name=request.model_name or "",
                        message=f"provider '{request.provider_name or self._name}' does not support streaming",
                        retryable=False,
                    )
                yielded_any = False
                try:
                    for event in provider.stream_turn(request):
                        yielded_any = True
                        yield price_event(request, event)
                    return
                except ProviderExecutionError as exc:
                    if (
                        attempt == 0
                        and not yielded_any
                        and _is_auth_failure(exc)
                        and canonical is not None
                        and self._sync_oauth(canonical, force=True, stale_access=used_access)
                    ):
                        continue
                    raise
        except ProviderExecutionError as exc:
            raise _redacted_execution_error(exc, self._secrets()) from None

    def close(self) -> None:
        with self._lock:
            providers = tuple(self._providers.values())
            self._providers.clear()
        with ExitStack() as stack:
            for provider in providers:
                closer = getattr(provider, "close", None)
                if callable(closer):
                    stack.callback(closer)


def build_registered_providers(config: Mapping[str, object]) -> tuple[RegisteredProvider, ...]:
    """One registered entry point per declared provider name."""
    configs = provider_configs(config)
    refresher = _build_oauth_refresher(config, configs)
    return tuple(RegisteredProvider(name, configs, oauth_refresher=refresher) for name in DECLARED_PROVIDER_NAMES)
