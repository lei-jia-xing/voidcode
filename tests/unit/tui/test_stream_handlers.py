"""Behavioral guards for the split stream event handlers."""

from __future__ import annotations

from typing import Any

from tests.fixtures.tui_stubs import StubClient as _StubClient
from tests.fixtures.tui_stubs import StubTerminal
from tests.fixtures.tui_stubs import make_stream_event as _make_event
from voidcode.sdk._client_common import StreamEvent
from voidcode.sdk.codec import encode_tool_call, encode_tool_result
from voidcode.sdk.provider import ProviderTurnResult
from voidcode.sdk.services import ArtifactReference
from voidcode.sdk.tools import CompositeOutput, MediaPart, OutputBounds, TextOutput, ToolCall, ToolSuccess
from voidcode.sdk.transcript import TranscriptTool
from voidcode.tui.stream_handlers import handle_stream_event
from voidcode.tui.terminal_app import CoreTuiApp


def _app() -> CoreTuiApp:
    return CoreTuiApp(_StubClient(), session_id="s1", terminal=StubTerminal(width=80, chrome_only=True))


def _event(
    sequence: int,
    event_type: str,
    *,
    session_id: str = "s1",
    content: Any = None,
    **payload: object,
) -> StreamEvent:
    run_id = payload.pop("run_id", "run-1")
    revision_id = payload.pop("revision_id", "rev-1")
    assert isinstance(run_id, str)
    assert isinstance(revision_id, str)
    return _make_event(
        sequence, event_type, session_id=session_id, run_id=run_id, revision_id=revision_id, source="core", actor="model", content=content, **payload
    )


def _transcript_tool() -> TranscriptTool:
    return TranscriptTool(
        ToolCall(tool_name="read", arguments={"path": "a.txt"}),
        ToolSuccess(tool_name="read", output=TextOutput(text="file body")),
        interrupted=False,
        batch_sequence=1,
        deferred=False,
    )


def test_plugin_event_advances_cursor_and_unknown_core_event_is_ignored() -> None:
    app = _app()
    rows: list[str] = []

    handle_stream_event(app, _event(1, "plugin.demo.tick", content=ProviderTurnResult(output="plugin detail")), rows)
    assert app.state.session_cursors == {"s1": 1}

    handle_stream_event(app, _event(2, "core.future_event", content=ProviderTurnResult(output="future detail")), rows)

    assert app.state.session_cursors == {"s1": 1}
    assert app.state.working.stream_buffers == {}
    assert app.state.working.run_active is False
    assert rows == []


def test_decoded_core_event_still_dispatches_and_renders() -> None:
    app = _app()
    rows: list[str] = []

    handle_stream_event(app, _event(1, "core.model_turn", content=ProviderTurnResult(output="decoded assistant text")), rows)

    assert app.state.session_cursors == {"s1": 1}
    assert any("decoded assistant text" in row for row in rows)


def test_wrong_session_event_never_advances_cursor_or_mutates_state() -> None:
    app = _app()
    rows: list[str] = []

    handle_stream_event(app, _event(5, "core.provider_progress", session_id="other", dispatch_id="d1", text_delta="leak"), rows)

    assert app.state.session_cursors == {}
    assert app.state.working.stream_buffers == {}
    assert rows == []


def test_already_committed_sequence_is_never_rendered_again() -> None:
    app = _app()
    rows: list[str] = []

    handle_stream_event(app, _event(1, "core.tool_completed", content=_transcript_tool()), rows)
    committed_rows = list(rows)
    assert committed_rows

    handle_stream_event(app, _event(1, "core.model_turn", content=ProviderTurnResult(output="replayed")), rows)

    assert app.state.session_cursors == {"s1": 1}
    assert rows == committed_rows


def test_tool_intent_progress_completed_commits_result_once() -> None:
    app = _app()
    rows: list[str] = []
    call = ToolCall(tool_name="read", arguments={"path": "a.txt"})

    handle_stream_event(
        app,
        _event(1, "core.tool_intent", invocation_id="inv-1", call=encode_tool_call(call), icon={"glyph": "⌁"}),
        rows,
    )
    handle_stream_event(app, _event(2, "core.tool_progress", invocation_id="inv-1", progress={"stream": "stdout", "text": "working\n"}), rows)

    assert rows == []
    assert "inv-1" in app.state.working.active_tools

    handle_stream_event(app, _event(3, "core.tool_completed", invocation_id="inv-1", content=_transcript_tool()), rows)

    assert app.state.working.active_tools == {}
    assert sum("file body" in row for row in rows) == 1
    assert sum("read" in row for row in rows) == 1


def test_raw_tool_completed_decodes_wire_result_for_artifact_sources() -> None:
    reference = ArtifactReference("e" * 64, 21, "application/json")
    result = ToolSuccess("read", TextOutput(text="body"), result_reference=reference)
    app = _app()
    rows: list[str] = []

    handle_stream_event(app, _event(1, "core.tool_completed", invocation_id="inv-1", result=encode_tool_result(result)), rows)

    assert rows == []
    assert app.state.latest_tool_artifacts is not None
    tool_name, sources = app.state.latest_tool_artifacts
    assert tool_name == "read"
    assert [source.sha256 for source in sources] == [reference.sha256]


def test_typed_tool_artifacts_are_read_directly_without_encoding(monkeypatch: Any) -> None:
    import voidcode.sdk.codec as codec
    import voidcode.tui.terminal_app as terminal_app

    def forbidden(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("typed tool artifacts must not be encoded back to wire JSON")

    monkeypatch.setattr(codec, "encode_tool_result", forbidden)
    monkeypatch.setattr(terminal_app, "encode_tool_result", forbidden, raising=False)
    bounds_reference = ArtifactReference("b" * 64, 12, "text/plain")
    part_reference = ArtifactReference("c" * 64, 34, "image/png")
    result_reference = ArtifactReference("d" * 64, 56, "application/json")
    result = ToolSuccess(
        "capture",
        CompositeOutput(
            parts=(MediaPart(reference=part_reference, mime="image/png", presentation="chart"),),
            bounds=OutputBounds(reference=bounds_reference),
        ),
        result_reference=result_reference,
    )
    app = _app()

    app._record_tool_artifact(TranscriptTool(ToolCall("capture", {}), result, False, 1, False))

    assert app.state.latest_tool_artifacts is not None
    tool_name, sources = app.state.latest_tool_artifacts
    assert tool_name == "capture"
    assert [source.label for source in sources] == [
        "Original output source",
        "Part 0 (media)",
        "Complete structured result JSON",
    ]
    assert [source.sha256 for source in sources] == [
        bounds_reference.sha256,
        part_reference.sha256,
        result_reference.sha256,
    ]


def test_foreground_composition_events_render_lifecycle_rows() -> None:
    from voidcode.core.events import EventType

    app = _app()
    rows: list[str] = []
    handle_stream_event(
        app,
        _event(1, EventType.COMPOSITION_REQUESTED.value, tool_name="eval"),
        rows,
    )
    handle_stream_event(
        app,
        _event(2, EventType.COMPOSITION_SETTLED.value, tool_name="eval", status="completed"),
        rows,
    )
    assert any("foreground composition started for eval" in row for row in rows)
    assert any("foreground composition completed: eval" in row for row in rows)


def test_boundary_decoders_handle_usage_reasoning_followups_and_notices() -> None:
    app = _app()
    rows: list[str] = []

    handle_stream_event(app, _event(1, "core.provider_progress", dispatch_id="d1", channel="reasoning", text_delta="think"), rows)
    assert app.state.working.stream_reasoning == {"d1": ["think"]}

    # Bool token counts are rejected by type(...) is int check; numeric mapping counts settle cumulative totals.
    handle_stream_event(
        app,
        _event(2, "core.model_turn", result={"usage": {"input_tokens": 120, "output_tokens": True}}),
        rows,
    )
    assert app.state.latest_input_tokens == 120
    assert app.state.cumulative_input_tokens == 120
    assert app.state.cumulative_output_tokens == 0

    handle_stream_event(
        app,
        _event(3, "core.followup_queued", continuation_id="c1", prompt="next", max_steps=False, image_count=2),
        rows,
    )
    assert len(app.state.working.queued_followups) == 1
    assert app.state.working.queued_followups[0].max_steps is None
    assert app.state.working.queued_followups[0].image_count == 2

    handle_stream_event(app, _event(4, "core.run_interrupted", stop_cause="user_stop", reason="aborted"), rows)
    assert app.state.working.queued_followups == ()
    assert any("Operation aborted" in row for row in rows)

    handle_stream_event(app, _event(5, "core.observer_error", error="hook boom"), rows)
    assert any("hook boom" in row for row in rows)
