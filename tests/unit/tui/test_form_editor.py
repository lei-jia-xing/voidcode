"""Shared form draft editing and visible focus under a constrained viewport."""

import pytest
from rich import box
from rich.text import Text

from voidcode.sdk.views import ChoiceOption, FormField, FormViewData
from voidcode.tui.keys import Key
from voidcode.tui.view_forms import InteractiveForm
from voidcode.tui.view_outcomes import OverlayActionSelected, OverlayCancelled


@pytest.mark.parametrize("panel_box", [None, box.ROUNDED])
def test_long_prefill_keeps_caret_and_other_fields_visible(panel_box) -> None:
    value = "HEAD-MARK " + "word " * 250 + " END-MARK"
    form = InteractiveForm(
        FormViewData(
            fields=(
                FormField(name="text", label="Task text", field_type="multiline"),
                FormField(name="action", label="Operation", options=(ChoiceOption("keep", "Keep"), ChoiceOption("change", "Change"))),
                FormField(name="reason", label="Block reason", required=False),
            ),
            action="demo.save",
            initial_values={"text": value, "action": "keep"},
            arguments={"revision": 42},
        )
    )

    def visible() -> str:
        rows = form.render_rows(40, panel_box=panel_box, max_rows=15)
        assert len(rows) <= 15
        return "\n".join(Text.from_ansi(row).plain for row in rows)

    first = visible()
    assert "END-MARK▏" in first and "HEAD-MARK" not in first
    assert "Operation" in first and "Block reason" in first and "Ctrl+S submit" in first
    for _ in range(4):
        form.handle_key(Key("left"))
    form.handle_key(Key("x", text="X"))
    amended = value[:-4] + "X" + value[-4:]
    assert form.values["text"] == amended
    assert "X▏MARK" in visible()

    form.handle_key(Key("home"))
    assert "▏HEAD-MARK" in visible()
    form.handle_key(Key("end"))
    assert "XMARK▏" in visible()
    form.handle_key(Key("tab"))
    form.handle_key(Key("right"))
    form.handle_key(Key("tab"))
    form.handle_key(Key("left"))
    assert "reason" not in form.values and "reason" not in form.dirty_fields
    form.handle_key(Key("shift+tab"))
    form.handle_key(Key("shift+tab"))
    assert "XMARK▏" in visible()
    outcome = form.handle_key(Key("ctrl+s"))
    assert outcome == OverlayActionSelected(action="demo.save", arguments={"text": amended, "action": "change", "revision": 42})
    assert form.handle_key(Key("esc")) == OverlayCancelled()


def test_form_unicode_and_multiline_navigation_keeps_exact_draft() -> None:
    form = InteractiveForm(
        FormViewData(fields=(FormField("text", "Text", "multiline"),), action="demo.save", initial_values={"text": "a\u0301x\n你好"})
    )
    form.handle_key(Key("home"))
    form.handle_key(Key("up"))
    form.handle_key(Key("delete"))
    assert form.values["text"] == "x\n你好"
    form.handle_key(Key("end"))
    form.handle_key(Key("enter"))
    form.handle_key(Key("paste", text="first\nsecond"))
    form.handle_key(Key("down"))
    form.handle_key(Key("end"))
    form.handle_key(Key("backspace"))
    assert form.values["text"] == "x\nfirst\nsecond\n你"
    form.handle_key(Key("ctrl+home"))
    form.handle_key(Key("paste", text="\x1b"))
    screen = "\n".join(Text.from_ansi(row).plain for row in form.render_rows(30, max_rows=12))
    assert "\\x1b" in screen
    assert form.values["text"] == "\x1bx\nfirst\nsecond\n你"


def test_ask_answer_editors_keep_unicode_carets_and_missing_values_distinct() -> None:
    from voidcode.sdk._ask_models import AskRequest
    from voidcode.tui.view_forms import InteractiveAsk
    from voidcode.tui.view_outcomes import AskAnswered

    ask = InteractiveAsk(
        AskRequest(
            request_id="req-1",
            session_id="s1",
            revision_id="rev-1",
            owner="ask",
            title="Clarify",
            questions=(
                FormField(name="explanation", label="Explanation", field_type="multiline"),
                FormField(name="optional", label="Optional", required=False),
            ),
            context=(),
            media=(),
            timeout_ms=None,
        )
    )
    ask.handle_key(Key("paste", text="a\u0301x\n你好"))
    ask.handle_key(Key("home"))
    ask.handle_key(Key("up"))
    ask.handle_key(Key("delete"))
    assert ask.values["explanation"] == "x\n你好"
    ask.handle_key(Key("end"))
    ask.handle_key(Key("enter"))
    ask.handle_key(Key("paste", text="first\nsecond"))
    ask.handle_key(Key("down"))
    ask.handle_key(Key("end"))
    ask.handle_key(Key("backspace"))
    assert ask.values["explanation"] == "x\nfirst\nsecond\n你"
    ask.handle_key(Key("tab"))
    ask.handle_key(Key("left"))
    ask.handle_key(Key("backspace"))
    assert "optional" not in ask.values
    ask.handle_key(Key("shift+tab"))
    screen = "\n".join(Text.from_ansi(row).plain for row in ask.render_rows(30, max_rows=12))
    assert "你▏" in screen and "Ctrl+S submit" in screen
    answer = ask.handle_key(Key("ctrl+s"))
    assert isinstance(answer, AskAnswered)
    assert answer.values == {"explanation": "x\nfirst\nsecond\n你"}
