"""Shared TUI terminal and client stubs for unit tests."""

from __future__ import annotations

import re
import time
from collections.abc import Sequence
from typing import TYPE_CHECKING, Any

from rich.color import ColorSystem

from voidcode.sdk.client import (
    ApprovalPolicyRule,
    CancelReceipt,
    ClientCapabilities,
    CommandCatalog,
    FollowupListReceipt,
    RewindEffectSummary,
    RewindPlanReceipt,
    SessionRow,
    StreamEvent,
)
from voidcode.sdk.transcript import TranscriptEntry
from voidcode.sdk.views import ViewsSnapshot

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


class StubTerminal:
    """In-memory Terminal surface recording committed rows and painted frames."""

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
        self.width = width
        self.height = height
        self._content_width: int | None = None
        self.eof = eof
        self.color_system = color_system
        self._record_objects = record_objects
        self._chrome_only = chrome_only
        self.committed: list[str] = []
        self.frames: list[Any] = []
        self.cell_pixel_size = (0, 0)

    @property
    def content_width(self) -> int:
        return self.width if self._content_width is None else self._content_width

    @content_width.setter
    def content_width(self, value: int) -> None:
        self._content_width = value

    def query_default_background_rgb(self) -> None:
        return None

    def read_bytes(self, *, timeout: float = 0.0) -> bytes:
        return b""

    def drain_kitty_replies(self) -> tuple[()]:
        return ()

    def resize_pending(self) -> bool:
        return False

    def kitty_placement_id(self, sha256: str) -> int | None:
        return None

    def commit_rows(self, rows: list[str]) -> None:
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
    """Minimal SessionClient stub; subclasses override only the paths a test drives."""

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

    def list_approval_policies(self, session_id: str) -> list[ApprovalPolicyRule]:
        return []

    def revoke_approval_policy(self, session_id: str, rule_id: str) -> bool:
        return False
