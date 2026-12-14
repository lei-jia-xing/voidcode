"""Out-of-core benchmark and evaluation harness for VoidCode (modeled on OMP metaharness)."""

from .compaction_bench import run_compaction_checkpoint_bench
from .delegation_bench import run_delegation_live_bench, run_delegation_oracle_bench
from .discovery_bench import run_discovery_live_bench, run_discovery_oracle_bench
from .edit_bench import generate_edit_cases, run_edit_live_bench, run_edit_oracle_bench
from .ledger import EvalLedger, EvalRunRecord, ExperimentSummary, format_summary_table

__all__ = [
    "EvalLedger",
    "EvalRunRecord",
    "ExperimentSummary",
    "format_summary_table",
    "generate_edit_cases",
    "run_compaction_checkpoint_bench",
    "run_delegation_live_bench",
    "run_delegation_oracle_bench",
    "run_discovery_live_bench",
    "run_discovery_oracle_bench",
    "run_edit_live_bench",
    "run_edit_oracle_bench",
]
