"""Async ownership and session handles over the one local/RPC transport contract."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator, Callable, Mapping
from concurrent.futures import ThreadPoolExecutor
from contextlib import AbstractContextManager
from pathlib import Path
from types import TracebackType
from typing import Literal, Self, cast

from .sdk._client_common import ClientError, HealthStatus, SessionRow, SessionSearchHit
from .sdk._client_frames import SessionFrame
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
    RunResult,
    RunSpec,
)
from .sdk._client_stream import StreamCancellation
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

    async def _invoke[T](self, fn: Callable[[SessionTransport], T], *, control: bool = False) -> T:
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
        return await asyncio.shield(operation)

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
