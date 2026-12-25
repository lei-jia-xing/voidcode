"""TUI /rewind flow: picker, direct shortcuts, session switch, composer restore, and stream divider."""

from __future__ import annotations

import base64

from tests.fixtures.tui_stubs import StubClient, StubTerminal, make_stream_event, plain_rows, settle_app, strip_ansi
from voidcode.core.events import EventType
from voidcode.sdk._client_common import SessionRow
from voidcode.sdk._client_rewind_models import (
    RewindPoint,
    RewindReceipt,
)
from voidcode.sdk.provider import ImageAttachment
from voidcode.tui.keys import Key
from voidcode.tui.stream_handlers import handle_stream_event
from voidcode.tui.terminal_app import CoreTuiApp
from voidcode.tui.views import InteractiveChoices, OverlayActionSelected


class _RewindStubClient(StubClient):
    def __init__(self, *, points: tuple[RewindPoint, ...] = ()) -> None:
        super().__init__(revision_id="rev-1", workspace="/ws")
        self._points = points
        self.rewind_calls: list[tuple[str, int | None]] = []

    def rewind_points(self, session_id: str) -> tuple[RewindPoint, ...]:
        return self._points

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
        _ = (through_sequence, new_session_id, carry_summary, branch_summary)
        self.rewind_calls.append((session_id, before_sequence))
        if before_sequence is None:
            target = self._points[-1]
        else:
            target = next(point for point in self._points if point.sequence == before_sequence)
        return RewindReceipt(
            session=SessionRow(
                session_id="fork-sess-1234",
                workspace=self.workspace,
                status="idle",
                active_revision_id=self.revision_id,
                run_id=None,
                turn=max(0, target.turn_index - 1),
                last_event_sequence=target.through_sequence + 1,
            ),
            source_session_id=session_id,
            through_sequence=target.through_sequence,
            rewound_user_sequence=target.sequence,
            restored_prompt=target.prompt,
            restored_images=target.images,
        )


def _app(points: tuple[RewindPoint, ...] = ()) -> tuple[CoreTuiApp, _RewindStubClient, StubTerminal]:
    terminal = StubTerminal(width=90, height=24)
    client = _RewindStubClient(points=points)
    app = CoreTuiApp(client, session_id="orig-sess-1234", terminal=terminal)
    return app, client, terminal


def test_rewind_picker_forks_switches_and_restores_prompt_and_images() -> None:
    img = ImageAttachment(media_type="image/png", data=base64.b64encode(b"png-bytes").decode("ascii"))
    points = (
        RewindPoint(sequence=1, through_sequence=0, turn_index=1, prompt="first question"),
        RewindPoint(sequence=6, through_sequence=5, turn_index=2, prompt="mistyped question", images=(img,)),
    )
    app, client, terminal = _app(points)

    assert app._dispatch_slash_command("/rewind") is True
    settle_app(app)

    overlay = app.active_overlay
    assert isinstance(overlay, InteractiveChoices)
    assert "Rewind Session" in overlay.title
    # Newest prompt is listed first so Enter defaults to undoing the latest turn.
    assert "Turn 2 (seq 6)" in overlay.view.options[0].label
    assert "+1 image" in overlay.view.options[0].label
    assert "Turn 1 (seq 1)" in overlay.view.options[1].label

    app._handle_overlay_action(overlay, OverlayActionSelected(action="tui.rewind_session", arguments={"sequence": "6"}))
    settle_app(app)

    assert client.rewind_calls == [("orig-sess-1234", 6)]
    assert app.state.session_id == "fork-sess-1234"
    assert app.composer.value == "mistyped question"
    assert len(app.state.pending_images.items) == 1
    assert app.state.pending_images.items[0].media_type == "image/png"
    assert "Rewound to fork-ses" in app.status_line
    assert "fork-ses" in plain_rows(terminal.committed)


def test_rewind_shortcuts_and_validation_guards() -> None:
    points = (
        RewindPoint(sequence=1, through_sequence=0, turn_index=1, prompt="alpha"),
        RewindPoint(sequence=5, through_sequence=4, turn_index=2, prompt="beta"),
    )
    app, client, terminal = _app(points)

    # `/rewind 1` forks directly before Turn 1 without mounting choices overlay.
    assert app._dispatch_slash_command("/rewind 1") is True
    settle_app(app)
    assert app.active_overlay is None
    assert client.rewind_calls[-1] == ("orig-sess-1234", 1)
    assert app.composer.value == "alpha"

    # `/rewind last` forks with before_sequence=None.
    app.composer.clear()
    app._switch_session("orig-sess-1234")
    assert app._dispatch_slash_command("/rewind last") is True
    settle_app(app)
    assert client.rewind_calls[-1] == ("orig-sess-1234", None)
    assert app.composer.value == "beta"

    # Out-of-range turn or invalid syntax commits a clear hint.
    terminal.committed.clear()
    app._dispatch_slash_command("/rewind 9")
    settle_app(app)
    assert "Turn 9 not found" in plain_rows(terminal.committed)

    for invalid in ("bogus", "²", "９" * 5000, "0", "+1", "1_0"):
        terminal.committed.clear()
        app._dispatch_slash_command(f"/rewind {invalid}")
        assert "Usage: /rewind" in plain_rows(terminal.committed)

    # Busy guard refuses cleanly while a run is active.
    terminal.committed.clear()
    app._mark_run_active()
    app._dispatch_slash_command("/rewind")
    assert "Cannot rewind while a run is active" in plain_rows(terminal.committed)


def test_rewind_empty_and_stream_divider_and_tab_completion() -> None:
    app, _client, terminal = _app(())
    app._dispatch_slash_command("/rewind")
    settle_app(app)
    assert app.active_overlay is None
    assert "No user messages to rewind" in plain_rows(terminal.committed)

    rows: list[str] = []
    ev = make_stream_event(
        5,
        EventType.SESSION_REWOUND,
        session_id="orig-sess-1234",
        source="core",
        actor="user",
        source_session_id="parent12345678",
        through_sequence=4,
        rewound_user_sequence=5,
    )
    handle_stream_event(app, ev, rows)
    rendered = strip_ansi("\n".join(rows))
    assert "Forked from parent12 (kept 4 events)" in rendered

    # Argument completion for `/rewind ` offers `last`.
    for ch in "/rewind ":
        app._handle_composer_key(Key(ch, text=ch))
    assert "/rewind last" in app.composer.completion or "last" in app.composer.completion


def test_session_picker_renders_derived_branch_tree_and_selects_current() -> None:
    root = SessionRow("root1111aaaa", "/ws", "idle", "rev-1", None, 3, 7, summary="main work")
    unrelated = SessionRow("other222bbbb", "/ws", "idle", "rev-1", None, 1, 2, summary="side topic")
    fork_1 = SessionRow(
        "fork1111cccc",
        "/ws",
        "idle",
        "rev-1",
        None,
        1,
        4,
        summary="main work",
        forked_from_session_id="root1111aaaa",
        forked_through_sequence=3,
    )
    fork_2 = SessionRow(
        "fork2222dddd",
        "/ws",
        "idle",
        "rev-1",
        None,
        0,
        2,
        summary="main work",
        forked_from_session_id="fork1111cccc",
        forked_through_sequence=1,
    )
    orphan_fork = SessionRow(
        "orph3333eeee",
        "/ws",
        "idle",
        "rev-1",
        None,
        2,
        5,
        summary="trimmed parent",
        forked_from_session_id="gone9999ffff",
        forked_through_sequence=8,
    )

    terminal = StubTerminal(width=110, height=24)
    client = _RewindStubClient()
    app = CoreTuiApp(client, session_id="fork2222dddd", terminal=terminal)

    # Intentionally pass children before parents to verify deterministic tree grouping.
    app._present_sessions([fork_2, unrelated, fork_1, orphan_fork, root])
    overlay = app.active_overlay
    assert isinstance(overlay, InteractiveChoices)
    labels = [opt.label for opt in overlay.view.options]
    ids = [opt.id for opt in overlay.view.options]

    assert ids == ["other222bbbb", "orph3333eeee", "root1111aaaa", "fork1111cccc", "fork2222dddd"]
    assert labels[0] == "other222 · turn 1 · side topic"
    assert labels[1] == "orph3333 (from gone9999@seq8) · turn 2 · trimmed parent"
    assert labels[2] == "root1111 · turn 3 · main work"
    assert labels[3] == "└ fork1111 (from root1111@seq3) · turn 1 · main work"
    assert labels[4] == "  └ fork2222 (from fork1111@seq1) · turn 0 · main work [current]"
    assert overlay.selected_index == 4

    # Selecting another branch switches sessions cleanly.
    app._handle_overlay_action(overlay, OverlayActionSelected(action="tui.switch_session", arguments={"session_id": "fork1111cccc"}))
    settle_app(app)
    assert app.state.session_id == "fork1111cccc"


def test_rewind_read_only_network_skips_warning_modal_and_renders_dim_note() -> None:
    from voidcode.sdk._client_rewind_models import (
        IrreversibleEffectSummary,
        RewindEffectSummary,
        RewindPlanReceipt,
    )
    from voidcode.tui.events import RewindFilePreviewEvent, SessionRewoundEvent
    from voidcode.tui.operations import prepare_rewind
    from voidcode.tui.views import InteractiveUiOverlay

    class _ReadOnlyNetStub(_RewindStubClient):
        def __init__(self, summary: RewindEffectSummary) -> None:
            super().__init__(points=(RewindPoint(sequence=1, through_sequence=0, turn_index=1, prompt="search web"),))
            self._summary = summary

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
                through_sequence=0,
                rewound_user_sequence=1,
                restored_prompt="search web",
                effects=self._summary,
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
            receipt = super().rewind(
                session_id,
                before_sequence=before_sequence,
                through_sequence=through_sequence,
                new_session_id=new_session_id,
                carry_summary=carry_summary,
                branch_summary=branch_summary,
            )
            return RewindReceipt(
                session=receipt.session,
                source_session_id=receipt.source_session_id,
                through_sequence=receipt.through_sequence,
                rewound_user_sequence=receipt.rewound_user_sequence,
                restored_prompt=receipt.restored_prompt,
                effects=self._summary,
            )

    net_only = RewindEffectSummary(
        external_reads=(IrreversibleEffectSummary(session_id="orig", tool_name="web_search", effects=("network_read",), count=1),)
    )
    stub = _ReadOnlyNetStub(net_only)
    # No files/active work/irreversible mutations -> prepare_rewind fast-paths without a warning dialog!
    ev = prepare_rewind(stub, session_id="orig", generation=0, before_sequence=1, check_snapshots=False, expected_revision="rev-1")
    assert isinstance(ev, SessionRewoundEvent)

    terminal = StubTerminal(width=100, height=24)
    app = CoreTuiApp(stub, session_id="orig", terminal=terminal)
    app.event_queue.put(ev)
    settle_app(app)
    committed = plain_rows(terminal.committed)
    assert "Read-only external lookups after cut: web_search" in committed
    assert "External side-effect boundary" not in committed

    # When modal IS shown (e.g. a file was restored), external_reads render calmly without Irreversible badge.
    app._present_rewind_file_preview(
        RewindFilePreviewEvent(
            before_sequence=1,
            through_sequence=0,
            preview_data={"restorable_count": 1, "conflict_count": 0},
            presentation=None,
            plan=stub.rewind_plan("orig"),
            session_id="orig",
            generation=0,
        )
    )
    overlay = app.active_overlay
    assert isinstance(overlay, InteractiveUiOverlay)
    overlay_text = repr(overlay.view.root)
    assert "Read-only external lookups (unaffected by rewind): web_search (x1)" in overlay_text
    assert "Irreversible External Side Effects" not in overlay_text

    # Active work on source branch triggers preview warning and post-rewind reminder without cancelling.
    active_summary = RewindEffectSummary(source_active_children=("child-1",), source_active_processes=("proc-1",))
    active_stub = _ReadOnlyNetStub(active_summary)
    active_terminal = StubTerminal(width=100, height=24)
    active_app = CoreTuiApp(active_stub, session_id="orig", terminal=active_terminal)
    active_ev = prepare_rewind(active_stub, session_id="orig", generation=0, before_sequence=1, check_snapshots=False, expected_revision="rev-1")
    assert isinstance(active_ev, RewindFilePreviewEvent)
    active_app._present_rewind_file_preview(active_ev)
    active_overlay = active_app.active_overlay
    assert isinstance(active_overlay, InteractiveUiOverlay)
    assert "Source branch still has active work (unaffected by rewind): 1 subagent(s), 1 process(es)" in repr(active_overlay.view.root)
    done_ev = SessionRewoundEvent(
        receipt=active_stub.rewind("orig", before_sequence=1),
        session_id="orig",
        generation=0,
    )
    active_app.event_queue.put(done_ev)
    settle_app(active_app)
    assert "still has active work: 1 subagent(s), 1 process(es)" in plain_rows(active_terminal.committed)
