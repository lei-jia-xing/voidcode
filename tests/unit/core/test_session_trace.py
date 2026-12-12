"""Unit tests for pure SQLite session.trace span projection and truncation re-read metrics."""

from __future__ import annotations

import hashlib
from pathlib import Path

from voidcode.core.events import EventType
from voidcode.core.storage.store import EventDraft, SessionStatus, SqliteStore
from voidcode.projections.trace import TraceProjector
from voidcode.sdk.codec import encode_provider_result, encode_tool_call, encode_tool_result
from voidcode.sdk.provider import ProviderTokenUsage, ProviderTurnResult
from voidcode.sdk.services import ArtifactReference
from voidcode.sdk.tools import OutputBounds, TextOutput, ToolCall, ToolSuccess
from voidcode.sdk.trace import SessionTraceReport


def _ev(kind: str, **payload: object) -> EventDraft:
    return EventDraft(kind, "core", "core", payload)


def test_trace_projects_span_tree_ttft_and_truncation_reread_rate(tmp_path: Path) -> None:
    with SqliteStore(":memory:") as store:
        rev = store.put_revision({})
        store.record_workspace_revision(str(tmp_path), rev)
        store.create_session("parent-s", str(tmp_path), rev)

        sha = hashlib.sha256(b"long output").hexdigest()
        ref = ArtifactReference(sha, 11, "text/plain; charset=utf-8")

        c_read_big = ToolCall("read", {"path": "big.py"}, "tc-1")
        c_reread_big = ToolCall("read", {"path": "big.py", "offset": 200}, "tc-2")
        c_shell = ToolCall("shell_exec", {"command": "pytest"}, "tc-3")
        c_read_art = ToolCall("read", {"path": f"artifact://{sha}", "byte_offset": 0}, "tc-4")
        c_grep_clip = ToolCall("grep", {"pattern": "TODO"}, "tc-5")
        c_glob_ok = ToolCall("glob", {"pattern": "*.py"}, "tc-6")

        r_read_big = ToolSuccess("read", TextOutput("partial...", bounds=OutputBounds(truncated=True, partial=True)))
        r_reread_big = ToolSuccess("read", TextOutput("rest...", bounds=OutputBounds(truncated=False, partial=False)))
        r_shell = ToolSuccess(
            "shell_exec",
            TextOutput("truncated head", bounds=OutputBounds(truncated=True, reference=ref)),
            result_reference=ref,
        )
        r_read_art = ToolSuccess("read", TextOutput("artifact bytes"))
        r_grep_clip = ToolSuccess("grep", TextOutput("clipped", bounds=OutputBounds(truncated=True)))
        r_glob_ok = ToolSuccess("glob", TextOutput("a.py"))

        turn1 = ProviderTurnResult(
            tool_calls=(c_read_big, c_reread_big, c_shell, c_read_art, c_grep_clip, c_glob_ok),
            usage=ProviderTokenUsage(input_tokens=120, output_tokens=30, cache_read_tokens=40, cost_usd=0.015),
            done_reason="tool_calls",
        )
        turn2 = ProviderTurnResult(
            output="all done",
            usage=ProviderTokenUsage(input_tokens=200, output_tokens=25, cache_read_tokens=50, cost_usd=0.02),
            done_reason="stop",
        )

        batch_seq = 3
        store.commit_staged(
            "parent-s",
            run_id="run-1",
            revision_id=rev,
            status=SessionStatus.COMPLETED,
            events=(
                _ev(EventType.USER_MESSAGE, content="inspect workspace"),
                _ev(EventType.PROVIDER_INTENT, provider="openai", model="gpt-5", dispatch_id="d1", logical_turn="1"),
                _ev(
                    EventType.MODEL_TURN,
                    dispatch_sequence=2,
                    dispatch_id="d1",
                    provider="openai",
                    model="gpt-5",
                    elapsed_ms=250,
                    ttft_ms=42,
                    result=encode_provider_result(turn1),
                ),
                # 1. Truncated read on big.py
                _ev(EventType.TOOL_INTENT, invocation_id="inv-1", batch_sequence=batch_seq, call=encode_tool_call(c_read_big), owner="files"),
                _ev(
                    EventType.TOOL_COMPLETED,
                    invocation_id="inv-1",
                    batch_sequence=batch_seq,
                    elapsed_ms=11,
                    call=encode_tool_call(c_read_big),
                    result=encode_tool_result(r_read_big),
                    fact_metadata={"owner": "files", "truncated": True, "reads": [{"path": str(tmp_path / "big.py"), "clipped": True}]},
                ),
                # 2. Recovery continuation read on big.py
                _ev(EventType.TOOL_INTENT, invocation_id="inv-2", batch_sequence=batch_seq, call=encode_tool_call(c_reread_big), owner="files"),
                _ev(
                    EventType.TOOL_COMPLETED,
                    invocation_id="inv-2",
                    batch_sequence=batch_seq,
                    elapsed_ms=8,
                    call=encode_tool_call(c_reread_big),
                    result=encode_tool_result(r_reread_big),
                    fact_metadata={"owner": "files", "truncated": False, "reads": [{"path": str(tmp_path / "big.py"), "clipped": False}]},
                ),
                # 3. Truncated shell_exec producing artifact://<sha>
                _ev(EventType.TOOL_INTENT, invocation_id="inv-3", batch_sequence=batch_seq, call=encode_tool_call(c_shell), owner="exec"),
                _ev(
                    EventType.TOOL_COMPLETED,
                    invocation_id="inv-3",
                    batch_sequence=batch_seq,
                    elapsed_ms=90,
                    call=encode_tool_call(c_shell),
                    result=encode_tool_result(r_shell),
                    fact_metadata={"owner": "exec", "truncated": True, "reads": []},
                ),
                # 4. Recovery read on artifact://<sha>
                _ev(EventType.TOOL_INTENT, invocation_id="inv-4", batch_sequence=batch_seq, call=encode_tool_call(c_read_art), owner="files"),
                _ev(
                    EventType.TOOL_COMPLETED,
                    invocation_id="inv-4",
                    batch_sequence=batch_seq,
                    elapsed_ms=5,
                    call=encode_tool_call(c_read_art),
                    result=encode_tool_result(r_read_art),
                    fact_metadata={"owner": "files", "truncated": False, "reads": [{"path": f"artifact://{sha}", "clipped": False}]},
                ),
                # 5. Unrecovered truncated grep
                _ev(EventType.TOOL_INTENT, invocation_id="inv-5", batch_sequence=batch_seq, call=encode_tool_call(c_grep_clip), owner="files"),
                _ev(
                    EventType.TOOL_COMPLETED,
                    invocation_id="inv-5",
                    batch_sequence=batch_seq,
                    elapsed_ms=14,
                    call=encode_tool_call(c_grep_clip),
                    result=encode_tool_result(r_grep_clip),
                    fact_metadata={"owner": "files", "truncated": True, "reads": []},
                ),
                # 6. Normal un-truncated glob
                _ev(EventType.TOOL_INTENT, invocation_id="inv-6", batch_sequence=batch_seq, call=encode_tool_call(c_glob_ok), owner="files"),
                _ev(
                    EventType.TOOL_COMPLETED,
                    invocation_id="inv-6",
                    batch_sequence=batch_seq,
                    elapsed_ms=4,
                    call=encode_tool_call(c_glob_ok),
                    result=encode_tool_result(r_glob_ok),
                    fact_metadata={"owner": "files", "truncated": False, "reads": []},
                ),
                # Model query side turn inside run-1
                _ev(
                    EventType.MODEL_QUERY,
                    provider="openai",
                    model="gpt-5-mini",
                    owner="compaction",
                    elapsed_ms=65,
                    usage={"input_tokens": 50, "output_tokens": 10, "cache_read_tokens": 0},
                    cost_usd=0.002,
                ),
                # Final provider turn & run completion
                _ev(EventType.PROVIDER_INTENT, provider="openai", model="gpt-5", dispatch_id="d2", logical_turn="2"),
                _ev(
                    EventType.MODEL_TURN,
                    dispatch_sequence=17,
                    dispatch_id="d2",
                    provider="openai",
                    model="gpt-5",
                    elapsed_ms=110,
                    ttft_ms=19,
                    result=encode_provider_result(turn2),
                ),
                _ev(EventType.RUN_COMPLETED, elapsed_ms=540, logical_turn="2"),
            ),
        )

        projector = TraceProjector(store)
        report = projector.report(store.session("parent-s"))

        assert report.session_id == "parent-s"
        assert report.through_sequence == 19
        assert len(report.spans) == 1
        run_span = report.spans[0]
        assert run_span.kind == "run"
        assert run_span.status == "completed"
        assert run_span.elapsed_ms == 540

        # Children of run_span: turn1, model_query, turn2
        assert [c.kind for c in run_span.children] == ["provider_turn", "model_query", "provider_turn"]
        t1, mq, t2 = run_span.children
        assert t1.ttft_ms == 42
        assert t1.elapsed_ms == 250
        assert t1.input_tokens == 120
        assert t1.output_tokens == 30
        assert t1.cache_read_tokens == 40
        assert t1.cost_usd == 0.015
        assert len(t1.children) == 6

        tool_read1, tool_reread1, tool_shell, tool_read_art, tool_grep, tool_glob = t1.children
        assert tool_read1.truncated is True and tool_read1.reread is False
        assert tool_reread1.truncated is False and tool_reread1.reread is True
        assert tool_shell.truncated is True and tool_shell.elapsed_ms == 90
        assert tool_read_art.reread is True and tool_read_art.truncated is False
        assert tool_grep.truncated is True and tool_grep.reread is False
        assert tool_glob.truncated is False and tool_glob.reread is False

        assert mq.owner == "compaction" and mq.elapsed_ms == 65 and mq.input_tokens == 50
        assert t2.ttft_ms == 19

        # Metrics: 6 total calls, 3 truncated (inv-1, inv-3, inv-5), 2 recovered (inv-1, inv-3), 2 re-reads (inv-2, inv-4)
        m = report.truncation
        assert m.total_tool_calls == 6
        assert m.truncated_results == 3
        assert m.recovered_truncated_results == 2
        assert m.reread_tool_calls == 2
        assert m.truncation_rate == 0.5
        assert abs((m.reread_rate or 0.0) - (2.0 / 3.0)) < 1e-9

        # Strict JSON round-trip via SessionTraceReport.from_payload
        decoded = SessionTraceReport.from_payload(report.as_payload())
        assert decoded == report

        # Sequence windowing skips outside sequences without crashing
        windowed = projector.report(store.session("parent-s"), since_sequence=15, until_sequence=19)
        assert windowed.truncation.total_tool_calls == 0
        assert windowed.span_count >= 2


def test_trace_marks_spans_degraded_when_source_payloads_do_not_decode(tmp_path: Path) -> None:
    with SqliteStore(":memory:") as store:
        rev = store.put_revision({})
        store.record_workspace_revision(str(tmp_path), rev)
        store.create_session("s", str(tmp_path), rev)
        call = ToolCall("read", {"path": "a.py"}, "tc-1")
        store.commit_staged(
            "s",
            run_id="run-1",
            revision_id=rev,
            status=SessionStatus.COMPLETED,
            events=(
                _ev(EventType.USER_MESSAGE, content="hi"),
                _ev(EventType.PROVIDER_INTENT, provider="openai", model="gpt-5", dispatch_id="d1", logical_turn="1"),
                # Corrupt provider result: usage cannot be projected.
                _ev(
                    EventType.MODEL_TURN,
                    dispatch_sequence=2,
                    dispatch_id="d1",
                    provider="openai",
                    model="gpt-5",
                    elapsed_ms=10,
                    result={"nonsense": True},
                ),
                _ev(EventType.TOOL_INTENT, invocation_id="inv-1", batch_sequence=3, call=encode_tool_call(call), owner="files"),
                # Corrupt tool result: bounds/targets cannot be projected from it.
                _ev(
                    EventType.TOOL_COMPLETED,
                    invocation_id="inv-1",
                    batch_sequence=3,
                    elapsed_ms=3,
                    call=encode_tool_call(call),
                    result={"nonsense": True},
                ),
                _ev(EventType.RUN_COMPLETED, elapsed_ms=20, logical_turn="1"),
            ),
        )

        report = TraceProjector(store).report(store.session("s"))

        (run_span,) = report.spans
        assert run_span.degraded is False
        (turn,) = run_span.children
        assert turn.kind == "provider_turn" and turn.degraded is True
        assert turn.input_tokens is None and turn.output_tokens is None
        (tool,) = turn.children
        assert tool.kind == "tool" and tool.degraded is True
        # Degradation survives the wire round-trip instead of vanishing.
        assert SessionTraceReport.from_payload(report.as_payload()) == report
