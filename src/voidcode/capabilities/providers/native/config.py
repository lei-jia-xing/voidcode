"""Strict configuration models and admission checks for native providers."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Annotated, Literal, assert_never

from pydantic import ConfigDict, Field, StrictBool, StrictStr, TypeAdapter, ValidationError
from pydantic.dataclasses import dataclass as pydantic_dataclass
from pydantic.functional_validators import BeforeValidator

from voidcode.sdk.json_values import json_wire_object, model_adapter

from ..registry import PROVIDER_TABLE_BY_ID, ProviderConfigKind
from .naming import BUILTIN_PROVIDER_IDS, UnknownProviderIdError, canonical_provider_id

type GoogleAuthMethod = Literal["api_key", "oauth", "service_account"]
type CopilotAuthMethod = Literal["token", "oauth"]
type EndpointAuthScheme = Literal["bearer", "token", "none"]
# The wires VoidCode implements. An internal endpoint marker, never user config:
# it identifies the request protocol used by per-model gateway routing.
type RoutedWire = Literal["openai-chat-completions", "anthropic-messages", "google-generative-ai"]


BoundaryOptionalString = StrictStr | None
BoundaryOptionalTimeout = Annotated[float, Field(strict=True, gt=0, allow_inf_nan=False)] | None
BoundaryOptionalNonNegativeSeconds = Annotated[float, Field(strict=True, ge=0, allow_inf_nan=False)] | None
BoundaryOptionalPositiveInt = Annotated[int, Field(strict=True, ge=1)] | None
BoundaryOptionalBool = StrictBool | None
BoundaryStringTuple = Annotated[tuple[StrictStr, ...], BeforeValidator(lambda value: () if value is None else value)]
BoundaryAuthScheme = Annotated[EndpointAuthScheme, BeforeValidator(lambda value: "bearer" if value is None else value)]
NonEmptyString = Annotated[str, Field(strict=True, min_length=1)]
BoundaryStringMapping = Annotated[
    dict[NonEmptyString, NonEmptyString], Field(strict=True), BeforeValidator(lambda value: {} if value is None else value)
]

_CONFIG_DATACLASS = ConfigDict(extra="forbid", frozen=True, hide_input_in_errors=True, defer_build=True)


@pydantic_dataclass(config=_CONFIG_DATACLASS)
class ProviderRetryConfig:
    """Optional per-provider overrides for transient transport retries."""

    max_attempts: BoundaryOptionalPositiveInt = None
    backoff_base_seconds: BoundaryOptionalNonNegativeSeconds = None
    backoff_cap_seconds: BoundaryOptionalNonNegativeSeconds = None
    max_retry_after_seconds: BoundaryOptionalNonNegativeSeconds = None


@pydantic_dataclass(config=_CONFIG_DATACLASS)
class OpenAIProviderConfig:
    api_key: BoundaryOptionalString = Field(default=None, repr=False)
    base_url: BoundaryOptionalString = None
    organization: BoundaryOptionalString = None
    project: BoundaryOptionalString = None
    timeout_seconds: BoundaryOptionalTimeout = None
    retry: ProviderRetryConfig | None = None
    api: Literal["chat_completions", "responses"] = "chat_completions"
    store: StrictBool = True
    stream_only: StrictBool = False


@pydantic_dataclass(config=_CONFIG_DATACLASS)
class AnthropicProviderConfig:
    api_key: BoundaryOptionalString = Field(default=None, repr=False)
    base_url: BoundaryOptionalString = None
    version: BoundaryOptionalString = None
    beta_headers: BoundaryStringTuple = Field(default_factory=tuple)
    cache_retention: Literal["none", "short", "long"] = "short"
    auth_header: BoundaryOptionalString = None
    timeout_seconds: BoundaryOptionalTimeout = None
    retry: ProviderRetryConfig | None = None


@pydantic_dataclass(config=_CONFIG_DATACLASS)
class GoogleProviderAuthConfig:
    method: GoogleAuthMethod
    api_key: BoundaryOptionalString = Field(default=None, repr=False)
    access_token: BoundaryOptionalString = Field(default=None, repr=False)
    service_account_json_path: BoundaryOptionalString = None


@pydantic_dataclass(config=_CONFIG_DATACLASS)
class GoogleProviderConfig:
    auth: GoogleProviderAuthConfig | None = None
    base_url: BoundaryOptionalString = None
    project: BoundaryOptionalString = None
    region: BoundaryOptionalString = None
    timeout_seconds: BoundaryOptionalTimeout = None
    retry: ProviderRetryConfig | None = None


@pydantic_dataclass(config=_CONFIG_DATACLASS)
class CopilotProviderAuthConfig:
    method: CopilotAuthMethod
    token: BoundaryOptionalString = Field(default=None, repr=False)


@pydantic_dataclass(config=_CONFIG_DATACLASS)
class CopilotProviderConfig:
    auth: CopilotProviderAuthConfig | None = None
    base_url: BoundaryOptionalString = None
    timeout_seconds: BoundaryOptionalTimeout = None
    retry: ProviderRetryConfig | None = None


@pydantic_dataclass(config=_CONFIG_DATACLASS)
class ProviderEndpointConfig:
    api_key: BoundaryOptionalString = Field(default=None, repr=False)
    base_url: BoundaryOptionalString = None
    auth_header: BoundaryOptionalString = None
    auth_scheme: BoundaryAuthScheme = "bearer"
    ssl_verify: BoundaryOptionalBool = None
    timeout_seconds: BoundaryOptionalTimeout = None
    retry: ProviderRetryConfig | None = None
    model_map: BoundaryStringMapping = Field(default_factory=dict)
    api: Literal["chat_completions", "responses"] = "chat_completions"
    store: StrictBool = True
    stream_only: StrictBool = False
    # Routing facts set by materialization, not by config files.
    openai_organization: BoundaryOptionalString = None
    openai_project: BoundaryOptionalString = None
    wire: RoutedWire = "openai-chat-completions"


@pydantic_dataclass(config=_CONFIG_DATACLASS)
class OpenAICompatibleProviderConfig:
    api_key: BoundaryOptionalString = Field(default=None, repr=False)
    base_url: BoundaryOptionalString = None
    ssl_verify: BoundaryOptionalBool = None
    timeout_seconds: BoundaryOptionalTimeout = None
    retry: ProviderRetryConfig | None = None
    model_map: BoundaryStringMapping = Field(default_factory=dict)


#: Any configuration entry a built-in provider id can resolve to. Every member
#: carries a ``base_url``, which is what the readers of an entry ask it for.
type ProviderConfigEntry = (
    OpenAIProviderConfig
    | AnthropicProviderConfig
    | GoogleProviderConfig
    | CopilotProviderConfig
    | ProviderEndpointConfig
    | OpenAICompatibleProviderConfig
)


@dataclass(frozen=True, slots=True)
class ProviderConfigs:
    """The resolved configurations: one entry per configured built-in id, plus customs.

    Entries are keyed by canonical provider id; an id nothing configured has
    no entry, which ``entry`` reports as ``None`` exactly like an unconfigured
    built-in.
    """

    entries: Mapping[str, ProviderConfigEntry] = field(default_factory=dict)
    custom: dict[str, ProviderEndpointConfig] = field(default_factory=dict)

    def entry(self, provider_name: str) -> ProviderConfigEntry | None:
        """The configuration entry of one built-in provider id, ``None`` if unconfigured.

        Provider ids are case-insensitive: ``MiniMax`` reads the ``minimax``
        entry. An id nothing declares, and a provider under ``custom``, return
        ``None`` here; callers fall back to ``custom`` for the latter.
        """
        return self.entries.get(canonical_provider_id(provider_name))

    def credential_values(self) -> tuple[str, ...]:
        """Every configured credential value, deduplicated, for error redaction.

        Covers all entries, not only the selected provider, so a gateway that
        echoes another configured key is redacted too. ``service_account_json_path``
        is a filesystem location, not a credential, and stays out.
        """
        values: list[str] = []
        for entry in self.entries.values():
            if isinstance(entry, GoogleProviderConfig):
                if entry.auth is not None:
                    values.extend(value for value in (entry.auth.api_key, entry.auth.access_token) if value)
            elif isinstance(entry, CopilotProviderConfig):
                if entry.auth is not None and entry.auth.token:
                    values.append(entry.auth.token)
            elif isinstance(entry, OpenAIProviderConfig | AnthropicProviderConfig | OpenAICompatibleProviderConfig | ProviderEndpointConfig):
                if entry.api_key:
                    values.append(entry.api_key)
        values.extend(entry.api_key for entry in self.custom.values() if entry.api_key)
        return tuple(dict.fromkeys(values))


def _config_model(kind: ProviderConfigKind) -> type[ProviderConfigEntry]:
    match kind:
        case "openai":
            return OpenAIProviderConfig
        case "anthropic":
            return AnthropicProviderConfig
        case "google":
            return GoogleProviderConfig
        case "copilot":
            return CopilotProviderConfig
        case "endpoint":
            return ProviderEndpointConfig
        case "openai_compatible":
            return OpenAICompatibleProviderConfig
    assert_never(kind)


_CUSTOM_PROVIDERS = TypeAdapter(dict[str, ProviderEndpointConfig], config=ConfigDict(defer_build=True, hide_input_in_errors=True))


def _provider_error(path: str, exc: ValidationError) -> ValueError:
    error = exc.errors(include_url=False, include_input=False, include_context=False)[0]
    for item in error["loc"]:
        path += f"[{item}]" if isinstance(item, int) else f".{item}"
    if error["type"] in {"model_type", "dict_type"}:
        return ValueError(f"{path} must be an object when provided")
    if error["type"] == "extra_forbidden":
        return ValueError(f"{path} is not supported")
    return ValueError(f"{path} {error['msg']}")


def _check_google_auth(config: GoogleProviderConfig, field_path: str) -> None:
    auth = config.auth
    if auth is None:
        return
    method = auth.method
    auth_path = f"{field_path}.auth"
    credentials = {"api_key": auth.api_key, "access_token": auth.access_token, "service_account_json_path": auth.service_account_json_path}
    required_field = {"api_key": "api_key", "oauth": "access_token", "service_account": "service_account_json_path"}[method]
    if credentials[required_field] is None:
        raise ValueError(f"{auth_path}.{required_field} must be provided when method is {method}")
    for name, value in credentials.items():
        if name != required_field and value is not None:
            raise ValueError(f"{auth_path}.{name} must not be set when method is {method}")


def _check_copilot_auth(config: CopilotProviderConfig, field_path: str) -> None:
    if config.auth is not None and config.auth.token is None:
        raise ValueError(f"{field_path}.auth requires token")


def _check_responses_options(
    config: OpenAIProviderConfig | ProviderEndpointConfig,
    field_path: str,
    *,
    effective_api: Literal["chat_completions", "responses"] | None = None,
) -> None:
    api = config.api if effective_api is None else effective_api
    if api == "responses":
        return
    if not config.store:
        raise ValueError(f"{field_path}.store requires api = 'responses'")
    if config.stream_only:
        raise ValueError(f"{field_path}.stream_only requires api = 'responses'")


def _resolve_custom_providers(
    payload: dict[str, ProviderEndpointConfig],
    *,
    field_path: str,
) -> dict[str, ProviderEndpointConfig]:
    resolved: dict[str, ProviderEndpointConfig] = {}
    spelled: dict[str, str] = {}
    for key, config in payload.items():
        path = f"{field_path}.{key}"
        name = canonical_provider_id(key)
        if not name:
            raise ValueError(f"{field_path} keys must be non-empty strings")
        if "/" in name:
            raise ValueError(f"{path} must not contain '/'")
        if name in BUILTIN_PROVIDER_IDS:
            raise ValueError(f"{path} must not collide with built-in provider names (conflicts with '{name}')")
        if name in spelled:
            raise ValueError(f"{path} duplicates {field_path}.{spelled[name]}: provider ids are case-insensitive")
        spelled[name] = key
        _check_responses_options(config, path)
        resolved[name] = config
    return resolved


def parse_provider_configs_payload(raw_providers: object, *, source: str) -> ProviderConfigs | None:
    """Validate only the configured providers, using the model selected by each registry row."""
    if raw_providers is None:
        return None
    if not isinstance(raw_providers, Mapping):
        raise ValueError(f"{source} must be an object when provided")

    entries: dict[str, ProviderConfigEntry] = {}
    custom: dict[str, ProviderEndpointConfig] = {}
    spelled: dict[str, str] = {}
    for key, raw in json_wire_object(raw_providers).items():
        if not isinstance(key, str) or not key:
            raise ValueError(f"{source} keys must be non-empty strings")
        name = canonical_provider_id(key)
        if name in spelled:
            raise ValueError(f"{source}.{key} duplicates {source}.{spelled[name]}: provider ids are case-insensitive")
        spelled[name] = key
        path = f"{source}.{name}"
        try:
            if name == "custom":
                custom = _CUSTOM_PROVIDERS.validate_python(raw)
                continue
            row = PROVIDER_TABLE_BY_ID.get(name)
            if row is None:
                raise ValueError(f"{source}.{key}: {UnknownProviderIdError(key).message}")
            if raw is None:
                continue
            model = _config_model(row.config_kind)
            entry = model_adapter(model).validate_python(raw)
        except ValidationError as exc:
            # A raw adapter traceback can include the credential value.
            raise _provider_error(path, exc) from None

        if isinstance(entry, GoogleProviderConfig):
            _check_google_auth(entry, path)
        elif isinstance(entry, CopilotProviderConfig):
            _check_copilot_auth(entry, path)
        elif isinstance(entry, OpenAIProviderConfig | ProviderEndpointConfig):
            api = "responses" if name == "abliteration" else entry.api
            _check_responses_options(entry, path, effective_api=api)
        entries[name] = entry
    return ProviderConfigs(entries=entries, custom=_resolve_custom_providers(custom, field_path=f"{source}.custom"))


def openai_compatible_endpoint_config(
    provider_name: str,
    config: OpenAICompatibleProviderConfig | None,
) -> ProviderEndpointConfig:
    row = PROVIDER_TABLE_BY_ID.get(provider_name)
    if row is None or row.config_kind != "openai_compatible":
        raise ValueError(f"Unknown OpenAI-compatible provider: {provider_name!r}")
    default_base_url = row.default_base_url
    if config is None:
        # An unconfigured provider still has exactly one endpoint: its own
        # vendor default.
        return ProviderEndpointConfig(base_url=default_base_url)
    return ProviderEndpointConfig(
        api_key=config.api_key,
        base_url=config.base_url if config.base_url else default_base_url,
        ssl_verify=config.ssl_verify,
        timeout_seconds=config.timeout_seconds,
        retry=config.retry,
        model_map=dict(config.model_map),
    )


__all__ = [
    "AnthropicProviderConfig",
    "CopilotAuthMethod",
    "CopilotProviderAuthConfig",
    "CopilotProviderConfig",
    "EndpointAuthScheme",
    "GoogleAuthMethod",
    "GoogleProviderAuthConfig",
    "GoogleProviderConfig",
    "OpenAICompatibleProviderConfig",
    "OpenAIProviderConfig",
    "ProviderConfigEntry",
    "ProviderConfigs",
    "ProviderEndpointConfig",
    "ProviderRetryConfig",
    "RoutedWire",
    "openai_compatible_endpoint_config",
    "parse_provider_configs_payload",
]
