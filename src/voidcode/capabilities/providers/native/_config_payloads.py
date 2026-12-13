"""Provider-config wire payloads, the wire registry derived from them, and configs.

The per-shape pydantic dataclasses are both the config-file payload and the
domain configuration a provider runs on: provider ids, payload keys, and
config shapes are all read off this one model set, so no second parallel
field list can drift from it. ``ProviderConfigsPayload`` is the validation
root; ``ProviderConfigs`` is the resolved holder consumers read entries from.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field, is_dataclass
from typing import Annotated, Literal, get_args

from pydantic import BaseModel, ConfigDict, Field, StrictBool, StrictStr
from pydantic.dataclasses import dataclass as pydantic_dataclass
from pydantic.functional_validators import BeforeValidator

from ..registry import PROVIDER_TABLE, PROVIDER_TABLE_BY_ID
from .naming import UnknownProviderIdError, canonical_provider_id

type GoogleAuthMethod = Literal["api_key", "oauth", "service_account"]
type CopilotAuthMethod = Literal["token", "oauth"]
type EndpointAuthScheme = Literal["bearer", "token", "none"]
# The wires VoidCode implements. An internal endpoint marker, never user config:
# it identifies the request protocol used by per-model gateway routing.
type RoutedWire = Literal["openai-chat-completions", "anthropic-messages", "google-generative-ai"]


BoundaryOptionalString = StrictStr | None
BoundaryOptionalTimeout = Annotated[float, Field(strict=True, gt=0, allow_inf_nan=False)] | None
BoundaryOptionalBool = StrictBool | None
BoundaryStringTuple = Annotated[tuple[StrictStr, ...], BeforeValidator(lambda value: () if value is None else value)]
BoundaryAuthScheme = Annotated[EndpointAuthScheme, BeforeValidator(lambda value: "bearer" if value is None else value)]
NonEmptyString = Annotated[str, Field(strict=True, min_length=1)]
BoundaryStringMapping = Annotated[
    dict[NonEmptyString, NonEmptyString], Field(strict=True), BeforeValidator(lambda value: {} if value is None else value)
]

_CONFIG_DATACLASS = ConfigDict(extra="forbid", frozen=True, hide_input_in_errors=True)


@pydantic_dataclass(config=_CONFIG_DATACLASS)
class OpenAIProviderConfig:
    api_key: BoundaryOptionalString = Field(default=None, repr=False)
    base_url: BoundaryOptionalString = None
    organization: BoundaryOptionalString = None
    project: BoundaryOptionalString = None
    timeout_seconds: BoundaryOptionalTimeout = None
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


@pydantic_dataclass(config=_CONFIG_DATACLASS)
class CopilotProviderAuthConfig:
    method: CopilotAuthMethod
    token: BoundaryOptionalString = Field(default=None, repr=False)


@pydantic_dataclass(config=_CONFIG_DATACLASS)
class CopilotProviderConfig:
    auth: CopilotProviderAuthConfig | None = None
    base_url: BoundaryOptionalString = None
    timeout_seconds: BoundaryOptionalTimeout = None


@pydantic_dataclass(config=_CONFIG_DATACLASS)
class ProviderEndpointConfig:
    api_key: BoundaryOptionalString = Field(default=None, repr=False)
    base_url: BoundaryOptionalString = None
    auth_header: BoundaryOptionalString = None
    auth_scheme: BoundaryAuthScheme = "bearer"
    ssl_verify: BoundaryOptionalBool = None
    timeout_seconds: BoundaryOptionalTimeout = None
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


class _ProviderPayloadModel(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)


class ProviderConfigsPayload(_ProviderPayloadModel):
    openai: OpenAIProviderConfig | None = None
    anthropic: AnthropicProviderConfig | None = None
    kimi_code: AnthropicProviderConfig | None = Field(default=None, alias="kimi-code")
    minimax_cn: AnthropicProviderConfig | None = Field(default=None, alias="minimax-cn")
    minimax_code: AnthropicProviderConfig | None = Field(default=None, alias="minimax-code")
    minimax_code_cn: AnthropicProviderConfig | None = Field(default=None, alias="minimax-code-cn")
    umans: AnthropicProviderConfig | None = None
    google: GoogleProviderConfig | None = None
    google_vertex: GoogleProviderConfig | None = Field(default=None, alias="google-vertex")
    github_copilot: CopilotProviderConfig | None = Field(default=None, alias="github-copilot")
    endpoint: ProviderEndpointConfig | None = None
    opencode_zen: ProviderEndpointConfig | None = Field(default=None, alias="opencode-zen")
    openrouter: ProviderEndpointConfig | None = None
    deepseek: OpenAICompatibleProviderConfig | None = None
    zai: OpenAICompatibleProviderConfig | None = None
    zhipuai: OpenAICompatibleProviderConfig | None = None
    xai: OpenAICompatibleProviderConfig | None = None
    minimax: OpenAICompatibleProviderConfig | None = None
    moonshot: OpenAICompatibleProviderConfig | None = None
    opencode_go: OpenAICompatibleProviderConfig | None = Field(default=None, alias="opencode-go")
    qwen: OpenAICompatibleProviderConfig | None = None
    groq: OpenAICompatibleProviderConfig | None = None
    together: OpenAICompatibleProviderConfig | None = None
    fireworks: OpenAICompatibleProviderConfig | None = None
    mistral: OpenAICompatibleProviderConfig | None = None
    aiand: OpenAICompatibleProviderConfig | None = None
    alibaba_token_plan: OpenAICompatibleProviderConfig | None = Field(default=None, alias="alibaba-token-plan")
    baseten: OpenAICompatibleProviderConfig | None = None
    cline_pass: OpenAICompatibleProviderConfig | None = Field(default=None, alias="cline-pass")
    coreweave: OpenAICompatibleProviderConfig | None = None
    gmi_cloud: OpenAICompatibleProviderConfig | None = Field(default=None, alias="gmi-cloud")
    huggingface: OpenAICompatibleProviderConfig | None = None
    kilo: OpenAICompatibleProviderConfig | None = None
    novita: OpenAICompatibleProviderConfig | None = None
    nvidia: OpenAICompatibleProviderConfig | None = None
    venice: OpenAICompatibleProviderConfig | None = None
    wafer_serverless: OpenAICompatibleProviderConfig | None = Field(default=None, alias="wafer-serverless")
    xiaomi: OpenAICompatibleProviderConfig | None = None
    xiaomi_token_plan_ams: OpenAICompatibleProviderConfig | None = Field(default=None, alias="xiaomi-token-plan-ams")
    xiaomi_token_plan_cn: OpenAICompatibleProviderConfig | None = Field(default=None, alias="xiaomi-token-plan-cn")
    xiaomi_token_plan_sgp: OpenAICompatibleProviderConfig | None = Field(default=None, alias="xiaomi-token-plan-sgp")
    zenmux: OpenAICompatibleProviderConfig | None = None
    aimlapi: OpenAICompatibleProviderConfig | None = None
    alibaba_coding_plan: OpenAICompatibleProviderConfig | None = Field(default=None, alias="alibaba-coding-plan")
    cerebras: OpenAICompatibleProviderConfig | None = None
    chutes: OpenAICompatibleProviderConfig | None = None
    commandcode: OpenAICompatibleProviderConfig | None = None
    coralbricks: OpenAICompatibleProviderConfig | None = None
    deepinfra: OpenAICompatibleProviderConfig | None = None
    inception: OpenAICompatibleProviderConfig | None = None
    liquid: OpenAICompatibleProviderConfig | None = None
    meta: OpenAICompatibleProviderConfig | None = None
    modal: OpenAICompatibleProviderConfig | None = None
    modular: OpenAICompatibleProviderConfig | None = None
    ollama_cloud: OpenAICompatibleProviderConfig | None = Field(default=None, alias="ollama-cloud")
    refuseless: OpenAICompatibleProviderConfig | None = None
    sakana: OpenAICompatibleProviderConfig | None = None
    sambanova: OpenAICompatibleProviderConfig | None = None
    scaleway: OpenAICompatibleProviderConfig | None = None
    siliconflow: OpenAICompatibleProviderConfig | None = None
    siliconflow_cn: OpenAICompatibleProviderConfig | None = Field(default=None, alias="siliconflow-cn")
    stepfun: OpenAICompatibleProviderConfig | None = None
    synthetic: OpenAICompatibleProviderConfig | None = None
    verda: OpenAICompatibleProviderConfig | None = None
    vercel_ai_gateway: OpenAICompatibleProviderConfig | None = Field(default=None, alias="vercel-ai-gateway")
    litellm: ProviderEndpointConfig | None = None
    bifrost: ProviderEndpointConfig | None = None
    abliteration: ProviderEndpointConfig | None = None
    arkanecloud: OpenAICompatibleProviderConfig | None = None
    charm_hyper: OpenAICompatibleProviderConfig | None = Field(default=None, alias="charm-hyper")
    firepass: OpenAICompatibleProviderConfig | None = None
    helmcode: OpenAICompatibleProviderConfig | None = None
    nanogpt: OpenAICompatibleProviderConfig | None = None
    otari: OpenAICompatibleProviderConfig | None = None
    qianfan: OpenAICompatibleProviderConfig | None = None
    qwen_portal: OpenAICompatibleProviderConfig | None = Field(default=None, alias="qwen-portal")
    singularityapi_dev: OpenAICompatibleProviderConfig | None = Field(default=None, alias="singularityapi-dev")
    singularityapi_tech: OpenAICompatibleProviderConfig | None = Field(default=None, alias="singularityapi-tech")
    yolo_auto: OpenAICompatibleProviderConfig | None = Field(default=None, alias="yolo-auto")
    zhipu_coding_plan: OpenAICompatibleProviderConfig | None = Field(default=None, alias="zhipu-coding-plan")
    moonshotai_cn: OpenAICompatibleProviderConfig | None = Field(default=None, alias="moonshotai-cn")
    zai_coding_cn: OpenAICompatibleProviderConfig | None = Field(default=None, alias="zai-coding-cn")
    ollama: OpenAICompatibleProviderConfig | None = None
    lm_studio: OpenAICompatibleProviderConfig | None = Field(default=None, alias="lm-studio")
    llama_cpp: OpenAICompatibleProviderConfig | None = Field(default=None, alias="llama.cpp")
    vllm: OpenAICompatibleProviderConfig | None = None
    custom: dict[str, ProviderEndpointConfig] = Field(default_factory=dict)


def _provider_config_fields() -> dict[str, tuple[str, str]]:
    """Canonical provider id -> (``ProviderConfigsPayload`` field name, ``providers`` payload key).

    A payload field name is the one place the id -> field relationship is
    stated, and the parser reads the resolved entry straight off the payload.
    """
    fields: dict[str, tuple[str, str]] = {}
    for field_name, model_field in ProviderConfigsPayload.model_fields.items():
        if field_name == "custom":
            continue
        payload_key = model_field.validation_alias if isinstance(model_field.validation_alias, str) else field_name
        fields[canonical_provider_id(payload_key)] = (field_name, payload_key)
    return fields


_PROVIDER_CONFIG_FIELD_ENTRIES: Mapping[str, tuple[str, str]] = _provider_config_fields()

#: Canonical built-in provider id -> the ``providers`` payload key that carries it.
PROVIDER_CONFIG_PAYLOAD_KEYS: Mapping[str, str] = {
    provider_id: payload_key for provider_id, (_, payload_key) in _PROVIDER_CONFIG_FIELD_ENTRIES.items()
}

#: Canonical built-in provider id -> the ``ProviderConfigsPayload`` field holding
#: its configuration. Custom providers live in the ``custom`` mapping instead.
PROVIDER_CONFIG_FIELDS: Mapping[str, str] = {provider_id: field_name for provider_id, (field_name, _) in _PROVIDER_CONFIG_FIELD_ENTRIES.items()}


# =============================================================================
# Provider wires
# =============================================================================

type _ProviderShape = Literal[
    "openai",
    "anthropic",
    "google",
    "copilot",
    "endpoint",
    "openai_compatible",
]


@dataclass(frozen=True, slots=True)
class _ProviderWire:
    """How one built-in provider is wired into the provider-config passes.

    ``field_name`` names the provider in ``ProviderConfigsPayload``, and
    ``payload_key`` is the spelling a config file uses for it. Credentials are
    resolved once by the product layer into the private snapshot; this parser
    never reads the environment.
    """

    field_name: str
    payload_key: str
    shape: _ProviderShape


#: Which config shape a ``providers.<id>`` payload field belongs to. The config
#: type *is* the shape -- it decides how the entry is materialized -- so the
#: classification is read off the field's own annotation rather than a second
#: list of provider ids.
_SHAPE_BY_CONFIG_TYPE: Mapping[type, _ProviderShape] = {
    OpenAIProviderConfig: "openai",
    AnthropicProviderConfig: "anthropic",
    GoogleProviderConfig: "google",
    CopilotProviderConfig: "copilot",
    ProviderEndpointConfig: "endpoint",
    OpenAICompatibleProviderConfig: "openai_compatible",
}


def _payload_model_type(annotation: object) -> type:
    for argument in get_args(annotation):
        if isinstance(argument, type) and (issubclass(argument, BaseModel) or is_dataclass(argument)):
            return argument
    raise ValueError(f"provider payload field is not a single config model: {annotation!r}")


def _provider_wires() -> dict[str, _ProviderWire]:
    """Canonical provider id -> its wire, in ``providers`` payload order.

    The id -> field/payload-key half is derived from the payload model and the
    shape from that field's own config type, so neither can drift from the
    config surface.
    """
    wires: dict[str, _ProviderWire] = {}
    for provider_id, (field_name, payload_key) in _PROVIDER_CONFIG_FIELD_ENTRIES.items():
        shape = _SHAPE_BY_CONFIG_TYPE[_payload_model_type(ProviderConfigsPayload.model_fields[field_name].annotation)]
        wires[provider_id] = _ProviderWire(field_name, payload_key, shape)
    missing = [row.id for row in PROVIDER_TABLE if row.id not in wires]
    if missing:
        raise ValueError(f"provider-table rows have no provider-config field: {', '.join(missing)}")
    return wires


#: Canonical provider id -> its wire. The keys are the payload model's own
#: provider ids and the values come from the provider table, so this mapping
#: cannot drift from either the config surface or the vendor facts.
PROVIDER_WIRES: Mapping[str, _ProviderWire] = _provider_wires()


def _canonicalize_provider_config_payload_keys(
    raw_value: object,
    *,
    field_path: str,
) -> object:
    """Accept ``providers.<id>`` keys case-insensitively and canonicalise them.

    ``providers.MiniMax`` and ``providers.minimax`` are one entry, spelled either
    way. A key that is neither a built-in provider id nor ``custom`` fails loudly
    instead of being read as something else.
    """
    if not isinstance(raw_value, dict):
        # Not an object: leave the object-ness error to the payload model.
        return raw_value
    canonicalized: dict[str, object] = {}
    spelled: dict[str, str] = {}
    for raw_key, value in raw_value.items():
        if not isinstance(raw_key, str) or not raw_key:
            raise ValueError(f"{field_path} keys must be non-empty strings")
        payload_key = _canonical_provider_config_key(raw_key, field_path=field_path)
        previous = spelled.get(payload_key)
        if previous is not None and previous != raw_key:
            raise ValueError(
                f"{_nested_config_field(field_path, raw_key)} duplicates "
                f"{_nested_config_field(field_path, previous)}: provider ids are case-insensitive"
            )
        spelled[payload_key] = raw_key
        canonicalized[payload_key] = value
    return canonicalized


def _canonical_provider_config_key(raw_key: str, *, field_path: str) -> str:
    canonical_key = canonical_provider_id(raw_key)
    if canonical_key == "custom":
        return "custom"
    payload_key = PROVIDER_CONFIG_PAYLOAD_KEYS.get(canonical_key)
    if payload_key is None:
        raise ValueError(f"{_nested_config_field(field_path, raw_key)}: {UnknownProviderIdError(raw_key).message}")
    return payload_key


def _nested_config_field(source: str, nested: str) -> str:
    return f"{source}.{nested}"


# =============================================================================
# Resolved provider configurations
# =============================================================================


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


# Default endpoint per provider, read from the provider table. Only base URLs
# live there; model metadata comes from the generated models.dev catalog.
# The providers on this contract are the table rows whose config shape is
# ``openai_compatible`` -- a named endpoint, OpenAI itself, Copilot and the
# Anthropic-/Google-wire vendors resolve their own default elsewhere.
_OPENAI_COMPATIBLE_PROVIDER_NAMES = frozenset(provider_id for provider_id, wire in PROVIDER_WIRES.items() if wire.shape == "openai_compatible")


def openai_compatible_endpoint_config(
    provider_name: str,
    config: OpenAICompatibleProviderConfig | None,
) -> ProviderEndpointConfig:
    if provider_name not in _OPENAI_COMPATIBLE_PROVIDER_NAMES:
        raise ValueError(f"Unknown OpenAI-compatible provider: {provider_name!r}")
    default_base_url = PROVIDER_TABLE_BY_ID[provider_name].default_base_url
    if config is None:
        # An unconfigured provider still has exactly one endpoint: its own
        # vendor default.
        return ProviderEndpointConfig(base_url=default_base_url)
    return ProviderEndpointConfig(
        api_key=config.api_key,
        base_url=config.base_url if config.base_url else default_base_url,
        ssl_verify=config.ssl_verify,
        timeout_seconds=config.timeout_seconds,
        model_map=dict(config.model_map),
    )
