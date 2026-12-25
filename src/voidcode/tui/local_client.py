"""In-process client for a locally owned core.

Same typed surface as :class:`CoreRpcClient`, but every call is a direct
``Core`` invocation in this process: no socket, no HTTP framing, no JSON
round-trip. Errors arrive as ``CoreClientError`` with the transport's
``(status, code)`` refusal. The TUI distinguishes the arms only through the
capabilities each one declares.
"""

from __future__ import annotations

import asyncio
import os
from collections.abc import AsyncGenerator, Callable, Mapping
from concurrent.futures import ThreadPoolExecutor
from typing import TYPE_CHECKING, Literal

from voidcode import __version__
from voidcode.capabilities.files.path_queries import PATH_COMPLETION_QUERY
from voidcode.core.storage.store import SessionStatus
from voidcode.core.transcript import transcript_entry
from voidcode.maintenance import collect_state_garbage, inspect_prune_plan
from voidcode.projections.rewind import prepare_branch_summary
from voidcode.projections.session import show_session
from voidcode.sdk._client_common import (
    CoreClientError,
    HealthModel,
    HealthStatus,
    SessionRow,
    SessionSearchHit,
    StreamEvent,
    validated_session_id,
)
from voidcode.sdk._client_frames import (
    ErrorFrame,
    EventFrame,
    HeadFrame,
    SessionFrame,
)
from voidcode.sdk._client_protocol import (
    ClientCapabilities,
    ClientCapability,
    SessionClient,
)
from voidcode.sdk._client_rewind_models import (
    RewindPlanReceipt,
    RewindPoint,
    RewindReceipt,
)
from voidcode.sdk._client_run_models import (
    ApprovalPolicyListReceipt,
    CancelReceipt,
    FollowupListReceipt,
    FollowupWithdrawReceipt,
    ResumeSpec,
    RunResult,
    RunSpec,
)
from voidcode.sdk._client_stream import StreamCancellation, StreamStopped, wait_stream_operation
from voidcode.sdk.commands import (
    CommandCatalog,
    CommandInputSnapshot,
    CommandResult,
)
from voidcode.sdk.maintenance import PrunePlan, StateGcPlan
from voidcode.sdk.resources import ResourceContractError, ResourceUnavailable, ResourceUnsupported
from voidcode.sdk.services import (
    ArtifactPage,
    ContinuationResult,
    QueryContractError,
    QueryUnavailable,
    SessionUsageReport,
)
from voidcode.sdk.trace import SessionTraceReport
from voidcode.sdk.transcript import ContextHistory, TranscriptPage
from voidcode.sdk.views import ViewsSnapshot
from voidcode.transport.projection import (
    FOLLOW_TAIL_LIMIT,
    LAUNCH_PROTOCOL_VERSION,
    core_error_status,
    model_payload,
    resolve_head_stream_start,
    safe_projection_error,
)

if TYPE_CHECKING:
    from pathlib import Path

    from voidcode.core.engine import Core, CoreResult
    from voidcode.core.storage.store import StoredEvent

#: Idle wake cadence for follow streams: cancel/close recheck only. Commits
#: notify immediately; this timer never drives data (and backstops missed wakes).
_FOLLOW_WAIT_TIMEOUT = 5.0

#: Private pool for commit waits only: asyncio.run shuts down the default
#: executor on stream teardown, so waits stay isolated here and wake
#: immediately via StreamCancellation on_close / Core.close() notify_commit().
_COMMIT_WAIT_POOL = ThreadPoolExecutor(thread_name_prefix="voidcode-commit-wait")


class CoreLocalClient(SessionClient):
    """Direct client for a core owned by this process."""

    #: Embedded core: local workspace shortening and workspace-config rewriting
    #: via ``/model``/``/effort`` workspace-config rewriting are available.
    capabilities = ClientCapabilities(frozenset({ClientCapability.EMBEDDED, ClientCapability.MODEL_SWITCH, ClientCapability.THINKING_SWITCH}))

    def __init__(self, core: Core, *, workspace: Path) -> None:
        self._core = core
        self._workspace = str(workspace)

    def close(self) -> None:
        """The core is owned by the caller; there is nothing to close."""

    def __enter__(self) -> CoreLocalClient:
        return self

    def __exit__(self, *args: object) -> None:
        self.close()

    def _call[T](self, fn: Callable[[], T]) -> T:
        try:
            return fn()
        except Exception as exc:
            raise self._refusal(exc) from None

    def _refusal(self, error: Exception) -> CoreClientError:
        status, code = core_error_status(error)
        if status == 500:
            return CoreClientError("internal server error", status_code=status, code=code)
        return CoreClientError(str(error), status_code=status, code=code)

    def _validated(self, session_id: str) -> str:
        try:
            return validated_session_id(session_id)
        except ValueError as exc:
            raise CoreClientError(str(exc), status_code=400, code="invalid_params") from None

    @staticmethod
    def _run_result(result: CoreResult) -> RunResult:
        raw_status = result.status.value if isinstance(result.status, SessionStatus) else result.status
        if raw_status not in ("completed", "waiting", "failed", "interrupted", "queued"):
            raise ValueError(f"unexpected run status: {raw_status}")
        return RunResult(
            session_id=result.session_id,
            run_id=result.run_id,
            revision_id=result.revision_id,
            status=raw_status,
            output=result.output,
            error=result.error,
            pending_approval=result.pending_approval,
            pending_ask=result.pending_ask,
            pending_composition=result.pending_composition,
            stop_cause=result.stop_cause,
            budget_exhaustion=result.budget_exhaustion,
        )

    @staticmethod
    def _stream_event(session_id: str, event: StoredEvent) -> StreamEvent:
        return StreamEvent(
            session_id=session_id,
            sequence=event.sequence,
            type=event.event_type,
            run_id=event.run_id,
            revision_id=event.revision_id,
            source=event.source,
            actor=event.actor,
            payload=event.payload,
            transcript=transcript_entry(event),
        )

    def model_missing_for(self, session_id: str) -> bool:
        """Read admitted state, including session model overrides, without starting a turn."""
        self._validated(session_id)
        return self._call(
            lambda: (
                self._core.config.model is None
                and not any(record.model_override is not None for record in self._core.session_overlay_records(session_id))
            )
        )

    def health(self) -> HealthStatus:
        config = self._core.config
        model = model_payload(raw=config.model, configured_effort=config.reasoning_effort)
        return HealthStatus(
            status="ok",
            stage="serving",
            pid=os.getpid(),
            workspace=self._workspace,
            revision_id=self._core.revision_id,
            launch_protocol=LAUNCH_PROTOCOL_VERSION,
            core_version=__version__,
            generation=1,
            active_upgrade=None,
            model=HealthModel.from_payload(model),
        )

    def command_catalog(self) -> CommandCatalog:
        return self._call(self._core.command_catalog)

    def list_sessions(self, limit: int = 100, *, include_archived: bool = False) -> list[SessionRow]:
        return list(self._call(lambda: self._core.sessions(limit=limit, include_archived=include_archived)))

    def search_sessions(self, query: str, *, limit: int = 20, include_archived: bool = False) -> list[SessionSearchHit]:
        return list(self._call(lambda: self._core.search_sessions(query, limit=limit, include_archived=include_archived)))

    def create_session(self, session_id: str | None = None) -> SessionRow:
        if session_id is not None:
            if not session_id:
                raise CoreClientError("session_id must be a non-empty string", status_code=400, code="invalid_params")
            self._validated(session_id)
        record = self._call(lambda: self._core.create_session(session_id))
        return self._call(lambda: self._core.session_row(record.session_id))

    def set_session_archived(self, session_id: str, *, archived: bool) -> SessionRow:
        session_id = self._validated(session_id)
        self._call(lambda: self._core.set_session_archived(session_id, archived=archived))
        return self._call(lambda: self._core.session_row(session_id))

    def session_prune_plan(self, session_id: str) -> PrunePlan:
        session_id = self._validated(session_id)

        def _inspect() -> PrunePlan:
            self._core.ensure_open()
            return inspect_prune_plan(self._core.store.path, workspace=str(self._core.workspace), session_id=session_id)

        return self._call(_inspect)

    def state_gc_plan(self, *, spool_age_days: int | None = None) -> StateGcPlan:
        def _inspect() -> StateGcPlan:
            self._core.ensure_open()
            return collect_state_garbage(self._core.state_dir, spool_age_days=spool_age_days)

        return self._call(_inspect)

    def rewind_points(self, session_id: str) -> tuple[RewindPoint, ...]:
        self._validated(session_id)
        return self._call(lambda: self._core.rewind_points(session_id))

    def rewind_plan(
        self,
        session_id: str,
        *,
        before_sequence: int | None = None,
        through_sequence: int | None = None,
    ) -> RewindPlanReceipt:
        self._validated(session_id)
        return self._call(
            lambda: self._core.rewind_plan(
                session_id,
                before_sequence=before_sequence,
                through_sequence=through_sequence,
            )
        )

    def rewind(
        self,
        session_id: str,
        *,
        before_sequence: int | None = None,
        through_sequence: int | None = None,
        new_session_id: str | None = None,
        carry_summary: bool = False,
        branch_summary: str | None = None,
    ) -> RewindReceipt:
        self._validated(session_id)
        if new_session_id is not None:
            if not new_session_id:
                raise CoreClientError("new_session_id must be a non-empty string", status_code=400, code="invalid_params")
            self._validated(new_session_id)

        def _rewind() -> RewindReceipt:
            effective_summary = prepare_branch_summary(
                self._core,
                session_id,
                before_sequence=before_sequence,
                through_sequence=through_sequence,
                carry_summary=carry_summary,
                branch_summary=branch_summary,
            )
            return self._core.rewind_session(
                session_id,
                before_sequence=before_sequence,
                through_sequence=through_sequence,
                new_session_id=new_session_id,
                branch_summary=effective_summary,
            )

        return self._call(_rewind)

    def resolve_session(self, reference: str, *, include_archived: bool = True) -> SessionRow:
        self._validated(reference)
        return self._call(lambda: self._core.resolve_session(reference, include_archived=include_archived))

    def get_session(self, session_id: str) -> SessionRow:
        self._validated(session_id)
        return self._call(lambda: self._core.session_row(session_id))

    def show(self, session_id: str, events: bool = False) -> Mapping[str, object]:
        self._validated(session_id)
        return self._call(lambda: show_session(self._core, session_id, events=events))

    def run(self, session_id: str, spec: RunSpec) -> RunResult:
        self._validated(session_id)
        result = self._call(
            lambda: self._core.run(
                spec.prompt,
                session_id=session_id,
                max_steps=spec.max_steps,
                root_action_budget=spec.root_action_budget,
                images=spec.images,
                interaction=spec.interaction,
            )
        )
        return self._run_result(result)

    def resume(
        self,
        session_id: str,
        spec: ResumeSpec | None = None,
    ) -> RunResult:
        self._validated(session_id)
        active = spec or ResumeSpec()
        result = self._call(lambda: self._core.resume(session_id, active))
        return self._run_result(result)

    def answer_ask(
        self,
        session_id: str,
        request_id: str,
        values: Mapping[str, object],
        *,
        expected_revision: str,
    ) -> RunResult:
        self._validated(session_id)
        result = self._call(
            lambda: self._core.answer_ask(
                session_id,
                request_id,
                values,
                expected_revision=expected_revision,
            )
        )
        return self._run_result(result)

    def cancel_ask(
        self,
        session_id: str,
        request_id: str,
        *,
        expected_revision: str,
    ) -> RunResult:
        self._validated(session_id)
        result = self._call(
            lambda: self._core.cancel_ask(
                session_id,
                request_id,
                expected_revision=expected_revision,
            )
        )
        return self._run_result(result)

    def approval_policy_status(self, session_id: str) -> ApprovalPolicyListReceipt:
        self._validated(session_id)
        return self._call(lambda: self._core.approval_policy_status(session_id))

    def revoke_approval_policy(self, session_id: str, rule_id: str) -> bool:
        self._validated(session_id)
        return self._call(lambda: self._core.revoke_approval_policy(session_id, rule_id))

    def _validate_command_request(self, session_id: str, name: str, expected_revision: str) -> None:
        self._validated(session_id)
        if not name or "/" in name or "\0" in name or len(name) > 128:
            raise CoreClientError(
                "command name must be a non-empty string without '/' or NUL within 128 characters",
                status_code=400,
                code="invalid_params",
            )
        if not expected_revision:
            raise CoreClientError("expected_revision must be the revision the client displayed", status_code=400, code="invalid_params")

    def command_input(
        self, session_id: str, name: str, expected_revision: str, *, arguments: Mapping[str, object] | None = None
    ) -> CommandInputSnapshot:
        self._validate_command_request(session_id, name, expected_revision)
        return self._call(lambda: self._core.command_input(session_id, name, expected_revision=expected_revision, arguments=arguments))

    def invoke_command(
        self,
        session_id: str,
        name: str,
        arguments: Mapping[str, object] | None = None,
        expected_revision: str = "",
    ) -> CommandResult:
        self._validate_command_request(session_id, name, expected_revision)
        return self._call(lambda: self._core.invoke_command(session_id, name, dict(arguments or {}), expected_revision=expected_revision))

    def confirm(
        self,
        session_id: str,
        request_id: str,
        decision: Literal["allow", "deny"],
        expected_revision: str = "",
    ) -> CommandResult:
        self._validated(session_id)
        if decision not in ("allow", "deny"):
            raise CoreClientError("decision must be 'allow' or 'deny'", status_code=400, code="invalid_params")
        if not expected_revision:
            raise CoreClientError("expected_revision must be the revision the client displayed", status_code=400, code="invalid_params")
        return self._call(lambda: self._core.confirm_action(session_id, request_id, decision, expected_revision=expected_revision))

    def views(self, session_id: str) -> ViewsSnapshot:
        self._validated(session_id)
        return self._call(lambda: self._core.plugin_views(session_id))

    def complete_paths(self, session_id: str, request: Mapping[str, object]) -> Mapping[str, object] | None:
        """Ask this runtime's files query; query failures stay typed."""
        self._validated(session_id)
        try:
            return self._core.plugin_query(session_id, PATH_COMPLETION_QUERY, dict(request))
        except QueryUnavailable, QueryContractError:
            raise
        except Exception as exc:
            raise self._refusal(exc) from None

    def complete_resources(self, session_id: str, query: str, *, limit: int = 50) -> Mapping[str, object]:
        """List session-scoped ``@local://``, ``@artifact://``, or ``@skill://`` candidates."""
        self._validated(session_id)
        try:
            return self._core.complete_resources(session_id, query, limit=limit).as_payload()
        except ResourceUnavailable, ResourceUnsupported, ResourceContractError:
            raise
        except Exception as exc:
            raise self._refusal(exc) from None

    def preview_resource(self, session_id: str, uri: str) -> Mapping[str, object] | None:
        """Read one compact preview for a highlighted ``@`` resource candidate."""
        self._validated(session_id)
        try:
            preview = self._core.preview_resource(session_id, uri)
            return None if preview is None else preview.as_payload()
        except ResourceUnavailable, ResourceUnsupported, ResourceContractError:
            raise
        except Exception as exc:
            raise self._refusal(exc) from None

    def drain(self, session_id: str, *, limit: int = 10) -> list[ContinuationResult]:
        self._validated(session_id)
        return list(self._call(lambda: self._core.drain_continuations(session_id, limit=limit)))

    def usage(self, session_id: str, *, since_sequence: int = 0, until_sequence: int | None = None) -> SessionUsageReport:
        self._validated(session_id)
        return self._call(lambda: self._core.reports.usage(session_id, since_sequence=since_sequence, until_sequence=until_sequence))

    def trace(
        self,
        session_id: str,
        *,
        since_sequence: int = 0,
        until_sequence: int | None = None,
        include_children: bool = True,
    ) -> SessionTraceReport:
        self._validated(session_id)
        return self._call(
            lambda: self._core.reports.trace(
                session_id,
                since_sequence=since_sequence,
                until_sequence=until_sequence,
                include_children=include_children,
            )
        )

    def cancel(self, session_id: str) -> CancelReceipt:
        self._validated(session_id)
        accepted = self._call(lambda: self._core.cancel_session(session_id, reason=f"local cancel for session {session_id}"))
        return CancelReceipt(session_id=session_id, cancellation_requested=bool(accepted))

    def list_followups(self, session_id: str) -> FollowupListReceipt:
        self._validated(session_id)
        return self._call(lambda: self._core.list_followups(session_id))

    def withdraw_followup(self, session_id: str, continuation_id: str, expected_revision: str = "") -> FollowupWithdrawReceipt:
        self._validated(session_id)
        if not isinstance(continuation_id, str) or not continuation_id.strip() or "\0" in continuation_id:
            raise CoreClientError("continuation_id must be nonempty text without NUL", status_code=400, code="invalid_params")
        if not expected_revision:
            raise CoreClientError("expected_revision must be the revision the client displayed", status_code=400, code="invalid_params")
        return self._call(lambda: self._core.withdraw_followup(session_id, continuation_id, expected_revision=expected_revision))

    def transcript(self, session_id: str, *, after_sequence: int = 0, limit: int = 100) -> TranscriptPage:
        self._validated(session_id)
        return self._call(lambda: self._core.transcript_page(session_id, after_sequence=after_sequence, limit=limit))

    def context_history(self, session_id: str, *, limit: int = 100) -> ContextHistory:
        self._validated(session_id)
        return self._call(lambda: self._core.context_history(session_id, limit=limit))

    async def events_stream(
        self,
        session_id: str,
        after_sequence: int = 0,
        *,
        follow: bool = True,
        cancel: StreamCancellation | None = None,
        tail_limit: int | None = None,
    ) -> AsyncGenerator[SessionFrame]:
        if cancel is not None and cancel.is_closed:
            return
        self._validated(session_id)
        if tail_limit is not None and (type(tail_limit) is not int or tail_limit < 1):
            raise ValueError("tail_limit must be a positive integer or null")
        stopped = cancel.attach(asyncio.get_running_loop(), on_close=self._core.notify_commit) if cancel is not None else None
        try:
            if cancel is not None and cancel.is_closed:
                return
            row = await wait_stream_operation(asyncio.to_thread(self.get_session, session_id), stopped)
            initial: list[StreamEvent] = []
            generation = self._core.commit_generation
            cursor, hydration = await wait_stream_operation(
                asyncio.to_thread(resolve_head_stream_start, self._core, session_id, after_sequence=after_sequence, tail_limit=tail_limit),
                stopped,
            )
            while True:
                chunk = await wait_stream_operation(
                    asyncio.to_thread(self._core.events_after, session_id, after_sequence=cursor, limit=FOLLOW_TAIL_LIMIT), stopped
                )
                if not chunk:
                    break
                for event in chunk:
                    try:
                        initial.append(self._stream_event(session_id, event))
                    except Exception as exc:
                        yield ErrorFrame(session_id=session_id, error=safe_projection_error(event, exc))
                        return
                cursor = chunk[-1].sequence
                if len(chunk) < FOLLOW_TAIL_LIMIT:
                    break
            if cancel is not None and cancel.is_closed:
                return
            yield HeadFrame(session=row, events=tuple(initial), hydration=hydration)
            if not follow:
                return
            loop = asyncio.get_running_loop()
            while True:
                if cancel is not None and cancel.is_closed:
                    return
                try:
                    generation = await wait_stream_operation(
                        loop.run_in_executor(_COMMIT_WAIT_POOL, self._core.wait_for_commit, generation, _FOLLOW_WAIT_TIMEOUT), stopped
                    )
                except asyncio.CancelledError:
                    # The caller owns cancellation; wake any already-running commit wait.
                    self._core.notify_commit()
                    raise
                while True:
                    try:
                        pending = await wait_stream_operation(
                            asyncio.to_thread(self._core.events_after, session_id, after_sequence=cursor, limit=FOLLOW_TAIL_LIMIT), stopped
                        )
                    except StreamStopped:
                        return
                    except Exception as exc:
                        yield ErrorFrame(session_id=session_id, error=f"event read failed: {type(exc).__name__}")
                        return
                    if not pending:
                        break
                    for event in pending:
                        try:
                            frame = EventFrame(session_id=session_id, event=self._stream_event(session_id, event))
                        except Exception as exc:
                            yield ErrorFrame(session_id=session_id, error=safe_projection_error(event, exc))
                            return
                        cursor = event.sequence
                        if cancel is not None and cancel.is_closed:
                            return
                        yield frame
                        if cancel is not None and cancel.is_closed:
                            return
                    if len(pending) < FOLLOW_TAIL_LIMIT:
                        break
        except StreamStopped:
            return
        finally:
            if cancel is not None and stopped is not None:
                cancel.detach(stopped)

    def read_artifact(self, sha256: str, *, offset: int = 0, limit: int = 65536) -> ArtifactPage:
        return self._call(lambda: self._core.read_artifact(sha256, offset=offset, limit=limit))
