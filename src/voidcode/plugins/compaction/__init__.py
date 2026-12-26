"""Compaction plugin: window projection, context telemetry, and pre-pruning savings."""

from collections.abc import Mapping
from functools import partial

from voidcode.sdk.hooks import FactObserver
from voidcode.sdk.plugin import Plugin
from voidcode.sdk.state import JsonState

from .compaction_plugin import (
    SCHEMA_VERSION,
    compaction_observer,
    compaction_overflow_handler,
    create_compact_command,
    parse_compaction_config,
    prepare_compaction_deactivation,
    prepare_compaction_fork,
)
from .context_commands import create_context_command, create_context_query, create_context_view
from .context_stats import ContextStatsCache
from .handoff import handoff_command

_PRE_PRUNE_SCHEMA: dict[str, object] = {
    "type": "object",
    "required": [
        "superseded_reads_pruned",
        "cache_protected_skips",
        "shaken_results",
        "shaken_blocks",
        "pruned_tokens_saved",
        "shaken_tokens_saved",
        "estimated_tokens_saved",
    ],
    "additionalProperties": False,
    "properties": {
        "superseded_reads_pruned": {"type": "integer", "minimum": 0},
        "cache_protected_skips": {"type": "integer", "minimum": 0},
        "shaken_results": {"type": "integer", "minimum": 0},
        "shaken_blocks": {"type": "integer", "minimum": 0},
        "pruned_tokens_saved": {"type": "integer", "minimum": 0},
        "shaken_tokens_saved": {"type": "integer", "minimum": 0},
        "estimated_tokens_saved": {"type": "integer", "minimum": 0},
    },
}

_CUMULATIVE_SCHEMA: dict[str, object] = {
    "type": "object",
    "required": [
        "compaction_count",
        "manual_count",
        "threshold_count",
        "covered_bytes",
        "dropped_bytes",
        "replacement_bytes",
        "pre_prune",
    ],
    "additionalProperties": False,
    "properties": {
        "compaction_count": {"type": "integer", "minimum": 0},
        "manual_count": {"type": "integer", "minimum": 0},
        "threshold_count": {"type": "integer", "minimum": 0},
        "covered_bytes": {"type": "integer", "minimum": 0},
        "dropped_bytes": {"type": "integer", "minimum": 0},
        "replacement_bytes": {"type": "integer", "minimum": 0},
        "pre_prune": _PRE_PRUNE_SCHEMA,
    },
}

_STATE_SCHEMA: dict[str, object] = {
    "type": "object",
    "required": ["schema_version", "cursor_sequence", "last_projection", "cumulative"],
    "additionalProperties": False,
    "properties": {
        "schema_version": {"type": "integer", "enum": [SCHEMA_VERSION]},
        "cursor_sequence": {"type": "integer", "minimum": 0},
        "last_projection": {
            "type": ["object", "null"],
            "required": [
                "covered_from_sequence",
                "covered_to_sequence",
                "covered_bytes",
                "dropped_bytes",
                "summary_kind",
                "covered_events",
                "replacement_bytes",
                "reason",
                "pre_prune",
            ],
            "additionalProperties": False,
            "properties": {
                "covered_from_sequence": {"type": "integer", "minimum": 0},
                "covered_to_sequence": {"type": "integer", "minimum": 0},
                "covered_bytes": {"type": "integer", "minimum": 0},
                "dropped_bytes": {"type": "integer", "minimum": 0},
                "summary_kind": {"type": "string", "enum": ["model"]},
                "covered_events": {"type": "integer", "minimum": 0},
                "replacement_bytes": {"type": "integer", "minimum": 0},
                "reason": {"type": "string", "enum": ["threshold", "manual", "overflow"]},
                "pre_prune": _PRE_PRUNE_SCHEMA,
            },
        },
        "cumulative": _CUMULATIVE_SCHEMA,
    },
}


def create_plugin(config: Mapping[str, object] | None = None) -> Plugin:
    resolved = parse_compaction_config(config)
    cache = ContextStatsCache()
    return Plugin(
        commands=(
            create_compact_command(resolved, on_update=cache.invalidate),
            create_context_command(resolved, cache=cache),
            handoff_command,
        ),
        views=(create_context_view(resolved, cache=cache),),
        queries=(create_context_query(cache),),
        observer=FactObserver(
            partial(compaction_observer, config=resolved, on_update=cache.invalidate),
            kinds=("usage", "run_finished"),
        ),
        context_overflow=partial(compaction_overflow_handler, config=resolved, on_update=cache.invalidate),
        state=JsonState(version=SCHEMA_VERSION, schema=_STATE_SCHEMA),
        prepare_deactivate=prepare_compaction_deactivation,
        prepare_fork=prepare_compaction_fork,
        close=cache.clear,
    )
