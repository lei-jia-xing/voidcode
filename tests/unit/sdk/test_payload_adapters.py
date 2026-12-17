"""Cached model validators keep strict decoding and the caller's concrete type."""

from dataclasses import dataclass
from typing import assert_type

import pytest
from pydantic import TypeAdapter, ValidationError

from voidcode.sdk import decode_payload
from voidcode.sdk.json_values import model_adapter


@dataclass(frozen=True, slots=True)
class Example:
    count: int


def test_model_and_explicit_adapter_agree_on_types_and_validation() -> None:
    cached = assert_type(model_adapter(Example), TypeAdapter[Example])
    assert model_adapter(Example) is cached
    adapter = TypeAdapter(Example)
    data = {"count": 4}
    assert assert_type(decode_payload(Example, data, "example"), Example) == Example(4)
    assert assert_type(decode_payload(adapter, data, "example"), Example) == Example(4)
    for invalid in ({"count": "4"}, {"count": True}, {"count": 4, "other": 1}, {}):
        for decoder in (Example, adapter):
            with pytest.raises(ValidationError):
                decode_payload(decoder, invalid, "example")


def test_same_named_model_with_a_new_schema_gets_its_own_validator() -> None:
    def model(field: str) -> type:
        from dataclasses import make_dataclass

        return make_dataclass("Revised", [(field, str)])

    first = model("previous")
    second = model("current")
    assert model_adapter(first) is not model_adapter(second)
    with pytest.raises(ValidationError):
        decode_payload(second, {"previous": "v1"}, "example")
    assert decode_payload(second, {"current": "v2"}, "example") == second("v2")
