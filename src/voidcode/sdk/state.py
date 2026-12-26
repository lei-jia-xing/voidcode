"""Plugin state contracts and typed optimistic writes in a session or workspace."""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Literal

import jsonschema
from jsonschema.protocols import Validator
from pydantic import BaseModel

from .json_values import decode_payload, json_wire_object, own_json_object
from .result_schema import schema_validator
from .services import StateConflict, StateServices

type StateScope = Literal["session", "workspace"]

MAX_STATE_WRITE_ATTEMPTS = 3


@dataclass(frozen=True, slots=True)
class StateContract(ABC):
    """One admitted owner-state contract used by Core at every storage boundary."""

    version: int = 1

    def __post_init__(self) -> None:
        if type(self.version) is not int or self.version < 1:
            raise ValueError("plugin state schema version must be an integer >= 1")

    @abstractmethod
    def validate(self, payload: Mapping[str, object]) -> None:
        """Check a persisted JSON object without changing the stored payload."""
        ...


@dataclass(frozen=True, slots=True)
class JsonState(StateContract):
    """Explicit raw JSON state contract for dynamically shaped or custom-coded state."""

    schema: Mapping[str, object] | None = None
    _validator: Validator | None = field(init=False, default=None, repr=False, compare=False)

    def __post_init__(self) -> None:
        StateContract.__post_init__(self)
        if self.schema is None:
            return
        if not isinstance(self.schema, Mapping):
            raise ValueError("plugin state schema must be an object")
        owned = own_json_object(self.schema)
        object.__setattr__(self, "schema", owned)
        object.__setattr__(self, "_validator", schema_validator(json_wire_object(owned)))

    def validate(self, payload: Mapping[str, object]) -> None:
        if self._validator is not None:
            try:
                self._validator.validate(json_wire_object(payload))
            except jsonschema.ValidationError as exc:
                raise ValueError(f"state copy failed its declared state schema: {exc.message}") from exc


def _check_persisted_shape(raw: object, encoded: object, path: str = "$") -> None:
    """Require the serialized model to cover exactly the input's JSON shape.

    Model validators may intentionally normalize scalar values, but must not
    implicitly materialize, discard, or restructure persisted fields.
    """
    if isinstance(encoded, Mapping):
        if not isinstance(raw, Mapping):
            raise ValueError(f"model state payload has a different persisted shape at {path}")
        missing = sorted(encoded.keys() - raw.keys())
        extra = sorted(raw.keys() - encoded.keys())
        if missing or extra:
            raise ValueError(f"model state payload has different persisted fields at {path}: missing {missing}, extra {extra}")
        for key, value in encoded.items():
            _check_persisted_shape(raw[key], value, f"{path}.{key}")
    elif isinstance(encoded, (list, tuple)):
        if not isinstance(raw, (list, tuple)) or len(raw) != len(encoded):
            raise ValueError(f"model state payload has a different persisted shape at {path}")
        for index, (original, value) in enumerate(zip(raw, encoded, strict=True)):
            _check_persisted_shape(original, value, f"{path}[{index}]")
    elif isinstance(raw, (Mapping, list, tuple)):
        raise ValueError(f"model state payload has a different persisted shape at {path}")


@dataclass(frozen=True, slots=True, kw_only=True)
class ModelState[T: BaseModel](StateContract):
    """A persisted Pydantic model, with an explicit initial value for an absent row.

    Declare the fields of the *stored* JSON object on the model. The initial
    factory is used only for an absent row, never an existing incomplete one.
    Model fields, including nested fields with defaults, must be present in the
    persisted representation; defaults must not silently change old records.
    """

    model: type[T]
    empty: Callable[[], T]

    def __post_init__(self) -> None:
        StateContract.__post_init__(self)
        if not isinstance(self.model, type) or not issubclass(self.model, BaseModel):
            raise ValueError("model state requires a Pydantic model")
        if not callable(self.empty):
            raise ValueError("model state requires an explicit initial factory")

    def decode(self, payload: Mapping[str, object]) -> T:
        if not isinstance(payload, Mapping):
            raise ValueError("plugin state must be a JSON object")
        raw = own_json_object(payload)
        model = decode_payload(self.model, raw, "plugin state")
        # Pydantic validators can assign a missing default and mark it as set.
        # Compare against the input's actual structure, not model_fields_set.
        _check_persisted_shape(raw, self._payload(model))
        return model

    def _payload(self, model: T) -> dict[str, object]:
        if not isinstance(model, self.model):
            raise ValueError("model state requires an instance of its declared model")
        payload = model.model_dump(mode="json", by_alias=True, warnings="error")
        if not isinstance(payload, Mapping):
            raise ValueError("model state must serialize to a JSON object")
        return json_wire_object(own_json_object(payload))

    def encode(self, model: T) -> dict[str, object]:
        payload = self._payload(model)
        # model_copy(update=...) intentionally bypasses Pydantic validation.
        # Revalidate the actual wire value using the same codec as admission.
        self.validate(payload)
        return payload

    def validate(self, payload: Mapping[str, object]) -> None:
        self.decode(payload)

    def bind(self, services: StateServices, *, scope: StateScope) -> PluginStateStore[T]:
        """Bind the existing scoped store; no creation or read occurs here."""
        return PluginStateStore(
            services,
            parse=self.decode,
            serialize=self.encode,
            empty=lambda: self.decode(self._payload(self.empty())),
            scope=scope,
        )


def require_keys(
    data: Mapping[str, object],
    keys: frozenset[str],
    *,
    unknown: Callable[[list[str]], str],
    missing: Callable[[list[str]], str] | None = None,
) -> None:
    """Reject unknown keys, then missing required keys when requested."""
    extra = sorted(str(key) for key in data if key not in keys)
    if extra:
        raise ValueError(unknown(extra))
    if missing is not None:
        absent = sorted(keys - data.keys())
        if absent:
            raise ValueError(missing(absent))


@dataclass(frozen=True, slots=True)
class PluginStateStore[T]:
    services: StateServices
    parse: Callable[[Mapping[str, object]], T]
    serialize: Callable[[T], dict[str, object]]
    empty: Callable[[], T]
    scope: StateScope

    def load(self) -> tuple[T, int]:
        data, version = self.services.get_state(self.scope)
        return (self.empty() if data is None else self.parse(data)), version

    def save(self, state: T, expected_version: int) -> int:
        return self.services.replace_state(self.serialize(state), expected_version=expected_version, scope=self.scope)

    def update[R](self, transform: Callable[[T], tuple[T, R]]) -> R:
        """Retry only pure state changes. Returning the current object skips the write."""
        attempts = 0
        while True:
            current, version = self.load()
            updated, result = transform(current)
            if updated is current:
                return result
            attempts += 1
            try:
                self.save(updated, version)
                return result
            except StateConflict:
                if attempts >= MAX_STATE_WRITE_ATTEMPTS:
                    raise
