"""Out-of-core benchmark and evaluation harness for VoidCode (modeled on OMP metaharness)."""

from .agent_e2e_bench import (
    ALL_E2E_CATEGORIES,
    AgentE2ETask,
    list_agent_e2e_tasks,
    run_agent_e2e_live_bench,
    run_agent_e2e_oracle_bench,
)
from .compaction_bench import run_compaction_checkpoint_bench
from .delegation_bench import run_delegation_live_bench, run_delegation_oracle_bench
from .discovery_bench import run_discovery_live_bench, run_discovery_oracle_bench
from .edit_bench import generate_edit_cases, run_edit_live_bench, run_edit_oracle_bench
from .harbor_agent import (
    ATIF_SCHEMA_VERSION,
    HarborAgentConfig,
    build_harbor_agent_class,
    build_install_command,
    build_run_command,
    build_voidcode_config_toml,
    export_atif_trajectory,
    session_events_to_atif,
)
from .ledger import EvalLedger, EvalRunRecord, ExperimentSummary, current_git_sha, format_summary_table
from .real_edit_bench import (
    REAL_EDIT_CATEGORIES,
    generate_real_edit_cases,
    run_real_edit_live_bench,
    run_real_edit_oracle_bench,
)
from .session_audit import SessionAuditReport, SessionHotspot, ToolAuditRow, audit_session_db, extract_tool_error_reason, format_session_audit

__all__ = [
    "ALL_E2E_CATEGORIES",
    "ATIF_SCHEMA_VERSION",
    "REAL_EDIT_CATEGORIES",
    "AgentE2ETask",
    "EvalLedger",
    "EvalRunRecord",
    "ExperimentSummary",
    "HarborAgentConfig",
    "SessionAuditReport",
    "SessionHotspot",
    "ToolAuditRow",
    "audit_session_db",
    "build_harbor_agent_class",
    "build_install_command",
    "build_run_command",
    "build_voidcode_config_toml",
    "current_git_sha",
    "export_atif_trajectory",
    "extract_tool_error_reason",
    "format_session_audit",
    "format_summary_table",
    "generate_edit_cases",
    "generate_real_edit_cases",
    "list_agent_e2e_tasks",
    "run_agent_e2e_live_bench",
    "run_agent_e2e_oracle_bench",
    "run_compaction_checkpoint_bench",
    "run_delegation_live_bench",
    "run_delegation_oracle_bench",
    "run_discovery_live_bench",
    "run_discovery_oracle_bench",
    "run_edit_live_bench",
    "run_edit_oracle_bench",
    "run_real_edit_live_bench",
    "run_real_edit_oracle_bench",
    "session_events_to_atif",
]
