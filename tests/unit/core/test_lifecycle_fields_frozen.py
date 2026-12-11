"""CoreLifecycle's declared field set is frozen.

The engine migration dissolved every cluster mixin into manager objects; the
lifecycle base keeps only the shared facade state those managers legitimately
borrow through their Host protocols. New shared state belongs in a manager,
not here. Adding a field below is a deliberate, visible decision: update this
set and say why the state cannot live in a manager.
"""

from __future__ import annotations

from voidcode.core.engine._lifecycle import CoreLifecycle

_FROZEN_FIELDS = frozenset(
    {
        "_abort",
        "_activating_thread",
        "_activation",
        "_activation_manager",
        "_activation_requested",
        "_active_calls",
        "_active_dispatch_threads",
        "_admits",
        "_artifacts",
        "_background",
        "_background_execution",
        "_background_started",
        "_background_workers",
        "_calls_lock",
        "_cancellations",
        "_clock",
        "_closed",
        "_command_runtime",
        "_commit_cond",
        "_commit_generation",
        "_commit_pipeline",
        "_config_filename",
        "_context_projection",
        "_continuation_scheduler",
        "_deferred_cancellation",
        "_delegation",
        "_fact_delivery",
        "_followup",
        "_foreground_composition",
        "_governance",
        "_interactive_ask",
        "_model_query",
        "_process_host",
        "_projection",
        "_resources",
        "_run_coordinator",
        "_session_locks",
        "_session_locks_guard",
        "_session_reads",
        "_session_rewind",
        "_shutdown_event",
        "_snapshot",
        "_state_dir",
        "_tool_execution",
        "_turn_driver",
        "_wakeups",
        "_workspace_lease",
        "auto_drain",
        "store",
        "workspace",
    }
)


def test_core_lifecycle_field_set_is_frozen() -> None:
    declared = frozenset(CoreLifecycle.__annotations__)
    assert declared == _FROZEN_FIELDS, (
        f"CoreLifecycle fields changed: added={sorted(declared - _FROZEN_FIELDS)} "
        f"removed={sorted(_FROZEN_FIELDS - declared)}. New shared state belongs in a "
        "manager; update this freeze set only deliberately."
    )
