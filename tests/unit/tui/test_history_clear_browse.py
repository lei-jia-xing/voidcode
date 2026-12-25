"""Clearing a history entry must not discard its hidden unsent draft."""

import pytest

from voidcode.tui.composer import Composer
from voidcode.tui.keys import Key
from voidcode.tui.styles import Styles


@pytest.mark.parametrize("direct_down", [True, False])
def test_clear_while_browsing_keeps_hidden_paste_and_history_position(direct_down: bool) -> None:
    composer = Composer(styles=Styles(None), width=60, max_height=5)
    composer.load_history(("first", "second"))
    composer.handle_key(Key("paste", "important multiline unreleased text\n" * 12))
    composer.handle_key(Key("left"))
    before = composer.value, composer.cursor, composer.paste_blocks
    assert before[2]
    composer.handle_key(Key("up"))
    # A multiline display may require one more Up to reach history at its top.
    if composer.value != "second":
        composer.handle_key(Key("up"))
    assert composer.value == "second"
    composer.handle_key(Key("up"))
    assert composer.value == "first"
    composer.clear_for_recall()
    assert composer.value == "" and composer.can_recall_cleared
    state = composer.session_draft()
    composer.clear()
    composer.load_history(("first", "second"))
    composer.restore_session_draft(state)
    assert composer.can_recall_cleared
    if not direct_down:
        composer.handle_key(Key("up"))
        assert composer.value == "first"
    composer.handle_key(Key("down"))
    assert composer.value == "second"
    composer.handle_key(Key("down"))
    assert (composer.value, composer.cursor, composer.paste_blocks) == before
    assert not composer.can_recall_cleared
