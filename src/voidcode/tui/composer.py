"""Stable composer facade: one editor state machine assembled from cohesive mixins.

Editing primitives live in ``composer_editing``, submitted-prompt history in
``composer_history``, popup state in ``composer_completion``, key handlers in
``composer_keys``, frame rendering in ``composer_rendering``, and the pure
cell-safe text math in ``composer_text``. ``Composer`` stays the single public
object used by ``CoreTuiApp`` and tests.
"""

from __future__ import annotations

import time
from collections.abc import Callable
from typing import Final

from .composer_completion import ComposerCompletion
from .composer_editing import ComposerEditing
from .composer_history import ComposerHistory, DraftSnapshot, EditHistory
from .composer_keys import ComposerKeys
from .composer_rendering import _FRAMES, ComposerRendering
from .composer_text import _PasteBlock
from .composer_types import SHELL_ESCAPE_PREFIX, ComposerAction, ComposerOutcome
from .formatting import display_chord
from .formatting import normalize_chord as _normalize_chord
from .keys import Key
from .styles import Styles

__all__ = ["SHELL_ESCAPE_PREFIX", "Composer", "ComposerAction", "ComposerOutcome"]

#: The native terminal cursor is the sole insertion-point indicator.

_NON_TEXT_KEYS = frozenset({"unknown", "paste"})


class Composer(ComposerCompletion, ComposerEditing, ComposerHistory, ComposerKeys, ComposerRendering):
    """Pure editor state machine and row renderer."""

    def __init__(
        self,
        *,
        styles: Styles | None = None,
        width: int,
        placeholder: str = "",
        max_height: int = 10,
        style: str = "box",
        gutter: str = "prompt",
        padding: str = "normal",
        clock: Callable[[], float] | None = None,
    ) -> None:
        self._styles = styles if styles is not None else Styles()
        self._width = max(1, width)
        self._placeholder = placeholder
        self._max_height = max(1, max_height)
        self._style = style
        self._gutter = gutter
        self._padding = padding
        self._clock = time.monotonic if clock is None else clock
        self._text = ""
        self._cursor = 0
        self._edits = EditHistory()
        self._cleared_draft: DraftSnapshot | None = None
        self._history: list[str] = []
        self._history_index: int | None = None
        self._history_draft: DraftSnapshot | None = None
        self._paste_blocks: list[_PasteBlock] = []
        self._last_interrupt = float("-inf")
        self._scroll = 0
        self._cursor_position: tuple[int, int] | None = None
        self._completion: tuple[str, ...] = ()
        self._completion_index = 0
        self._completion_range: tuple[int, int] | None = None
        self.completion_descriptions: dict[str, str] = {}
        self.completion_groups: set[str] = set()
        self.completion_path_candidates: frozenset[str] = frozenset()
        self.completion_preview: str = ""
        self.completion_notice: str = ""
        self.input_label = ""
        self.input_label_slot = "accent"

    # -- accessors ---------------------------------------------------------

    @property
    def value(self) -> str:
        """Current draft text."""
        return self._text

    @property
    def cursor(self) -> int:
        """Caret offset in the draft (grapheme-snapped by editing keys)."""
        return self._cursor

    @property
    def cursor_position(self) -> tuple[int, int] | None:
        """Native cursor location in the most recently rendered composer frame."""
        return self._cursor_position

    @property
    def paste_blocks(self) -> tuple[tuple[int, int, bool], ...]:
        """Folded paste spans as ``(start, end, collapsed)`` in true-text offsets."""
        return tuple((block.start, block.end, block.collapsed) for block in self._paste_blocks)

    @property
    def display_text(self) -> str:
        """Draft with collapsed blocks replaced by their single-row badges."""
        text, _ = self._display_text_and_cursor()
        return text

    def set_max_height(self, height: int) -> None:
        self._max_height = max(1, height)

    def set_width(self, width: int) -> None:
        self._width = max(1, width)

    def set_styles(self, styles: Styles) -> None:
        self._styles = styles

    def set_chrome(self, *, style: str, gutter: str, padding: str) -> None:
        self._style = style
        self._gutter = gutter
        self._padding = padding

    def status_width(self) -> int:
        """Width reserved for the single app-owned statusline row."""
        frame = _FRAMES[self._style]
        inset = 2 if (frame.sides or frame.status_dock == "band" or frame.rail) else 1 if frame.sidebar else 0
        return max(1, self._width - inset)

    def input_height(self, terminal_height: int, *, status_visible: bool = True) -> int:
        """Input capacity after fixed frame, padding, and status-dock rows."""
        frame = _FRAMES[self._style]
        fixed = int(frame.top_rule) + int(frame.bottom_rule)
        if self._padding == "normal":
            fixed += 2
        if status_visible:
            fixed += 1
        return max(1, min(10, terminal_height - fixed))

    def clear(self) -> None:
        """Drop the draft and any history browsing state."""
        self.reset_local_recovery()
        self._text = ""
        self._cursor = 0
        self._history_index = None
        self._paste_blocks = []
        self._scroll = 0
        self.set_completion(())

    def set_text(self, text: str) -> None:
        """Replace the draft with ``text`` (history insertion); the caret lands at the end."""
        self.reset_local_recovery()
        self._text = text
        self._cursor = len(text)
        self._history_index = None
        self._paste_blocks = []
        self._scroll = 0
        self.set_completion(())

    def replace_draft_as_edit(self, text: str) -> bool:
        """Replace the draft as one undoable editor operation, leaving no-ops intact."""
        if text == self._text:
            return False
        self._before_edit()
        self._restore_draft(DraftSnapshot(text, len(text), ()))
        return True

    @staticmethod
    def owns_key(name: str) -> bool:
        """Whether the composer itself consumes this key name (never a catalog chord)."""
        return _normalize_chord(name) in _KEYMAP

    # -- key handling ------------------------------------------------------

    def handle_key(self, key: Key) -> ComposerOutcome:
        """Fold one key into the composer; report what the app should do."""
        name = key.name
        handler = _KEYMAP.get(_normalize_chord(name))
        if handler is not None:
            self._edits.typing = False
            return handler(self, key)
        if key.text and name not in _NON_TEXT_KEYS:
            self._insert(key.text, typing=True)
        return ComposerOutcome()

    def _submit(self) -> ComposerOutcome:
        text = self._text
        if not text.strip():
            return ComposerOutcome()
        self._push_history(text)
        self.clear()
        return ComposerOutcome(ComposerAction.SUBMIT, text)


# Dispatch and /hotkeys are projections of the same ordered action groups.
type KeyHandler = Callable[[Composer, Key], ComposerOutcome]
_BINDINGS: Final[tuple[tuple[tuple[str, ...], KeyHandler, str], ...]] = (
    (("enter",), Composer._key_enter, "Submit prompt or accept completion"),
    (("shift+enter", "alt+enter", "ctrl+j", "ctrl+enter"), Composer._key_newline, "Insert newline"),
    (("tab",), Composer._key_tab, "Complete command, argument, or @path"),
    (("up",), Composer._key_up, "Move up, recall cleared draft, or browse older history"),
    (("down",), Composer._key_down, "Move down or return to newer history"),
    (("left",), Composer._key_left, "Previous character"),
    (("right",), Composer._key_right, "Next character"),
    (("home", "ctrl+a"), Composer._key_home, "Beginning of line"),
    (("end", "ctrl+e"), Composer._key_end, "End of line"),
    (("alt+left", "alt+b", "ctrl+left"), Composer._key_word_left, "Previous word"),
    (("alt+right", "alt+f", "ctrl+right"), Composer._key_word_right, "Next word"),
    (("backspace",), Composer._key_backspace, "Delete previous character"),
    (("delete", "ctrl+d"), Composer._key_delete, "Delete next character (Ctrl+D on empty: quit)"),
    (("ctrl+w", "alt+backspace", "ctrl+backspace"), Composer._key_delete_word_back, "Delete previous word"),
    (("alt+delete", "alt+d"), Composer._key_delete_word_forward, "Delete next word"),
    (("ctrl+u",), Composer._key_ctrl_u, "Delete to beginning of line"),
    (("ctrl+k",), Composer._key_ctrl_k, "Delete to end of line"),
    (("ctrl+-", "ctrl+_"), Composer._key_undo, "Undo draft edit"),
    (("ctrl+y",), Composer._key_redo, "Redo draft edit"),
    (("alt+e", "shift+alt+e"), Composer._key_expand, "Expand or fold paste block"),
    (("alt+c", "shift+alt+c"), Composer._key_copy, "Copy paste block"),
    (("alt+x", "shift+alt+x"), Composer._key_delete_block, "Delete paste block"),
    (("escape",), Composer._key_escape, "Close popup or cancel active run"),
    (("ctrl+c",), Composer._key_ctrl_c, "Clear draft (Up restores); cancel active run; twice on empty to quit"),
    (("paste",), Composer._key_paste, ""),
)
_KEYMAP: Final[dict[str, KeyHandler]] = {name: handler for names, handler, _ in _BINDINGS for name in names}


def editor_hotkeys(shadowed: set[str]) -> tuple[tuple[str, str], ...]:
    return tuple(
        (" / ".join(display_chord(name) for name in names if name not in shadowed), label)
        for names, _, label in _BINDINGS
        if label and any(name not in shadowed for name in names)
    )
