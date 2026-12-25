"""Shared TUI terminal and client stubs for unit tests."""

from __future__ import annotations

import re
import time
from collections.abc import AsyncGenerator, Mapping, Sequence
from typing import TYPE_CHECKING, Any, Literal

from rich.color import ColorSystem

from voidcode.sdk._client_common import (
    SessionRow,
    SessionSearchHit,
    StreamEvent,
)
from voidcode.sdk._client_frames import SessionFrame
from voidcode.sdk._client_protocol import ClientCapabilities
from voidcode.sdk._client_rewind_models import (
    RewindEffectSummary,
    RewindPlanReceipt,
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
from voidcode.sdk._client_stream import StreamCancellation
from voidcode.sdk.commands import (
    CommandCatalog,
    CommandInputSnapshot,
    CommandResult,
)
from voidcode.sdk.maintenance import PrunePlan, StateGcPlan
from voidcode.sdk.services import (
    ArtifactPage,
    ContinuationResult,
    SessionUsageReport,
)
from voidcode.sdk.trace import SessionTraceReport
from voidcode.sdk.transcript import (
    ContextHistory,
    TranscriptEntry,
    TranscriptPage,
)
from voidcode.sdk.views import ViewsSnapshot
from voidcode.tui.term import Terminal
from voidcode.tui.term_kitty import TerminalKittyReply

if TYPE_CHECKING:
    from voidcode.tui.region import TuiFrame
    from voidcode.tui.terminal_app import CoreTuiApp

_ANSI_RE = re.compile(r"\x1b\[[0-9;]*m")


def strip_ansi(text: str) -> str:
    return _ANSI_RE.sub("", text)


def plain_rows(rows: Sequence[str]) -> str:
    return strip_ansi("\n".join(rows))


def make_stream_event(
    sequence: int,
    event_type: str = "core.user_message",
    *,
    session_id: str = "s1",
    run_id: str = "run-1",
    revision_id: str = "rev-1",
    source: str = "core",
    actor: str = "user",
    content: Any = None,
    **payload: object,
) -> StreamEvent:
    entry = TranscriptEntry(sequence, run_id, revision_id, source, content) if content is not None else None
    return StreamEvent(
        session_id=session_id,
        sequence=sequence,
        type=event_type,
        run_id=run_id,
        revision_id=revision_id,
        source=source,
        actor=actor,
        payload=dict(payload),
        transcript=entry,
    )


def settle_app(app: CoreTuiApp, *, timeout: float = 5.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        app._drain_events()
        if app._work.pending == 0 and app.event_queue.empty():
            return
        time.sleep(0.005)
    raise AssertionError("TUI background work did not settle")


class StubTerminal(Terminal):
    """In-memory Terminal surface recording committed rows and painted frames.

    It is a real ``Terminal`` subclass so callers typed against the terminal
    surface accept it; the base constructor initializes the bookkeeping the
    inherited helpers read, while the overrides below never touch an fd.
    """

    def __init__(
        self,
        width: int = 100,
        height: int = 24,
        *,
        color_system: ColorSystem | None = None,
        eof: bool = False,
        record_objects: bool = False,
        chrome_only: bool = False,
    ) -> None:
        super().__init__(is_tty=False, size=(width, height), color_system=color_system)
        self._stub_eof = eof
        self._content_width: int | None = None
        self._record_objects = record_objects
        self._chrome_only = chrome_only
        self.committed: list[str] = []
        self.frames: list[Any] = []

    @property
    def width(self) -> int:
        return self._size[0]

    @width.setter
    def width(self, value: int) -> None:
        self._size = (value, self._size[1])

    @property
    def height(self) -> int:
        return self._size[1]

    @height.setter
    def height(self, value: int) -> None:
        self._size = (self._size[0], value)

    @property
    def content_width(self) -> int:
        return self.width if self._content_width is None else self._content_width

    @content_width.setter
    def content_width(self, value: int) -> None:
        self._content_width = value

    @property
    def cell_pixel_size(self) -> tuple[float, float] | None:
        return (0, 0)

    @property
    def eof(self) -> bool:
        return self._stub_eof

    def query_default_background_rgb(self) -> None:
        return None

    def read_bytes(self, timeout: float | None = None) -> bytes:
        _ = timeout
        return b""

    def drain_kitty_replies(self) -> tuple[TerminalKittyReply, ...]:
        return ()

    def resize_pending(self) -> bool:
        return False

    def kitty_placement_id(self, sha256: str) -> int | None:
        _ = sha256
        return None

    def commit_rows(self, rows: Sequence[str]) -> None:
        self.committed.extend(rows)

    def paint_frame(self, frame: TuiFrame) -> None:
        if self._record_objects:
            self.frames.append(frame)
        elif self._chrome_only:
            self.frames.append(list(frame.chrome_rows))
        else:
            self.frames.append(list(frame.rows))

    def close(self) -> None:
        pass


class StubClient:
    """Minimal SessionTransport stub; subclasses override only the paths a test drives."""

    def model_missing_for(self, _session_id: str, /) -> bool | None:
        return None

    capabilities = ClientCapabilities()

    def __init__(self, *, revision_id: str = "rev-1", workspace: str = "/ws") -> None:
        self.revision_id = revision_id
        self.workspace = workspace

    def command_catalog(self) -> CommandCatalog:
        return CommandCatalog(revision_id=self.revision_id, commands=())

    def views(self, session_id: str) -> ViewsSnapshot:
        return ViewsSnapshot(revision_id=self.revision_id, views=())

    def list_followups(self, session_id: str) -> FollowupListReceipt:
        return FollowupListReceipt(session_id=session_id, revision_id=self.revision_id, followups=())

    def resolve_session(self, reference: str, *, include_archived: bool = True) -> SessionRow:
        return self.get_session(reference)

    def get_session(self, session_id: str) -> SessionRow:
        return SessionRow(
            session_id=session_id,
            workspace=self.workspace,
            status="idle",
            active_revision_id=self.revision_id,
            run_id=None,
            turn=0,
            last_event_sequence=0,
        )

    def rewind_points(self, session_id: str) -> tuple[Any, ...]:
        return ()

    def rewind_plan(
        self,
        session_id: str,
        *,
        before_sequence: int | None = None,
        through_sequence: int | None = None,
    ) -> RewindPlanReceipt:
        _ = (before_sequence, through_sequence)
        return RewindPlanReceipt(
            session_id=session_id,
            through_sequence=0 if through_sequence is None else through_sequence,
            rewound_user_sequence=before_sequence,
            effects=RewindEffectSummary(),
        )

    def health(self) -> Any:
        return None

    def cancel(self, session_id: str) -> CancelReceipt:
        return CancelReceipt(session_id=session_id, cancellation_requested=True)

    def approval_policy_status(self, session_id: str) -> ApprovalPolicyListReceipt:
        return ApprovalPolicyListReceipt()

    def revoke_approval_policy(self, session_id: str, rule_id: str) -> bool:
        return False

    # --- Remaining SessionTransport surface -----------------------------------
    # Undriven paths raise instead of inventing behavior, so a test that
    # reaches one fails loudly rather than silently passing on a fake answer.

    def close(self) -> None:
        pass

    def create_session(self, session_id: str | None = None) -> SessionRow:
        return self.get_session(session_id or "s1")

    def list_sessions(self, limit: int = 100, *, include_archived: bool = False) -> list[SessionRow]:
        _ = (limit, include_archived)
        return []

    def search_sessions(self, query: str, *, limit: int = 20, include_archived: bool = False) -> list[SessionSearchHit]:
        _ = (query, limit, include_archived)
        raise NotImplementedError("StubClient.search_sessions is not driven by this test")

    def run(self, session_id: str, spec: RunSpec) -> RunResult:
        raise NotImplementedError("StubClient.run is not driven by this test")

    def resume(self, session_id: str, spec: ResumeSpec | None = None) -> RunResult:
        raise NotImplementedError("StubClient.resume is not driven by this test")

    def answer_ask(self, session_id: str, request_id: str, values: Mapping[str, object], *, expected_revision: str) -> RunResult:
        raise NotImplementedError("StubClient.answer_ask is not driven by this test")

    def cancel_ask(self, session_id: str, request_id: str, *, expected_revision: str) -> RunResult:
        raise NotImplementedError("StubClient.cancel_ask is not driven by this test")

    def command_input(
        self,
        session_id: str,
        name: str,
        expected_revision: str,
        *,
        arguments: Mapping[str, object] | None = None,
    ) -> CommandInputSnapshot:
        raise NotImplementedError("StubClient.command_input is not driven by this test")

    def complete_paths(self, session_id: str, request: Mapping[str, object]) -> Mapping[str, Any] | None:
        raise NotImplementedError("StubClient.complete_paths is not driven by this test")

    def complete_resources(self, session_id: str, query: str, *, limit: int = 50) -> Mapping[str, Any]:
        raise NotImplementedError("StubClient.complete_resources is not driven by this test")

    def preview_resource(self, session_id: str, uri: str) -> Mapping[str, Any] | None:
        raise NotImplementedError("StubClient.preview_resource is not driven by this test")

    def confirm(self, session_id: str, request_id: str, decision: Literal["allow", "deny"], expected_revision: str = "") -> CommandResult:
        raise NotImplementedError("StubClient.confirm is not driven by this test")

    def context_history(self, session_id: str, *, limit: int = 100) -> ContextHistory:
        raise NotImplementedError("StubClient.context_history is not driven by this test")

    def drain(self, session_id: str, *, limit: int = 10) -> list[ContinuationResult]:
        raise NotImplementedError("StubClient.drain is not driven by this test")

    async def events_stream(
        self,
        session_id: str,
        after_sequence: int = 0,
        *,
        follow: bool = True,
        cancel: StreamCancellation | None = None,
        tail_limit: int | None = None,
    ) -> AsyncGenerator[SessionFrame]:
        _ = (session_id, after_sequence, follow, cancel, tail_limit)
        raise NotImplementedError("StubClient.events_stream is not driven by this test")
        yield  # pragma: no cover - keeps this an async generator

    def invoke_command(
        self,
        session_id: str,
        name: str,
        arguments: Mapping[str, object] | None = None,
        expected_revision: str = "",
    ) -> CommandResult:
        raise NotImplementedError("StubClient.invoke_command is not driven by this test")

    def read_artifact(self, sha256: str, *, offset: int = 0, limit: int = 65536) -> ArtifactPage:
        raise NotImplementedError("StubClient.read_artifact is not driven by this test")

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
        raise NotImplementedError("StubClient.rewind is not driven by this test")

    def session_prune_plan(self, session_id: str) -> PrunePlan:
        raise NotImplementedError("StubClient.session_prune_plan is not driven by this test")

    def set_session_archived(self, session_id: str, *, archived: bool) -> SessionRow:
        raise NotImplementedError("StubClient.set_session_archived is not driven by this test")

    def show(self, session_id: str, events: bool = False) -> Mapping[str, Any]:
        raise NotImplementedError("StubClient.show is not driven by this test")

    def state_gc_plan(self, *, spool_age_days: int | None = None) -> StateGcPlan:
        raise NotImplementedError("StubClient.state_gc_plan is not driven by this test")

    def trace(
        self,
        session_id: str,
        *,
        since_sequence: int = 0,
        until_sequence: int | None = None,
        include_children: bool = True,
    ) -> SessionTraceReport:
        raise NotImplementedError("StubClient.trace is not driven by this test")

    def transcript(self, session_id: str, *, after_sequence: int = 0, limit: int = 100) -> TranscriptPage:
        raise NotImplementedError("StubClient.transcript is not driven by this test")

    def usage(self, session_id: str, *, since_sequence: int = 0, until_sequence: int | None = None) -> SessionUsageReport:
        raise NotImplementedError("StubClient.usage is not driven by this test")

    def withdraw_followup(self, session_id: str, continuation_id: str, expected_revision: str = "") -> FollowupWithdrawReceipt:
        raise NotImplementedError("StubClient.withdraw_followup is not driven by this test")
