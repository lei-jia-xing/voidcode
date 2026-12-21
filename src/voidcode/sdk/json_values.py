"""Immutable JSON snapshot and wire-projection helpers.

Plugin-facing contract shared by core, runtime, and plugins: take one
immutable snapshot at trust boundaries, project to plain containers only when
serializing.
"""

from __future__ import annotations

import json
import math
import re
from collections.abc import Iterator, Mapping
from functools import lru_cache
from types import MappingProxyType
from typing import TYPE_CHECKING, Final

if TYPE_CHECKING:
    from typing import Protocol

    from pydantic import TypeAdapter

    class _AdapterFactory(Protocol):
        def __call__[T](self, model: type[T], /) -> TypeAdapter[T]: ...


#: Largest integer SQLite stores, the bound every root-budget validator shares.
SQLITE_INT_MAX: Final[int] = 9_223_372_036_854_775_807

#: The one lowercase sha256 digest shape every artifact reference must match.
SHA256_PATTERN: Final[re.Pattern[str]] = re.compile(r"^[0-9a-f]{64}$")


def is_sha256(value: object) -> bool:
    """Whether ``value`` is a lowercase sha256 digest."""
    return isinstance(value, str) and SHA256_PATTERN.fullmatch(value) is not None


def own_json_value(value: object) -> object:
    """Validate and take one immutable snapshot of a JSON value."""
    if value is None or type(value) in (str, int, bool):
        return value
    if isinstance(value, (dict, MappingProxyType)):
        return own_json_object(value)
    if isinstance(value, (list, tuple)):
        return tuple(item if item is None or type(item) in (str, int, bool) else own_json_value(item) for item in value)
    # Match str/int/bool subclasses (e.g. StrEnum, IntEnum) after the exact-type fast path.
    if isinstance(value, (str, int, bool)):
        return value
    if isinstance(value, float):
        if not math.isfinite(value):
            raise ValueError("JSON values must contain finite numbers")
        return value
    if isinstance(value, Mapping):
        return own_json_object(value)
    raise ValueError(f"cannot snapshot non-JSON value: {type(value).__name__}")


def own_json_object(value: Mapping[str, object]) -> Mapping[str, object]:
    owned: dict[str, object] = {}
    for key, item in value.items():
        if type(key) is not str and not isinstance(key, str):
            raise ValueError("JSON object keys must be strings")
        # Most fields are immutable scalars. Floats still need the finite-number check.
        owned[key] = item if item is None or type(item) in (str, int, bool) else own_json_value(item)
    return MappingProxyType(owned)


def json_wire_value(value: object) -> object:
    """Project immutable JSON containers only at a serialization boundary."""
    if value is None or type(value) in (str, int, bool, float):
        return value
    if isinstance(value, (MappingProxyType, dict)):
        return json_wire_object(value)
    if isinstance(value, (list, tuple)):
        return [json_wire_value(item) for item in value]
    if isinstance(value, Mapping):
        return json_wire_object(value)
    return value


def json_wire_object(value: Mapping[str, object]) -> dict[str, object]:
    return {key: json_wire_value(item) for key, item in value.items()}


def _mapping_for_json(value: object) -> dict[str, object]:
    if isinstance(value, MappingProxyType):
        return value.copy()
    if isinstance(value, Mapping):
        return dict(value)
    raise TypeError(f"Object of type {type(value).__name__} is not JSON serializable")


_CANONICAL_ENCODER = json.JSONEncoder(ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False, default=_mapping_for_json)


def canonical_json(value: object) -> str:
    """Stable compact JSON for storage and digests."""
    return _CANONICAL_ENCODER.encode(value)


def canonical_json_size(value: object) -> int:
    """UTF-8 byte length of the exact representation used for storage."""
    return len(canonical_json(value).encode("utf-8"))


def iter_canonical_json(value: object) -> Iterator[str]:
    """Stream the same encoding to the artifact store without buffering the entire result."""
    return _CANONICAL_ENCODER.iterencode(value)


def _cache_adapters(factory: _AdapterFactory) -> _AdapterFactory:
    # lru_cache erases the relationship between the model type and its validator.
    return lru_cache(maxsize=128)(factory)


@_cache_adapters
def model_adapter[T](model: type[T]) -> TypeAdapter[T]:
    """Build a model's validator on first use. Bound retention of reloadable plugin types."""
    from pydantic import TypeAdapter

    return TypeAdapter(model)


def decode_payload[T](adapter: TypeAdapter[T] | type[T], payload: Mapping[str, object], label: str) -> T:
    """Strictly decode a JSON object using a model class or an explicit adapter for a composite type."""
    if not isinstance(payload, Mapping):
        raise ValueError(f"{label} payload must be an object")
    if isinstance(adapter, type):
        adapter = model_adapter(adapter)
    return adapter.validate_json(json.dumps(payload, allow_nan=False, default=_mapping_for_json), strict=True, extra="forbid")
