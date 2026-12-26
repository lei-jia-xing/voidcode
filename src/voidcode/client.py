"""Async ownership and session handles over the one local/RPC transport contract."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator, AsyncIterator, Callable, Mapping
from concurrent.futures import ThreadPoolExecutor
from contextlib import AbstractContextManager, asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from types import TracebackType
from typing import Literal, Self, cast

from .sdk._client_admission import AdmissionReceipt, QueuedAdmission, RunAdmission
from .sdk._client_common import ClientError, HealthStatus, SessionRow, SessionSearchHit, StreamEvent
from .sdk._client_frames import ErrorFrame, EventFrame, HeadFrame, RestartFrame, SessionFrame
from .sdk._client_protocol import SessionTransport
from .sdk._client_rewind_models import RewindPlanReceipt, RewindPoint, RewindReceipt
from .sdk._client_run_models import (
    ApprovalDecision,
    ApprovalPolicyListReceipt,
    CancelReceipt,
    FollowupListReceipt,
    FollowupWithdrawReceipt,
    ResumeSpec,
    RootActionExtension,
    RunCancelReceipt,
    RunResult,
    RunSpec,
)
from .sdk._client_stream import StreamCancellation
from .sdk.codec import decode_provider_result
from .sdk.commands import CommandCatalog, CommandInputSnapshot, CommandResult
from .sdk.maintenance import PrunePlan, StateGcPlan
from .sdk.services import ArtifactPage, ContinuationResult, SessionUsageReport
from .sdk.trace import SessionTraceReport
from .sdk.transcript import ContextHistory, TranscriptPage
from .sdk.views import ViewsSnapshot


async def _settle[T](future: asyncio.Future[T]) -> T:
    """Finish owned cleanup even if the caller receives further cancellation."""
    while not future.done():
        try:
            await asyncio.shield(future)
        except asyncio.CancelledError:
            continue
    return future.result()


class Client:
    """One async client context, local or remote, with bound session handles.

    Cancelling an operation's await does not cancel or retry the underlying
    operation. Use Session.cancel to request a run stop explicitly; closing
    this context stops its observers and drains in-flight operations.
    """

    def __init__(self, context: AbstractContextManager[SessionTransport]) -> None:
        self._context = context
        self._transport: SessionTransport | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._operations: set[asyncio.Future[object]] = set()
        self._streams: set[SessionEvents] = set()
        self._control = ThreadPoolExecutor(max_workers=2, thread_name_prefix="voidcode-sdk-control")
        self._closed = False
        self._close_task: asyncio.Task[None] | None = None
        self._open_task: asyncio.Task[None] | None = None

    @classmethod
    def local(cls, workspace: Path | str, *, state_dir: Path | str | None = None) -> Self:
        """Own a workspace core for the duration of an async context."""
        from ._session_transport import open_session_transport

        return cls(open_session_transport(workspace=Path(workspace), state_dir=None if state_dir is None else Path(state_dir)))

    @classmethod
    def remote(cls, url: str, *, token: str | None = None) -> Self:
        """Connect to the same typed operations over a server's RPC transport."""
        from ._session_transport import open_session_transport

        return cls(open_session_transport(server_url=url, token=token))

    async def _open(self) -> None:
        try:
            self._transport = await asyncio.to_thread(self._context.__enter__)
        except Exception as exc:
            if isinstance(exc, ClientError):
                raise
            raise ClientError(str(exc), code="open_failed") from exc

    async def __aenter__(self) -> Self:
        if self._loop is not None or self._closed:
            raise ClientError("client contexts may be entered only once", code="client_closed")
        self._loop = asyncio.get_running_loop()
        self._open_task = asyncio.create_task(self._open())
        try:
            await asyncio.shield(self._open_task)
        except asyncio.CancelledError:
            # The open worker may acquire the core after the caller is
            # cancelled. Own the close task until acquisition and release finish.
            await _settle(self._start_close())
            raise
        except Exception:
            await self.close()
            raise
        self._active()
        return self

    async def __aexit__(self, exc_type: type[BaseException] | None, exc: BaseException | None, tb: TracebackType | None) -> None:
        await self.close()

    def _check_loop(self) -> None:
        if self._loop is not None:
            try:
                loop = asyncio.get_running_loop()
            except RuntimeError:
                loop = None
            if self._loop is not loop:
                raise ClientError("client belongs to another event loop", code="client_wrong_loop")

    def _active(self) -> SessionTransport:
        if self._closed or self._transport is None:
            raise ClientError("client is not open", code="client_closed")
        self._check_loop()
        return self._transport

    def _completed(self, operation: asyncio.Future[object]) -> None:
        self._operations.discard(operation)
        if not operation.cancelled():
            operation.exception()

    def _submit[T](self, fn: Callable[[SessionTransport], T], *, control: bool = False) -> asyncio.Future[T]:
        transport = self._active()
        if control:
            # A stop request must not queue behind long-running model calls
            # occupying the loop's default executor.
            operation = asyncio.get_running_loop().run_in_executor(self._control, fn, transport)
        else:
            operation = asyncio.create_task(asyncio.to_thread(fn, transport))
        owned = cast(asyncio.Future[object], operation)
        self._operations.add(owned)
        owned.add_done_callback(self._completed)
        return operation

    async def _invoke[T](self, fn: Callable[[SessionTransport], T], *, control: bool = False) -> T:
        return await asyncio.shield(self._submit(fn, control=control))

    async def _finish_close(self) -> None:
        try:
            if self._open_task is not None:
                await asyncio.gather(self._open_task, return_exceptions=True)
            await asyncio.gather(*(stream.aclose() for stream in tuple(self._streams)), return_exceptions=True)
            await asyncio.gather(*tuple(self._operations), return_exceptions=True)
            if self._transport is not None:
                await asyncio.to_thread(self._context.__exit__, None, None, None)
        finally:
            self._transport = None
            self._control.shutdown(wait=False)

    def _start_close(self) -> asyncio.Task[None]:
        if self._close_task is None:
            if self._loop is None:
                self._loop = asyncio.get_running_loop()
            self._closed = True
            self._close_task = asyncio.create_task(self._finish_close())
        return self._close_task

    async def close(self) -> None:
        """Stop owned observation and drain calls before releasing the transport."""
        self._check_loop()
        task = self._start_close()
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            await _settle(task)
            raise

    async def health(self) -> HealthStatus:
        return await self._invoke(lambda t: t.health())

    async def command_catalog(self) -> CommandCatalog:
        return await self._invoke(lambda t: t.command_catalog())

    async def list_sessions(self, limit: int = 100, *, include_archived: bool = False) -> list[SessionRow]:
        return await self._invoke(lambda t: t.list_sessions(limit, include_archived=include_archived))

    async def search_sessions(self, query: str, *, limit: int = 20, include_archived: bool = False) -> list[SessionSearchHit]:
        return await self._invoke(lambda t: t.search_sessions(query, limit=limit, include_archived=include_archived))

    async def create_session(self, session_id: str | None = None) -> Session:
        """Create a fresh session and return its handle."""
        row = await self._invoke(lambda t: t.create_session(session_id))
        return Session(self, row.session_id)

    async def session(self, reference: str, *, include_archived: bool = True) -> Session:
        """Resolve an existing exact ID or unique prefix; never create a session."""
        row = await self._invoke(lambda t: t.resolve_session(reference, include_archived=include_archived))
        return Session(self, row.session_id)

    async def read_artifact(self, sha256: str, *, offset: int = 0, limit: int = 65536) -> ArtifactPage:
        return await self._invoke(lambda t: t.read_artifact(sha256, offset=offset, limit=limit))

    async def state_gc_plan(self, *, spool_age_days: int | None = None) -> StateGcPlan:
        return await self._invoke(lambda t: t.state_gc_plan(spool_age_days=spool_age_days))


class Session:
    """A handle to an existing durable session owned by an open Client."""

    def __init__(self, client: Client, session_id: str) -> None:
        self._client = client
        self._id = session_id

    @property
    def id(self) -> str:
        return self._id

    async def info(self) -> SessionRow:
        return await self._client._invoke(lambda t: t.get_session(self.id))

    async def run(self, prompt: str | RunSpec) -> RunResult:
        """Run plain text or an advanced request in this existing session."""
        self._client._active()
        try:
            spec = prompt if isinstance(prompt, RunSpec) else RunSpec(prompt)
        except ValueError as exc:
            raise ClientError(str(exc), status_code=400, code="invalid_params") from None
        return await self._client._invoke(lambda t: t.run(self.id, spec))

    async def start(self, prompt: str | RunSpec) -> RunHandle | QueuedSubmission:
        """Wait for an exact durable admission, not for model execution to finish."""
        self._client._active()
        try:
            spec = prompt if isinstance(prompt, RunSpec) else RunSpec(prompt)
        except ValueError as exc:
            raise ClientError(str(exc), status_code=400, code="invalid_params") from None
        loop = asyncio.get_running_loop()
        admitted: asyncio.Future[AdmissionReceipt] = loop.create_future()
        settled: asyncio.Future[RunResult] = loop.create_future()

        def observe(update: AdmissionReceipt | RunResult) -> None:
            def deliver() -> None:
                if isinstance(update, RunResult):
                    if not settled.done():
                        settled.set_result(update)
                elif not admitted.done():
                    admitted.set_result(update)

            try:
                loop.call_soon_threadsafe(deliver)
            except RuntimeError:
                pass  # observer gone; the committed run still has an owner

        operation = self._client._submit(lambda t: t.run(self.id, spec, on_update=observe))

        def completed(call: asyncio.Future[RunResult]) -> None:
            if settled.done():
                return
            if call.cancelled():
                settled.cancel()
            elif error := call.exception():
                settled.set_exception(error)
            else:
                settled.set_result(call.result())

        operation.add_done_callback(completed)
        settled.add_done_callback(lambda future: future.exception() if not future.cancelled() else None)
        await asyncio.wait((admitted, operation), return_when=asyncio.FIRST_COMPLETED)
        receipt = admitted.result() if admitted.done() else operation.result().admission
        if receipt is None or receipt.session_id != self.id:
            raise ClientError("run call did not report its own durable admission", code="outcome_unknown")
        if isinstance(receipt, QueuedAdmission):
            return QueuedSubmission(self, receipt)
        return RunHandle(self, receipt, settled)

    async def _admission_event(self, receipt: AdmissionReceipt) -> StreamEvent:
        if receipt.session_id != self.id:
            raise ClientError("admission receipt belongs to another session", status_code=400, code="invalid_params")
        async with self.events(after_sequence=receipt.sequence - 1, follow=False) as frames:
            async for frame in frames:
                for event in _frame_events(frame):
                    if event.sequence == receipt.sequence and event.revision_id == receipt.revision_id:
                        return event
                    break
                break
        raise ClientError("admission does not match durable history", status_code=404, code="unknown_run")

    async def attach_run(self, receipt: RunAdmission) -> RunHandle:
        """Verify a previously saved receipt against its exact committed user event."""
        event = await self._admission_event(receipt)
        if event.run_id != receipt.run_id or event.type != "core.user_message" or event.payload.get("trigger") != "user":
            raise ClientError("run admission does not match durable history", status_code=404, code="unknown_run")
        return RunHandle(self, receipt, None)

    async def attach_queued(self, receipt: QueuedAdmission) -> QueuedSubmission:
        """Verify a saved queue receipt; only a still-pending input can be withdrawn."""
        event = await self._admission_event(receipt)
        if event.type != "core.followup_queued" or event.payload.get("continuation_id") != receipt.continuation_id:
            raise ClientError("queued admission does not match durable history", status_code=404, code="unknown_submission")
        return QueuedSubmission(self, receipt)

    async def resume(
        self,
        *,
        approval: ApprovalDecision | None = None,
        max_steps: int | None = None,
        root_action_extension: RootActionExtension | None = None,
        interaction: Literal["interactive", "unattended"] | None = None,
    ) -> RunResult:
        """Continue a parked run with explicitly supplied authorization, if needed."""
        self._client._active()
        try:
            spec = ResumeSpec(
                approval_request_id=approval.request_id if approval else None,
                decision=approval.decision if approval else None,
                reason=approval.reason if approval else None,
                grant_session_policy=approval.grant_session_policy if approval else False,
                grant_policy_pattern=approval.grant_policy_pattern if approval else None,
                max_steps=max_steps,
                extend_root_actions=root_action_extension.actions if root_action_extension else None,
                root_action_grant_id=root_action_extension.grant_id if root_action_extension else None,
                interaction=interaction,
            )
        except ValueError as exc:
            raise ClientError(str(exc), status_code=400, code="invalid_params") from None
        return await self._client._invoke(lambda t: t.resume(self.id, spec))

    async def cancel(self) -> CancelReceipt:
        """Explicitly request cancellation of this session's active work."""
        return await self._client._invoke(lambda t: t.cancel(self.id), control=True)

    def events(self, *, after_sequence: int = 0, follow: bool = True, tail_limit: int | None = None) -> SessionEvents:
        """Observe committed session frames until this stream is closed."""
        return SessionEvents(self, after_sequence=after_sequence, follow=follow, tail_limit=tail_limit)

    async def set_archived(self, *, archived: bool) -> SessionRow:
        return await self._client._invoke(lambda t: t.set_session_archived(self.id, archived=archived))

    async def prune_plan(self) -> PrunePlan:
        return await self._client._invoke(lambda t: t.session_prune_plan(self.id))

    async def rewind_points(self) -> tuple[RewindPoint, ...]:
        return await self._client._invoke(lambda t: t.rewind_points(self.id))

    async def rewind_plan(self, *, before_sequence: int | None = None, through_sequence: int | None = None) -> RewindPlanReceipt:
        return await self._client._invoke(lambda t: t.rewind_plan(self.id, before_sequence=before_sequence, through_sequence=through_sequence))

    async def rewind(
        self,
        *,
        before_sequence: int | None = None,
        through_sequence: int | None = None,
        new_session_id: str | None = None,
        carry_summary: bool = False,
        branch_summary: str | None = None,
    ) -> RewindReceipt:
        return await self._client._invoke(
            lambda t: t.rewind(
                self.id,
                before_sequence=before_sequence,
                through_sequence=through_sequence,
                new_session_id=new_session_id,
                carry_summary=carry_summary,
                branch_summary=branch_summary,
            )
        )

    async def show(self, events: bool = False) -> Mapping[str, object]:
        return await self._client._invoke(lambda t: t.show(self.id, events))

    async def answer_ask(self, request_id: str, values: Mapping[str, object], *, expected_revision: str) -> RunResult:
        return await self._client._invoke(lambda t: t.answer_ask(self.id, request_id, values, expected_revision=expected_revision))

    async def cancel_ask(self, request_id: str, *, expected_revision: str) -> RunResult:
        return await self._client._invoke(lambda t: t.cancel_ask(self.id, request_id, expected_revision=expected_revision))

    async def approval_policy_status(self) -> ApprovalPolicyListReceipt:
        return await self._client._invoke(lambda t: t.approval_policy_status(self.id))

    async def revoke_approval_policy(self, rule_id: str) -> bool:
        return await self._client._invoke(lambda t: t.revoke_approval_policy(self.id, rule_id))

    async def command_input(self, name: str, expected_revision: str, *, arguments: Mapping[str, object] | None = None) -> CommandInputSnapshot:
        return await self._client._invoke(lambda t: t.command_input(self.id, name, expected_revision, arguments=arguments))

    async def invoke_command(self, name: str, arguments: Mapping[str, object] | None = None, *, expected_revision: str) -> CommandResult:
        return await self._client._invoke(lambda t: t.invoke_command(self.id, name, arguments, expected_revision=expected_revision))

    async def confirm(self, request_id: str, decision: Literal["allow", "deny"], *, expected_revision: str) -> CommandResult:
        return await self._client._invoke(lambda t: t.confirm(self.id, request_id, decision, expected_revision=expected_revision))

    async def views(self) -> ViewsSnapshot:
        return await self._client._invoke(lambda t: t.views(self.id))

    async def complete_paths(self, request: Mapping[str, object]) -> Mapping[str, object] | None:
        return await self._client._invoke(lambda t: t.complete_paths(self.id, request))

    async def complete_resources(self, query: str, *, limit: int = 50) -> Mapping[str, object]:
        return await self._client._invoke(lambda t: t.complete_resources(self.id, query, limit=limit))

    async def preview_resource(self, uri: str) -> Mapping[str, object] | None:
        return await self._client._invoke(lambda t: t.preview_resource(self.id, uri))

    async def transcript(self, *, after_sequence: int = 0, limit: int = 100) -> TranscriptPage:
        return await self._client._invoke(lambda t: t.transcript(self.id, after_sequence=after_sequence, limit=limit))

    async def context_history(self, *, limit: int = 100) -> ContextHistory:
        return await self._client._invoke(lambda t: t.context_history(self.id, limit=limit))

    async def drain(self, *, limit: int = 10) -> list[ContinuationResult]:
        return await self._client._invoke(lambda t: t.drain(self.id, limit=limit))

    async def usage(self, *, since_sequence: int = 0, until_sequence: int | None = None) -> SessionUsageReport:
        return await self._client._invoke(lambda t: t.usage(self.id, since_sequence=since_sequence, until_sequence=until_sequence))

    async def trace(self, *, since_sequence: int = 0, until_sequence: int | None = None, include_children: bool = True) -> SessionTraceReport:
        return await self._client._invoke(
            lambda t: t.trace(self.id, since_sequence=since_sequence, until_sequence=until_sequence, include_children=include_children)
        )

    async def list_followups(self) -> FollowupListReceipt:
        return await self._client._invoke(lambda t: t.list_followups(self.id))

    async def withdraw_followup(self, continuation_id: str, *, expected_revision: str) -> FollowupWithdrawReceipt:
        return await self._client._invoke(lambda t: t.withdraw_followup(self.id, continuation_id, expected_revision=expected_revision))


@dataclass(frozen=True, slots=True)
class QueuedSubmission:
    """A queued input, not a promise of its own separate run."""

    _session: Session
    admission: QueuedAdmission

    def __post_init__(self) -> None:
        if self._session.id != self.admission.session_id:
            raise ClientError("queued admission belongs to another session", status_code=400, code="invalid_params")

    async def withdraw(self) -> FollowupWithdrawReceipt:
        """Withdraw this exact still-pending input. Claimed/steered input is not cancellable."""
        return await self._session.withdraw_followup(self.admission.continuation_id, expected_revision=self.admission.revision_id)


def _frame_events(frame: SessionFrame) -> tuple[StreamEvent, ...]:
    if isinstance(frame, HeadFrame):
        return frame.events
    if isinstance(frame, EventFrame):
        return (frame.event,)
    if isinstance(frame, ErrorFrame):
        raise ClientError(frame.error, code="stream_error")
    if isinstance(frame, RestartFrame):
        raise ClientError("server is restarting; reopen from the last applied event", code="server_restart")
    raise AssertionError("unknown session frame")


class RunHandle:
    """One positively admitted run, never the current run inferred from session state."""

    def __init__(self, session: Session, admission: RunAdmission, operation: asyncio.Future[RunResult] | None) -> None:
        if session.id != admission.session_id:
            raise ClientError("run admission belongs to another session", status_code=400, code="invalid_params")
        self._session = session
        self.admission = admission
        self._operation = operation

    @property
    def id(self) -> str:
        return self.admission.run_id

    async def cancel(self) -> RunCancelReceipt:
        """Stop this exact run only; a later run and pending inputs are untouched."""
        return await self._session._client._invoke(lambda t: t.cancel_run(self.admission.session_id, self.id), control=True)

    async def wait(self) -> RunResult:
        """Await the owned call; on reattachment, read its exact durable terminal outcome."""
        if self._operation is not None:
            result = await asyncio.shield(self._operation)
            if result.admission != self.admission or result.run_id != self.id:
                raise ClientError("run response does not match its admission", code="outcome_unknown")
            return result
        terminal: StreamEvent | None = None
        previous: StreamEvent | None = None
        completed_output: str | None = None
        async with self.events(follow=False) as events:
            async for event in events:
                if event.type in {"core.run_completed", "core.run_failed", "core.run_interrupted"}:
                    terminal = event
                    completed_output = None
                    if event.type == "core.run_completed" or "output_parse_error" in event.payload:
                        # Ordinary completions commit their exact provider turn
                        # immediately before the terminal fact; other completion
                        # sites carry an explicit (possibly null) output.
                        if "output" in event.payload:
                            value = event.payload["output"]
                            if value is not None and not isinstance(value, str):
                                raise ClientError("invalid committed output", code="protocol_error")
                            completed_output = value
                        elif previous is not None and previous.sequence == event.sequence - 1 and previous.type == "core.model_turn":
                            wire = previous.payload.get("result")
                            if not isinstance(wire, Mapping):
                                raise ClientError("invalid committed provider result", code="protocol_error")
                            completed_output = decode_provider_result(wire).output
                        else:
                            raise ClientError("terminal result has no committed output provenance", code="protocol_error")
                elif event.type == "core.run_resumed":
                    terminal = None
                previous = event
        if terminal is None:
            raise ClientError("this run has no committed terminal outcome", code="run_pending")
        status = {"core.run_completed": "completed", "core.run_failed": "failed", "core.run_interrupted": "interrupted"}[terminal.type]
        body: dict[str, object] = {
            "session_id": terminal.session_id,
            "run_id": terminal.run_id,
            "revision_id": terminal.revision_id,
            "status": status,
            "output": completed_output,
            "error": terminal.payload.get("error") if status == "failed" else terminal.payload.get("reason") if status == "interrupted" else None,
            "stop_cause": "completed" if status == "completed" else "error" if status == "failed" else terminal.payload.get("stop_cause"),
            "admission": self.admission.as_payload(),
        }
        for key in ("budget_exhaustion", "output_data", "output_parse_error"):
            if terminal.payload.get(key) is not None:
                body[key] = terminal.payload[key]
        return RunResult.from_payload(body)

    @asynccontextmanager
    async def events(self, *, after_sequence: int = 0, follow: bool = True) -> AsyncGenerator[AsyncIterator[StreamEvent]]:
        """Observe just this run's events, starting at its own durable admission.

        A live owned invocation ends observation at its committed return watermark
        (including a park). Reattached runs support bounded historical replay.
        """
        if self._operation is None and follow:
            raise ClientError("reattached run requires explicit finite replay", code="run_pending")
        cursor = max(after_sequence, self.admission.sequence - 1)
        async with self._session.events(after_sequence=cursor, follow=follow) as frames:

            async def selected() -> AsyncGenerator[StreamEvent]:
                seen = cursor
                while True:
                    # A completed operation specifies the exact commit watermark.
                    watermark = None
                    if self._operation is not None and self._operation.done() and follow:
                        watermark = self._operation.result().settled_sequence
                        if watermark is None:
                            raise ClientError("run result lacks its commit watermark", code="outcome_unknown")
                        if seen >= watermark:
                            return
                    request = asyncio.create_task(anext(frames))
                    try:
                        if self._operation is not None and follow and not self._operation.done():
                            done, _ = await asyncio.wait((request, self._operation), return_when=asyncio.FIRST_COMPLETED)
                            if self._operation in done:
                                watermark = self._operation.result().settled_sequence
                                if watermark is None:
                                    raise ClientError("run result lacks its commit watermark", code="outcome_unknown")
                                if seen >= watermark:
                                    return
                        frame = await request
                    except StopAsyncIteration:
                        return
                    finally:
                        if not request.done():
                            request.cancel()
                            await asyncio.gather(request, return_exceptions=True)
                    for event in _frame_events(frame):
                        if self._operation is not None and self._operation.done() and follow:
                            watermark = self._operation.result().settled_sequence
                            if watermark is None:
                                raise ClientError("run result lacks its commit watermark", code="outcome_unknown")
                        if watermark is not None and event.sequence > watermark:
                            return
                        seen = event.sequence
                        if event.run_id == self.id:
                            yield event

            iterator = selected()
            try:
                yield iterator
            finally:
                await iterator.aclose()


class SessionEvents:
    """One context-managed observer, separate from ownership of model execution."""

    def __init__(self, session: Session, *, after_sequence: int, follow: bool, tail_limit: int | None) -> None:
        self._session = session
        self._after_sequence = after_sequence
        self._follow = follow
        self._tail_limit = tail_limit
        self._cancel = StreamCancellation()
        self._iterator: AsyncGenerator[SessionFrame] | None = None
        self._next_lock = asyncio.Lock()
        self._closed = False
        self._close_task: asyncio.Task[None] | None = None

    async def __aenter__(self) -> Self:
        client = self._session._client
        transport = client._active()
        if self._closed or self._iterator is not None:
            raise ClientError("event stream contexts may be entered only once", code="stream_closed")
        self._iterator = transport.events_stream(
            self._session.id,
            self._after_sequence,
            follow=self._follow,
            cancel=self._cancel,
            tail_limit=self._tail_limit,
        )
        client._streams.add(self)
        return self

    async def __aexit__(self, exc_type: type[BaseException] | None, exc: BaseException | None, tb: TracebackType | None) -> None:
        await self.aclose()

    def __aiter__(self) -> Self:
        return self

    async def __anext__(self) -> SessionFrame:
        self._session._client._check_loop()
        async with self._next_lock:
            if self._closed:
                raise StopAsyncIteration
            if self._iterator is None:
                raise ClientError("event stream context is not open", code="stream_closed")
            return await anext(self._iterator)

    async def _finish_close(self) -> None:
        try:
            async with self._next_lock:
                if self._iterator is not None:
                    await self._iterator.aclose()
                    self._iterator = None
        finally:
            self._session._client._streams.discard(self)

    async def aclose(self) -> None:
        """End this observer, without stopping its session or cancelling its caller."""
        self._session._client._check_loop()
        if self._close_task is None:
            self._closed = True
            self._cancel.close()
            self._close_task = asyncio.create_task(self._finish_close())
        try:
            await asyncio.shield(self._close_task)
        except asyncio.CancelledError:
            await _settle(self._close_task)
            raise
