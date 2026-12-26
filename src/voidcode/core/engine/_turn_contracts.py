"""Turn execution contracts: results, host protocols, and shared driver state."""

from __future__ import annotations

from collections.abc import Mapping
from contextlib import AbstractContextManager
from dataclasses import asdict, dataclass
from typing import TYPE_CHECKING, Literal, Protocol

from ...sdk._client_admission import AdmissionReceipt
from ...sdk.hooks import StopCause
from ...sdk.json_values import json_wire_object
from ...sdk.services import BudgetExhaustion
from ...sdk.services.model_query import StructuredQueryParseError
from .._snapshot_contracts import ToolSnapshot
from ..activation import Admission, ExecutionConfig
from ..cancellation import Cancellation
from ..commit_pipeline import CommitPipeline
from ..execution import _Execution
from ..storage.store import (
    SessionOverlayRecord,
    SessionStatus,
    SqliteStore,
)

if TYPE_CHECKING:
    from ..context_projection import ContextProjector
    from ..delegation import DelegationManager
    from .governance import ToolGovernance
    from .reload import ReloadManager
    from .session_reports import SessionReports
    from .tool_execution import ToolExecutionManager

MODEL_CONFIGURATION_GUIDANCE = 'no model configured or registered (set [model] model = "provider/model" in voidcode.toml)'

type CoreRunStatus = SessionStatus | Literal["queued"]


@dataclass(frozen=True, slots=True)
class CoreResult:
    session_id: str
    run_id: str
    revision_id: str
    status: CoreRunStatus
    output: str | None = None
    error: str | None = None
    pending_approval: Mapping[str, object] | None = None
    pending_composition: Mapping[str, object] | None = None
    pending_ask: Mapping[str, object] | None = None
    stop_cause: StopCause | None = None
    budget_exhaustion: BudgetExhaustion | None = None
    admission: AdmissionReceipt | None = None
    settled_sequence: int | None = None
    output_data: Mapping[str, object] | None = None
    output_parse_error: StructuredQueryParseError | None = None

    def as_payload(self) -> dict[str, object]:
        payload: dict[str, object] = {
            "session_id": self.session_id,
            "run_id": None if self.status == "queued" else self.run_id,
            "revision_id": self.revision_id,
            "status": self.status.value if isinstance(self.status, SessionStatus) else self.status,
            "output": self.output,
            "error": self.error,
            "pending_approval": None if self.pending_approval is None else json_wire_object(self.pending_approval),
        }
        if self.pending_composition is not None:
            payload["pending_composition"] = json_wire_object(self.pending_composition)
        if self.pending_ask is not None:
            payload["pending_ask"] = json_wire_object(self.pending_ask)
        if self.stop_cause is not None:
            payload["stop_cause"] = self.stop_cause
        if self.budget_exhaustion is not None:
            payload["budget_exhaustion"] = asdict(self.budget_exhaustion)
        if self.admission is not None:
            payload["admission"] = self.admission.as_payload()
        if self.settled_sequence is not None:
            payload["settled_sequence"] = self.settled_sequence
        if self.output_data is not None:
            payload["output_data"] = json_wire_object(self.output_data)
        if self.output_parse_error is not None:
            payload["output_parse_error"] = self.output_parse_error.as_payload()
        return payload


class TurnExecutionSnapshot(ToolSnapshot, Protocol):
    @property
    def config(self) -> ExecutionConfig: ...
    @property
    def admission(self) -> Admission | None: ...


class TurnExecutionHost(Protocol):
    @property
    def context_projection(self) -> ContextProjector: ...

    @property
    def governance(self) -> ToolGovernance: ...

    @property
    def tool_execution(self) -> ToolExecutionManager: ...

    @property
    def commit_pipeline(self) -> CommitPipeline: ...

    @property
    def revision_id(self) -> str: ...
    @property
    def default_abort(self) -> Cancellation: ...
    def active_abort(self, session_id: str) -> Cancellation | None: ...
    @property
    def snapshot(self) -> TurnExecutionSnapshot: ...
    def now_ms(self) -> int: ...

    def dispatch(self, description: str) -> AbstractContextManager[TurnExecutionSnapshot]: ...
    def validate_model_target(self, model: str, *, snapshot: TurnExecutionSnapshot | None = None) -> tuple[str, str]: ...
    def session_overlay_records(self, session_id: str) -> tuple[SessionOverlayRecord, ...]: ...
    def session_read_only(self, session_id: str) -> bool: ...
    @property
    def reload_manager(self) -> ReloadManager | None: ...
    @property
    def reports(self) -> SessionReports: ...
    def cancel_pending_continuations(self, session_id: str, reason: str) -> None: ...
    @property
    def delegation(self) -> DelegationManager: ...
    def merge_user_followups(self, execution: _Execution) -> int: ...
    def settle_unsettled_dispatches(self, execution: _Execution) -> None: ...
    def measured_run_elapsed_fields(self, execution: _Execution, *, now_ms: int) -> dict[str, int]: ...
    @property
    def store(self) -> SqliteStore: ...
