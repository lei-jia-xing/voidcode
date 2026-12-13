"""Provider-specific JSON Schema normalization facade at the wire export boundary.

Internal tool/argument validation remains Draft 2020-12 in ``sdk/``. Native
provider adapters call these helpers via this facade while implementations live
cohesively in ``_schema_common``, ``_schema_providers``, and ``_schema_strict``.
"""

from __future__ import annotations

from ._schema_common import (
    ALL_TYPE_SPECIFIC_SCHEMA_KEYS,
    GOOGLE_UNSUPPORTED_FIELDS,
    LIFTABLE_TO_DESCRIPTION_FIELDS,
    NON_STRUCTURAL_SCHEMA_KEYS,
    TYPE_SPECIFIC_SCHEMA_KEYS,
    dereference_json_schema,
    spill_to_description,
    strip_dollar_schema,
    upgrade_json_schema_to_202012,
)
from ._schema_providers import (
    NormalizeSchemaOptions,
    flatten_top_level_object_schema,
    normalize_schema,
    normalize_schema_for_anthropic,
    normalize_schema_for_google,
    normalize_schema_for_moonshot,
    normalize_schema_for_openai_chat,
    normalize_schema_for_openai_responses,
    normalize_schema_for_openai_responses_checked,
)
from ._schema_strict import (
    adapt_schema_for_strict,
    enforce_strict_schema,
    sanitize_schema_for_strict_mode,
    try_enforce_strict_schema,
)

__all__ = [
    "ALL_TYPE_SPECIFIC_SCHEMA_KEYS",
    "GOOGLE_UNSUPPORTED_FIELDS",
    "LIFTABLE_TO_DESCRIPTION_FIELDS",
    "NON_STRUCTURAL_SCHEMA_KEYS",
    "NormalizeSchemaOptions",
    "TYPE_SPECIFIC_SCHEMA_KEYS",
    "adapt_schema_for_strict",
    "dereference_json_schema",
    "enforce_strict_schema",
    "flatten_top_level_object_schema",
    "normalize_schema",
    "normalize_schema_for_anthropic",
    "normalize_schema_for_google",
    "normalize_schema_for_moonshot",
    "normalize_schema_for_openai_chat",
    "normalize_schema_for_openai_responses",
    "normalize_schema_for_openai_responses_checked",
    "sanitize_schema_for_strict_mode",
    "spill_to_description",
    "strip_dollar_schema",
    "try_enforce_strict_schema",
    "upgrade_json_schema_to_202012",
]
