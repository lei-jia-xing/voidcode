from __future__ import annotations

from dataclasses import asdict, fields, replace
from functools import lru_cache
from typing import Annotated, Final

from pydantic import ConfigDict, Field
from pydantic.dataclasses import dataclass as validated_dataclass

from voidcode.sdk.json_values import model_adapter
from voidcode.sdk.provider import ModelContextLimits

from ._resources import load_json
from .reasoning_effort import CANONICAL_EFFORTS

type TokenRate = Annotated[float | None, Field(strict=True, ge=0, allow_inf_nan=False)]
type OptionalLimit = Annotated[int | None, Field(strict=True, gt=0)]
type OptionalFlag = Annotated[bool | None, Field(strict=True)]
type OptionalText = Annotated[str | None, Field(strict=True, min_length=1)]
type TextItems = tuple[Annotated[str, Field(strict=True, min_length=1)], ...] | None


@validated_dataclass(frozen=True, slots=True, config=ConfigDict(extra="forbid"))
class ContextPriceTier:
    threshold: Annotated[int, Field(strict=True, gt=0)]
    input: TokenRate = None
    output: TokenRate = None
    cache_read: TokenRate = None
    cache_write: TokenRate = None


@validated_dataclass(frozen=True, slots=True, config=ConfigDict(extra="forbid"))
class ProviderModelMetadata:
    context_window: OptionalLimit = None
    max_input_tokens: OptionalLimit = None
    max_output_tokens: OptionalLimit = None
    supports_tools: OptionalFlag = None
    supports_vision: OptionalFlag = None
    supports_streaming: OptionalFlag = None
    supports_reasoning: OptionalFlag = None
    supports_json_mode: OptionalFlag = None
    cost_per_input_token: TokenRate = None
    cost_per_output_token: TokenRate = None
    cost_per_cache_read_token: TokenRate = None
    cost_per_cache_write_token: TokenRate = None
    context_price_tiers: tuple[ContextPriceTier, ...] = ()
    supports_reasoning_off: OptionalFlag = None
    reasoning_content_field: OptionalText = None
    supports_reasoning_effort: OptionalFlag = None
    default_reasoning_effort: OptionalText = None
    supported_effort_levels: TextItems = None
    supports_reasoning_summary: OptionalFlag = None
    supports_thinking_budget: OptionalFlag = None
    supports_interleaved_reasoning: OptionalFlag = None
    reasoning_visibility: OptionalText = None
    modalities_input: TextItems = None
    modalities_output: TextItems = None
    model_status: OptionalText = None
    api: OptionalText = None
    display_name: OptionalText = None

    def __post_init__(self) -> None:
        if self.default_reasoning_effort is not None and self.default_reasoning_effort not in CANONICAL_EFFORTS:
            raise ValueError(f"default_reasoning_effort must be one of {CANONICAL_EFFORTS}; got {self.default_reasoning_effort!r}")

    def payload(self) -> dict[str, object]:
        payload: dict[str, object] = {}
        for model_field in fields(self):
            value = getattr(self, model_field.name)
            if value is None or (model_field.name == "context_price_tiers" and not value):
                continue
            if model_field.name == "context_price_tiers":
                payload[model_field.name] = [asdict(tier) for tier in self.context_price_tiers]
                continue
            payload[model_field.name] = list(value) if isinstance(value, tuple) else value
        return payload


type _RawCatalog = dict[str, dict[str, dict[str, object]]]


def _normalize_catalog(data: object) -> _RawCatalog:
    if not isinstance(data, dict):
        raise ValueError("model_catalog_data.json must hold an object of providers")
    result: _RawCatalog = {}
    for raw_provider, models in data.items():
        if not isinstance(raw_provider, str):
            raise ValueError(f"catalog provider key must be a string: {raw_provider!r}")
        provider_key = raw_provider.strip().lower()
        if not provider_key or provider_key in result:
            raise ValueError(f"empty or duplicate normalized catalog provider: {raw_provider!r}")
        if not isinstance(models, dict):
            raise ValueError(f"model catalog provider {raw_provider!r} must hold an object of models")
        per_provider: dict[str, dict[str, object]] = {}
        for raw_model_id, entry in models.items():
            if not isinstance(raw_model_id, str):
                raise ValueError(f"catalog model id must be a string: {raw_model_id!r}")
            model_key = raw_model_id.strip().lower()
            if not model_key or model_key in per_provider:
                raise ValueError(f"empty or duplicate normalized catalog model: {raw_provider}/{raw_model_id}")
            if not isinstance(entry, dict):
                raise ValueError(f"model catalog entry {raw_provider}/{raw_model_id} must be an object")
            per_provider[model_key] = entry
        result[provider_key] = per_provider
    return result


def _validate_models(provider: str, raw_models: dict[str, dict[str, object]]) -> dict[str, ProviderModelMetadata]:
    adapter = model_adapter(ProviderModelMetadata)
    validated: dict[str, ProviderModelMetadata] = {}
    for model_key, entry in raw_models.items():
        try:
            validated[model_key] = adapter.validate_python(entry)
        except ValueError as exc:
            raise ValueError(f"invalid model catalog entry {provider}/{model_key}: {exc}") from exc
    return validated


def _static_catalog_from_payload(data: object) -> dict[str, dict[str, ProviderModelMetadata]]:
    """Validate every model when building the packaged catalog."""
    return {provider: _validate_models(provider, models) for provider, models in _normalize_catalog(data).items()}


@lru_cache(maxsize=1)
def _load_raw_static_catalog() -> _RawCatalog:
    return _normalize_catalog(load_json("model_catalog_data.json"))


@lru_cache(maxsize=128)
def _load_provider_catalog(provider: str) -> dict[str, ProviderModelMetadata]:
    """Decode only the selected provider at runtime."""
    models = _load_raw_static_catalog().get(provider)
    return _validate_models(provider, models) if models else {}


_OPENROUTER_PROVIDER_ALIASES: Final[dict[str, str]] = {
    "x-ai": "xai",
    "z-ai": "zai",
    "mistralai": "mistral",
    "moonshotai": "moonshot",
    "meta-llama": "meta",
    "stepfun-ai": "stepfun",
}


def _resolve_openrouter_target(model: str) -> tuple[str, str, str] | None:
    """Split ``<upstream>/<model>[:variant]`` into ``(catalog_provider, catalog_model, variant)``."""
    upstream_provider, sep, upstream_model = model.partition("/")
    if not sep or not upstream_provider or not upstream_model:
        return None
    raw_catalog = _load_raw_static_catalog()
    provider_key = upstream_provider if upstream_provider in raw_catalog else _OPENROUTER_PROVIDER_ALIASES.get(upstream_provider)
    if provider_key is None or provider_key not in raw_catalog:
        return None
    catalog = _load_provider_catalog(provider_key)
    if upstream_model in catalog:
        return provider_key, upstream_model, ""
    base_model, variant_sep, variant = upstream_model.partition(":")
    if variant_sep and base_model and base_model in catalog:
        return provider_key, base_model, variant
    return None


def resolve_catalog_key(provider_name: str, model_name: str) -> tuple[str, str] | None:
    """Resolve ``(provider, model)`` to its authoritative catalog key, including OpenRouter upstream IDs."""
    provider = provider_name.strip().lower()
    model = model_name.strip().lower()
    if not model:
        return None
    if model in _load_provider_catalog(provider):
        return provider, model
    if provider == "openrouter":
        target = _resolve_openrouter_target(model)
        if target is not None:
            return target[0], target[1]
    return None


def static_catalog_metadata(provider_name: str, model_name: str) -> ProviderModelMetadata | None:
    """Shipped metadata used by routing, effort selection and usage pricing."""
    provider = provider_name.strip().lower()
    model = model_name.strip().lower()
    if not model:
        return None
    direct = _load_provider_catalog(provider).get(model)
    if direct is not None:
        return direct
    if provider == "openrouter":
        target = _resolve_openrouter_target(model)
        if target is None:
            return None
        upstream_provider, upstream_model, variant = target
        metadata = _load_provider_catalog(upstream_provider).get(upstream_model)
        if metadata is None:
            return None
        if variant == "free":
            return replace(
                metadata,
                cost_per_input_token=0.0,
                cost_per_output_token=0.0,
                cost_per_cache_read_token=0.0,
                cost_per_cache_write_token=0.0,
                context_price_tiers=(),
            )
        if variant:
            # Non-free routing variants may differ in billing; keep limits/capabilities, leave cost to gateway usage.
            return replace(
                metadata,
                cost_per_input_token=None,
                cost_per_output_token=None,
                cost_per_cache_read_token=None,
                cost_per_cache_write_token=None,
                context_price_tiers=(),
            )
        return metadata
    return None


def static_catalog_model_ids(provider_name: str) -> tuple[str, ...]:
    """Shipped catalog model ids for one provider, sorted; empty when it ships none."""
    return tuple(sorted(_load_raw_static_catalog().get(provider_name.strip().lower(), {})))


def static_catalog_model_count(provider_name: str) -> int:
    """Count shipped models without sorting ids or decoding per-model metadata."""
    return len(_load_raw_static_catalog().get(provider_name.strip().lower(), {}))


def catalog_model_limits(provider_name: str, model_name: str) -> ModelContextLimits | None:
    """Neutral context limits for one catalog entry; ``None`` when absent or unadvertised.

    A pure DTO conversion over :func:`static_catalog_metadata`: every ``None``
    field stays ``None`` (unknown), never a guessed number.
    """
    metadata = static_catalog_metadata(provider_name, model_name)
    if metadata is None:
        return None
    if metadata.context_window is None and metadata.max_input_tokens is None and metadata.max_output_tokens is None:
        return None
    return ModelContextLimits(
        context_window=metadata.context_window,
        max_input_tokens=metadata.max_input_tokens,
        max_output_tokens=metadata.max_output_tokens,
    )
