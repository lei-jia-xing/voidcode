"""Cached Draft 2020-12 meta-schema verification for caller-supplied dynamic JSON schemas."""

from __future__ import annotations

import json
from collections.abc import Mapping
from functools import lru_cache

import jsonschema

from .json_values import canonical_json


@lru_cache(maxsize=512)
def _check_canonical_schema(encoded: str) -> None:
    jsonschema.Draft202012Validator.check_schema(json.loads(encoded))


def check_draft202012_schema(schema: Mapping[str, object]) -> None:
    """Validate ``schema`` against Draft 2020-12 once per canonical JSON representation."""
    _check_canonical_schema(canonical_json(schema))
