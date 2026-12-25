"""Generic plugin confirmations must show the requested scope and decision."""

from __future__ import annotations

import pytest
from rich import box

from voidcode.sdk.views import ConfirmationViewData
from voidcode.tui.keys import Key
from voidcode.tui.term import visible_width
from voidcode.tui.views import ConfirmationDecided, InteractiveConfirmation


@pytest.mark.parametrize("panel_box", [None, box.ROUNDED])
def test_confirmation_long_context_pages_without_hiding_actions(panel_box: box.Box | None) -> None:
    message = "SCOPE-BEGIN\n" + "\n".join(f"scope-{i:02d}" for i in range(40)) + "\nSCOPE-END"
    confirmation = InteractiveConfirmation(ConfirmationViewData(request_id="req-1", message=message))

    def render() -> str:
        rows = confirmation.render_rows(40, max_rows=12, panel_box=panel_box)
        assert len(rows) <= 12
        assert all(visible_width(row) <= 40 for row in rows)
        assert "Action Confirmation" in "\n".join(rows)
        assert "Enter confirm" in "\n".join(rows)
        return "\n".join(rows)

    assert "SCOPE-BEGIN" in render()
    assert "SCOPE-END" not in render()
    seen = ""
    for _ in range(30):
        confirmation.handle_key(Key("pageDown"))
        seen += render()
    assert "SCOPE-END" in seen and "req-1" in seen
    confirmation.handle_key(Key("home"))
    assert "SCOPE-BEGIN" in render()
    confirmation.handle_key(Key("tab"))
    assert confirmation.handle_key(Key("enter")) is None
    # Rendering alone is no acknowledgement.
    assert "Selected:" in render()
    assert confirmation.handle_key(Key("enter")) is None
    confirmation.acknowledge_painted()
    assert confirmation.handle_key(Key("enter")) == ConfirmationDecided(request_id="req-1", decision="allow")


def test_confirmation_cannot_commit_unpainted_or_clipped_selection() -> None:
    confirmation = InteractiveConfirmation(ConfirmationViewData(request_id="req-2", message="Important scope", actions=("deny", "allow")))
    confirmation.handle_key(Key("shift+tab"))
    # A terminal far too small to show the confirmation cannot acknowledge it.
    confirmation.render_rows(24, max_rows=3)
    confirmation.acknowledge_painted()
    assert confirmation.handle_key(Key("enter")) is None
    confirmation.render_rows(80, max_rows=20)
    confirmation.acknowledge_painted()
    # Selecting another action invalidates the acknowledgement, even if a
    # burst of navigation wraps back to the same action.
    confirmation.handle_key(Key("tab"))
    confirmation.handle_key(Key("tab"))
    assert confirmation.handle_key(Key("enter")) is None
    confirmation.render_rows(80, max_rows=20)
    confirmation.acknowledge_painted()
    confirmation.handle_key(Key("paste", text="\t\n"))
    assert confirmation.handle_key(Key("enter")) is None
    assert confirmation.handle_key(Key("esc")) == ConfirmationDecided(request_id="req-2", decision="deny")
