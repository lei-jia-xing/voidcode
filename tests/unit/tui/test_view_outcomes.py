"""Concrete overlay outcome contracts: typed results, frozen snapshots, key routing."""

from __future__ import annotations

from dataclasses import FrozenInstanceError

import pytest

from voidcode.sdk._ask_models import (
    AskMultiSelect,
    AskRequest,
)
from voidcode.sdk.services import ArtifactPage, ArtifactReference
from voidcode.sdk.views import ChoiceOption, FormField, FormViewData
from voidcode.tui.artifact_viewer import ArtifactOpenRequested, ArtifactPageRequested, ArtifactSource, InteractiveArtifactViewer
from voidcode.tui.keys import Key
from voidcode.tui.views import (
    AskAnswered,
    AskCancelled,
    InteractiveAsk,
    InteractiveForm,
    OverlayActionSelected,
    OverlayCancelled,
)


def test_overlay_action_outcome_snapshots_and_freezes_arguments() -> None:
    arguments: dict[str, object] = {"target": "a"}
    outcome = OverlayActionSelected(action="demo.open", arguments=arguments)
    arguments["target"] = "b"
    assert outcome.arguments == {"target": "a"}
    with pytest.raises(TypeError):
        outcome.arguments["target"] = "c"  # ty: ignore[invalid-assignment]
    with pytest.raises(FrozenInstanceError):
        outcome.action = "other"  # ty: ignore[invalid-assignment]


def test_form_prefill_is_a_bounded_json_snapshot() -> None:
    initial: dict[str, object] = {"blob": {"nested": [1]}}
    form = InteractiveForm(
        FormViewData(
            fields=(FormField(name="blob", label="Blob"),),
            action="demo.save",
            initial_values=initial,
        )
    )
    initial["blob"] = {"nested": [2]}  # type: ignore[index]
    assert form.values == {"blob": {"nested": (1,)}}
    assert form.handle_key(Key("ctrl+s")) is None
    assert "must be text" in (form.validation_error or "")


def test_ask_overlay_returns_typed_answer_and_cancel_outcomes() -> None:
    request = AskRequest(
        request_id="ask-1",
        session_id="s1",
        revision_id="rev-1",
        owner="core",
        title="Ask",
        questions=(
            FormField(name="name", label="Name"),
            AskMultiSelect(name="tags", label="Tags", options=(ChoiceOption(id="a", label="A"),), required=False),
        ),
        context=(),
        media=(),
        timeout_ms=None,
    )
    overlay = InteractiveAsk(request)
    overlay.handle_key(Key("paste", text="Ada"))
    overlay.handle_key(Key("tab"))
    overlay.handle_key(Key("space"))
    outcome = overlay.handle_key(Key("ctrl+s"))
    assert isinstance(outcome, AskAnswered)
    assert outcome.request_id == "ask-1"
    assert outcome.values == {"name": "Ada", "tags": ["a"]}
    assert overlay.handle_key(Key("esc")) == AskCancelled(request_id="ask-1")


def test_artifact_overlay_returns_typed_page_cancel_and_open_outcomes() -> None:
    digest = "a" * 64
    reference = ArtifactReference(sha256=digest, bytes=4, media_type="text/plain")
    sources = (ArtifactSource(label="source", sha256=digest, reference=reference),)
    viewer = InteractiveArtifactViewer(sources, revision_id="rev-1", session_id="s1", title="Artifact")
    assert viewer.handle_key(Key("esc")) == OverlayCancelled()
    request_id = viewer.begin_loading(0)
    assert viewer.accept_page(request_id, ArtifactPage(artifact=reference, offset=0, data=b"abc", eof=False))
    assert viewer.handle_key(Key("pageDown")) == ArtifactPageRequested(offset=3)
    assert isinstance(viewer.handle_key(Key("o")), ArtifactOpenRequested)


def test_ask_multiselect_toggles_with_x_and_approval_reason_exits_on_esc() -> None:
    from voidcode.sdk.tools import ToolCall
    from voidcode.tui.gates import ApprovalGate
    from voidcode.tui.views import InteractiveApproval

    request = AskRequest(
        request_id="ask-2",
        session_id="s1",
        revision_id="rev-1",
        owner="core",
        title="Ask",
        questions=(AskMultiSelect(name="tags", label="Tags", options=(ChoiceOption(id="a", label="A"),), required=False),),
        context=(),
        media=(),
        timeout_ms=None,
    )
    overlay = InteractiveAsk(request)
    overlay.handle_key(Key("x"))
    outcome = overlay.handle_key(Key("ctrl+s"))
    assert isinstance(outcome, AskAnswered)
    assert outcome.values == {"tags": ["a"]}

    approval = InteractiveApproval(
        ApprovalGate(call=ToolCall(tool_name="exec", arguments={"cmd": "ls"}), request_id="appr-1", run_id="run-1", revision_id="rev-1")
    )
    approval.handle_key(Key("shift+tab"))
    approval.render_rows(100)
    approval.acknowledge_painted()
    assert approval.handle_key(Key("enter")) is None
    assert approval.reason_mode is True
    assert approval.handle_key(Key("paste", text="nope")) is None
    assert approval.handle_key(Key("esc")) is None
    assert approval.reason_mode is False
    assert approval.reason_input == ""


def test_ask_context_and_labels_markdown_without_actions_and_approval_paging() -> None:
    from voidcode.sdk.tools import ApprovalDiffPreview, ToolCall
    from voidcode.sdk.views import FormField, MarkdownViewData
    from voidcode.tui.gates import ApprovalGate
    from voidcode.tui.views import InteractiveApproval, InteractiveMarkdown

    # Single-select renders option label + options list and AskMultiSelect renders context.
    ask_overlay = InteractiveAsk(
        AskRequest(
            request_id="ask-ctx",
            session_id="s1",
            revision_id="rev-1",
            owner="core",
            title="Pick",
            questions=(
                FormField(name="env", label="Environment", options=(ChoiceOption(id="prod", label="Production"),)),
                AskMultiSelect(name="tags", label="Tags", options=(ChoiceOption(id="a", label="Alpha"),), required=False, context="optional tags"),
            ),
            context=(),
            media=(),
            timeout_ms=None,
        )
    )
    ask_text = "\n".join(ask_overlay.render_rows(80))
    assert "Production" in ask_text
    assert "optional tags" in ask_text
    assert "Ctrl+S" in ask_text

    # Markdown overlay without actions drops Tab/Enter hints.
    md = InteractiveMarkdown(MarkdownViewData(content="hello world"), title="Docs")
    md_text = "\n".join(md.render_rows(60, max_rows=10))
    assert "Tab action" not in md_text
    assert "Esc close" in md_text

    # Approval with diff preview omits duplicate JSON arguments and pages by body budget.
    before = "\n".join(f"line-{i}" for i in range(40))
    after = before + "\nline-40"
    approval = InteractiveApproval(
        ApprovalGate(
            call=ToolCall(tool_name="edit", arguments={"path": "a.py", "oldString": before, "newString": after}),
            request_id="appr-diff",
            run_id="run-1",
            revision_id="rev-1",
            preview=ApprovalDiffPreview(path="a.py", before=before, after=after),
        )
    )
    rendered = "\n".join(approval.render_rows(80, max_rows=12))
    assert "arguments:" not in rendered
    assert approval.scroll == 0
    approval.handle_key(Key("pageDown"))
    assert approval.scroll > 1
    approval.handle_key(Key("pageUp"))
    assert approval.scroll == 0


def test_interactive_form_scrolls_to_keep_active_field_visible() -> None:
    fields = tuple(FormField(name=f"f{i}", label=f"Field {i}", required=False) for i in range(10))
    form = InteractiveForm(FormViewData(fields=fields, action="demo.save"))
    top_text = "\n".join(form.render_rows(60, max_rows=7))
    assert "Field 0" in top_text
    assert "more below" in top_text
    for _ in range(9):
        form.handle_key(Key("down"))
    bottom_text = "\n".join(form.render_rows(60, max_rows=7))
    assert "Field 9" in bottom_text
    assert "more above" in bottom_text


def test_markdown_overlay_reuses_body_until_view_width_or_styles_change(monkeypatch: pytest.MonkeyPatch) -> None:
    from voidcode.sdk.views import MarkdownViewData
    from voidcode.tui import view_overlays
    from voidcode.tui.styles import Styles

    calls: list[int] = []
    actual_render = view_overlays.render_markdown

    def counted(data: MarkdownViewData, width: int, styles: Styles) -> list[str]:
        calls.append(width)
        return actual_render(data, width, styles)

    monkeypatch.setattr(view_overlays, "render_markdown", counted)
    content = "\n\n".join(f"Paragraph {index:03}" for index in range(100))
    initial = MarkdownViewData(content=content)
    panel = view_overlays.InteractiveMarkdown(initial)
    styles = Styles(None)
    rendered = panel.render_rows(80, styles, max_rows=12)
    assert "Lines 1" in "\n".join(rendered)
    panel.handle_key(Key("down"))
    moved = panel.render_rows(80, styles, max_rows=12)
    assert "Lines 2" in "\n".join(moved)
    assert moved != rendered and calls == [76]

    panel.render_rows(80, styles, max_rows=20)
    panel.view = MarkdownViewData(content=content)
    panel.render_rows(80, styles)
    assert calls == [76]

    panel.render_rows(40, styles)
    assert calls == [76, 36]
    new_style = Styles(None)
    panel.render_rows(40, new_style)
    assert calls == [76, 36, 36]

    panel.view = MarkdownViewData(content="Replacement body")
    changed = "\n".join(panel.render_rows(40, new_style))
    assert "Replacement body" in changed and "Paragraph" not in changed
    assert calls == [76, 36, 36, 36]
    assert panel.scroll == 0
