"""Provider-config payload validation into resolved ``ProviderConfigs``.

The per-shape config types validate their own fields; this module owns the
cross-field auth rules whose errors carry config-file field paths, and the
canonical-id handling for custom provider names.
"""

from __future__ import annotations

from collections.abc import Mapping

from pydantic import ValidationError

from voidcode.sdk.json_values import json_wire_object

from ._config_payloads import (
    PROVIDER_WIRES,
    CopilotProviderConfig,
    GoogleProviderConfig,
    OpenAIProviderConfig,
    ProviderConfigEntry,
    ProviderConfigs,
    ProviderConfigsPayload,
    ProviderEndpointConfig,
    _canonicalize_provider_config_payload_keys,
    _nested_config_field,
)
from .naming import BUILTIN_PROVIDER_IDS, canonical_provider_id


def _extend_config_field_path(field_path: str, loc: tuple[object, ...]) -> str:
    for item in loc:
        field_path += f"[{item}]" if isinstance(item, int) else f".{item}"
    return field_path


def _format_provider_payload_validation_error(
    *,
    field_path: str,
    error: Mapping[str, object],
) -> str:
    raw_loc = error.get("loc", ())
    loc = tuple(raw_loc) if isinstance(raw_loc, (list, tuple)) else ()
    error_type = error.get("type", "")
    target = _extend_config_field_path(field_path, loc)
    if error_type in {"model_type", "dict_type"}:
        return f"{target} must be an object when provided"
    if error_type == "extra_forbidden":
        return f"{target} is not supported"
    return f"{target} {error['msg']}"


def _check_google_auth(config: GoogleProviderConfig, field_path: str) -> None:
    auth = config.auth
    if auth is None:
        return
    method = auth.method
    auth_path = _nested_config_field(field_path, "auth")
    credentials = {"api_key": auth.api_key, "access_token": auth.access_token, "service_account_json_path": auth.service_account_json_path}
    required_field = {"api_key": "api_key", "oauth": "access_token", "service_account": "service_account_json_path"}[method]
    if credentials[required_field] is None:
        raise ValueError(f"{_nested_config_field(auth_path, required_field)} must be provided when method is {method}")
    for name, value in credentials.items():
        if name != required_field and value is not None:
            raise ValueError(f"{_nested_config_field(auth_path, name)} must not be set when method is {method}")


def _check_copilot_auth(config: CopilotProviderConfig, field_path: str) -> None:
    if config.auth is not None and config.auth.token is None:
        raise ValueError(f"{_nested_config_field(field_path, 'auth')} requires token")


def _check_responses_options(
    config: OpenAIProviderConfig | ProviderEndpointConfig,
    field_path: str,
    *,
    effective_api: str | None = None,
) -> None:
    api = config.api if effective_api is None else effective_api
    if api == "responses":
        return
    if not config.store:
        raise ValueError(f"{_nested_config_field(field_path, 'store')} requires api = 'responses'")
    if config.stream_only:
        raise ValueError(f"{_nested_config_field(field_path, 'stream_only')} requires api = 'responses'")


def _resolve_custom_providers(
    payload: dict[str, ProviderEndpointConfig],
    *,
    field_path: str,
) -> dict[str, ProviderEndpointConfig]:
    resolved: dict[str, ProviderEndpointConfig] = {}
    spelled: dict[str, str] = {}
    for raw_provider_name, provider_config in payload.items():
        if not raw_provider_name:
            raise ValueError(f"{field_path} keys must be non-empty strings")
        if "/" in raw_provider_name:
            raise ValueError(f"{_nested_config_field(field_path, raw_provider_name)} must not contain '/'")
        # A custom provider id is a provider id: it is trimmed, canonicalised to
        # lowercase, and may not shadow a built-in provider.
        normalized_provider_name = canonical_provider_id(raw_provider_name)
        if not normalized_provider_name:
            raise ValueError(f"{field_path} keys must be non-empty strings")
        if normalized_provider_name in BUILTIN_PROVIDER_IDS:
            raise ValueError(
                f"{_nested_config_field(field_path, raw_provider_name)} "
                "must not collide with built-in provider names "
                f"(conflicts with '{normalized_provider_name}')"
            )
        previous = spelled.get(normalized_provider_name)
        if previous is not None and previous != raw_provider_name:
            raise ValueError(
                f"{_nested_config_field(field_path, raw_provider_name)} duplicates "
                f"{_nested_config_field(field_path, previous)}: provider ids are case-insensitive"
            )
        spelled[normalized_provider_name] = raw_provider_name
        _check_responses_options(provider_config, _nested_config_field(field_path, raw_provider_name))

        resolved[normalized_provider_name] = provider_config
    return resolved


def parse_provider_configs_payload(
    raw_providers: object,
    *,
    source: str,
) -> ProviderConfigs | None:
    if raw_providers is None:
        return None
    # Project frozen snapshot mappings to wire dicts: strict models reject nested mappingproxies.
    if isinstance(raw_providers, Mapping):
        raw_providers = json_wire_object(raw_providers)
    try:
        payload = ProviderConfigsPayload.model_validate(_canonicalize_provider_config_payload_keys(raw_providers, field_path=source))
    except ValidationError as exc:
        error = exc.errors(include_url=False)[0]
        raise ValueError(_format_provider_payload_validation_error(field_path=source, error=error)) from exc

    entries: dict[str, ProviderConfigEntry] = {}
    for provider_id, wire in PROVIDER_WIRES.items():
        value = getattr(payload, wire.field_name)
        if value is None:
            continue
        if wire.shape == "google":
            assert isinstance(value, GoogleProviderConfig)
            _check_google_auth(value, _nested_config_field(source, wire.payload_key))
        elif wire.shape == "copilot":
            assert isinstance(value, CopilotProviderConfig)
            _check_copilot_auth(value, _nested_config_field(source, wire.payload_key))
        elif wire.shape in ("openai", "endpoint"):
            assert isinstance(value, OpenAIProviderConfig | ProviderEndpointConfig)
            effective_api = "responses" if provider_id == "abliteration" else value.api
            _check_responses_options(value, _nested_config_field(source, wire.payload_key), effective_api=effective_api)
        entries[provider_id] = value

    return ProviderConfigs(
        entries=entries,
        custom=_resolve_custom_providers(payload.custom, field_path=_nested_config_field(source, "custom")),
    )
