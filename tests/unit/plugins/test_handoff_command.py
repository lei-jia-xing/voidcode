"""Tests for ``/handoff`` command and generic client ``ViewAction`` handoff flows."""

from __future__ import annotations

from pathlib import Path

import pytest

from tests.fixtures.core_factory import open_core_for_test
from tests.fixtures.fake_services import FakeServices
from tests.fixtures.tui_stubs import StubClient, StubTerminal, settle_app
from voidcode.plugins.compaction import create_plugin
from voidcode.plugins.compaction.handoff import HandoffCommand
from voidcode.sdk import (
    Change,
    CommandInvocation,
    ContextHistory,
    ContextRecord,
    InvocationFinishedFact,
    MarkdownViewData,
    ModelQueryCancelled,
    ModelQueryUnavailable,
    ProviderMessage,
    ReadObservation,
    RunResult,
    RunSpec,
    SessionRow,
    SlashEntry,
    TranscriptEntry,
    ViewAction,
)
from voidcode.sdk.testing import make_tool_context
from voidcode.sdk.views import parse_view_data
from voidcode.tui.keys import Key
from voidcode.tui.terminal_app import CoreTuiApp
from voidcode.tui.views import InteractiveMarkdown


def _invocation(tmp_path: Path, *, goal: str = "") -> CommandInvocation:
    return CommandInvocation(
        context=make_tool_context(workspace=tmp_path, session_id="sess-source-123456"),
        name="handoff",
        arguments={"goal": goal} if goal else {},
    )


def _record(seq: int, role: str, text: str) -> ContextRecord:
    return ContextRecord(
        sequence=seq,
        payload_bytes=len(text.encode("utf-8")),
        safe_boundary=True,
        entry=TranscriptEntry(
            sequence=seq,
            run_id="run-1",
            revision_id="rev-1",
            source="core",
            content=ProviderMessage(role=role, content=text),  # type: ignore[arg-type]
        ),
    )


class _HandoffServices(FakeServices):
    def __init__(
        self,
        *,
        local_dir: Path | None = None,
        records: tuple[ContextRecord, ...] = (),
        facts: tuple[InvocationFinishedFact, ...] = (),
        model_answer: str | Exception | None = None,
    ) -> None:
        super().__init__(
            session_id="sess-source-123456",
            facts=list(facts),
            local_root=local_dir,
        )
        self._records = records
        self._handoff_model_answer = model_answer
        self.model_prompts: list[str] = []

    def read_context_history(self, *, after_sequence: int = 0, limit: int = 600) -> ContextHistory:
        del limit
        remaining = tuple(rec for rec in self._records if rec.sequence > after_sequence)
        return ContextHistory(records=remaining, reached_end=True)

    def model_query(
        self,
        prompt: str,
        *,
        system: str | None = None,
        model: str | None = None,
        max_output_tokens: int | None = None,
    ) -> str:
        del system, model, max_output_tokens
        self.model_prompts.append(prompt)
        if isinstance(self._handoff_model_answer, Exception):
            raise self._handoff_model_answer
        if self._handoff_model_answer is None:
            raise ModelQueryUnavailable("no model configured")
        return self._handoff_model_answer


def test_handoff_empty_session_returns_noop(tmp_path: Path) -> None:
    cmd = HandoffCommand()
    services = _HandoffServices(local_dir=tmp_path / "local")
    res = cmd.invoke(_invocation(tmp_path), services)
    assert res.status == "ok"
    assert res.data is not None and res.data["empty"] is True
    assert res.presentation is None
    assert not services.model_prompts


def test_handoff_structured_brief_collects_goal_files_and_local_plans(tmp_path: Path) -> None:
    local_dir = tmp_path / "local"
    plans_dir = local_dir / "sess-source-123456" / "plans"
    plans_dir.mkdir(parents=True)
    (plans_dir / "01-auth-migration.md").write_text(
        "# Auth Migration Plan\n\n- [x] Replace legacy cookie\n- [ ] Migrate OAuth callback\n",
        encoding="utf-8",
    )

    facts = (
        InvocationFinishedFact(
            session_id="sess-source-123456",
            run_id="run-1",
            revision_id="rev-1",
            logical_turn="1",
            event_sequence=2,
            tool_name="read",
            tool_call_id="c1",
            status="ok",
            reads=(
                ReadObservation(path="src/auth/config.py", content_hash="a" * 64),
                ReadObservation(path="src/auth/tokens.py", content_hash="b" * 64),
            ),
        ),
        InvocationFinishedFact(
            session_id="sess-source-123456",
            run_id="run-1",
            revision_id="rev-1",
            logical_turn="1",
            event_sequence=3,
            tool_name="edit",
            tool_call_id="c2",
            status="ok",
            changes=(Change(path="src/auth/tokens.py", operation="update"),),
        ),
    )
    records = (
        _record(1, "user", "Start migrating auth tokens to JWT."),
        _record(4, "assistant", "Updated src/auth/tokens.py; OAuth callback still pending."),
    )
    services = _HandoffServices(local_dir=local_dir, records=records, facts=facts, model_answer=None)
    res = HandoffCommand().invoke(_invocation(tmp_path, goal="Finish OAuth callback tests"), services)

    assert res.status == "ok"
    assert res.data is not None
    assert res.data["empty"] is False
    assert res.data["summary_source"] == "structured"
    assert res.data["modified_files"] == ("src/auth/tokens.py",)
    assert res.data["read_files"] == ("src/auth/config.py",)
    assert list(res.data["plans"]) == [{"uri": "local://plans/01-auth-migration.md", "title": "Auth Migration Plan"}]

    prompt = str(res.data["handoff_prompt"])
    assert "Finish OAuth callback tests" in prompt
    assert "src/auth/tokens.py" in prompt
    assert "local://plans/01-auth-migration.md" in prompt
    assert "Migrate OAuth callback" in prompt

    assert res.presentation is not None
    parsed = parse_view_data(res.presentation.view_type, res.presentation.data)
    assert isinstance(parsed, MarkdownViewData)
    assert [a.kind for a in parsed.actions] == ["new_session", "new_session", "seed_draft"]
    assert parsed.actions[0].arguments["draft"] == prompt
    assert parsed.actions[1].arguments["submit"] is True
    assert parsed.actions[2].arguments["draft"] == prompt


def test_handoff_model_distillation_and_visible_model_errors(tmp_path: Path) -> None:
    local_dir = tmp_path / "local"
    plans_dir = local_dir / "sess-source-123456" / "plans"
    plans_dir.mkdir(parents=True)
    (plans_dir / "02-db-pool.md").write_text("# DB Pool\n\n- [ ] Tune max connections\n", encoding="utf-8")

    records = (_record(1, "user", "Investigate connection pool leaks."),)
    services = _HandoffServices(
        local_dir=local_dir,
        records=records,
        model_answer="## Objective\nFix connection pool leak.\n\n## Next Steps\n- Add leak regression test.",
    )
    res = HandoffCommand().invoke(_invocation(tmp_path, goal="Fix pool leak"), services)
    assert res.status == "ok"
    assert res.data is not None
    assert res.data["summary_source"] == "model"
    assert "local://plans/02-db-pool.md" in str(res.data["handoff_prompt"])
    assert len(services.model_prompts) == 1
    assert "Fix pool leak" in services.model_prompts[0]

    # Genuine provider/cancellation errors fail visibly instead of silently degrading.
    failing = _HandoffServices(local_dir=local_dir, records=records, model_answer=ModelQueryCancelled("cancelled"))
    err = HandoffCommand().invoke(_invocation(tmp_path), failing)
    assert err.status == "error"
    assert err.error is not None and "cancelled" in err.error.lower()


def test_view_action_client_kinds_and_core_handoff_catalog(tmp_path: Path) -> None:
    action = ViewAction(label="Start fresh", kind="new_session", arguments={"draft": "hello"})
    assert action.action == "new_session"
    assert action.as_payload()["kind"] == "new_session"

    with pytest.raises(ValueError, match="prepare_input"):
        ViewAction(label="Bad", kind="new_session", prepare_input=True)
    with pytest.raises(ValueError, match="non-empty"):
        ViewAction(label="Bad", action="")

    plugin = create_plugin()
    assert any(
        cmd.definition.name == "handoff" and cmd.definition.entry == SlashEntry(argument="goal", hint="[next goal]") for cmd in plugin.commands
    )

    with open_core_for_test(tmp_path) as core:
        names = {desc.name: desc for desc in core.command_catalog().commands}
        assert "handoff" in names
        assert names["handoff"].owner == "compaction"


class _HandoffTuiClient(StubClient):
    def __init__(self) -> None:
        super().__init__(revision_id="rev-1", workspace="/ws")
        self._counter = 0
        self.created_ids: list[str] = []
        self.runs: list[tuple[str, str]] = []

    def create_session(self, session_id: str | None = None) -> SessionRow:
        self._counter += 1
        sid = session_id or f"handoff-new-{self._counter}"
        self.created_ids.append(sid)
        return SessionRow(
            session_id=sid,
            workspace=self.workspace,
            status="idle",
            active_revision_id=self.revision_id,
            run_id=None,
            turn=0,
            last_event_sequence=0,
        )

    def run(self, session_id: str, spec: RunSpec) -> RunResult:
        self.runs.append((session_id, spec.prompt))
        return RunResult(
            session_id=session_id,
            run_id="run-new-1",
            revision_id=self.revision_id,
            status="completed",
            output="done",
            error=None,
        )


def test_tui_markdown_overlay_executes_new_session_and_seed_draft_actions() -> None:
    client = _HandoffTuiClient()
    app = CoreTuiApp(client, session_id="orig-sess-1", terminal=StubTerminal(width=90, height=24))
    brief = "# Handoff\n\nContinue OAuth callback migration."

    # 1. new_session (draft mode): creates new session, switches, populates composer without sending.
    view = MarkdownViewData(
        content=brief,
        actions=(
            ViewAction(label="New session with draft", kind="new_session", arguments={"draft": brief}),
            ViewAction(label="New session & send now", kind="new_session", arguments={"draft": brief, "submit": True}),
            ViewAction(label="Load into current composer", kind="seed_draft", arguments={"draft": brief}),
        ),
    )
    app.state.overlays.show(InteractiveMarkdown(view, revision_id="rev-1", title="Session Handoff"))
    app._handle_overlay_key(Key("enter"))
    settle_app(app)

    assert app.state.session_id == "handoff-new-1"
    assert app.composer.value == brief
    assert client.runs == []

    # 2. seed_draft: populates composer in current session without creating another session.
    app.composer.set_text("")
    overlay2 = InteractiveMarkdown(view, revision_id="rev-1", title="Session Handoff")
    overlay2.selected_index = 2
    app.state.overlays.show(overlay2)
    app._handle_overlay_key(Key("enter"))
    assert app.state.session_id == "handoff-new-1"
    assert app.composer.value == brief

    # 3. new_session (submit=True): creates another fresh session and dispatches first turn immediately.
    overlay3 = InteractiveMarkdown(view, revision_id="rev-1", title="Session Handoff")
    overlay3.selected_index = 1
    app.state.overlays.show(overlay3)
    app._handle_overlay_key(Key("enter"))
    settle_app(app)

    assert app.state.session_id == "handoff-new-2"
    assert client.runs == [("handoff-new-2", brief)]


def test_handoff_immediately_after_plan_detects_active_plan_query(tmp_path: Path) -> None:
    from collections.abc import Mapping

    class _PlanQueryServices(_HandoffServices):
        def query(self, name: str, arguments: Mapping[str, object] | None = None) -> Mapping[str, object] | None:
            _ = arguments
            if name == "plan.active":
                return {"plan_uri": "local://plans/01-oauth.md", "focus": "OAuth PKCE migration"}
            return super().query(name, arguments)

    services = _PlanQueryServices(local_dir=tmp_path / "missing-local")
    res = HandoffCommand().invoke(_invocation(tmp_path), services)
    assert res.status == "ok"
    assert res.data is not None
    assert res.data["empty"] is False
    assert list(res.data["plans"]) == [{"uri": "local://plans/01-oauth.md", "title": "OAuth PKCE migration"}]
    assert "local://plans/01-oauth.md" in str(res.data["handoff_prompt"])
