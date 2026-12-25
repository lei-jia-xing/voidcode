"""Composer submitted-prompt history and draft restoration while browsing."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING

from .composer_text import _PasteBlock
from .composer_types import HISTORY_DEPTH

if TYPE_CHECKING:
    from .composer import Composer


@dataclass(frozen=True, slots=True)
class DraftSnapshot:
    """One local edit boundary; paste spans cannot alias live mutable blocks."""

    text: str
    cursor: int
    blocks: tuple[tuple[int, int, bool], ...]


@dataclass(frozen=True, slots=True)
class ComposerSessionDraft:
    """Session-owned editor state, including recoverable drafts and edit boundaries."""

    current: DraftSnapshot
    cleared: DraftSnapshot | None
    undo: tuple[DraftSnapshot, ...]
    redo: tuple[DraftSnapshot, ...]
    history_draft: DraftSnapshot | None
    history_index: int | None


class EditHistory:
    """Bound retained text as well as depth, keeping the most recent edit recoverable."""

    def __init__(self) -> None:
        self.undo: list[DraftSnapshot] = []
        self.redo: list[DraftSnapshot] = []
        self.typing = False

    @staticmethod
    def push(stack: list[DraftSnapshot], draft: DraftSnapshot) -> None:
        stack.append(draft)
        while len(stack) > 1 and (len(stack) > 32 or sum(len(item.text) for item in stack) > 1024 * 1024):
            del stack[0]


class ComposerHistory:
    """Bounded history, draft snapshot, and paste-block restoration."""

    def _snapshot(self: Composer) -> DraftSnapshot:
        return DraftSnapshot(self._text, self._cursor, self.paste_blocks)

    def _restore_draft(self: Composer, draft: DraftSnapshot) -> None:
        self._text = draft.text
        self._cursor = draft.cursor
        self._paste_blocks = [_PasteBlock(*block) for block in draft.blocks]
        self._scroll = 0
        self._edited()

    def _before_edit(self: Composer, *, typing: bool = False) -> None:
        edits = self._edits
        if not (typing and edits.typing):
            edits.push(edits.undo, self._snapshot())
        edits.typing = typing
        edits.redo.clear()

    def _step_edit(self: Composer, *, redo: bool) -> None:
        edits = self._edits
        source, target = (edits.redo, edits.undo) if redo else (edits.undo, edits.redo)
        if source:
            edits.push(target, self._snapshot())
            self._restore_draft(source.pop())

    def session_draft(self: Composer) -> ComposerSessionDraft | None:
        if not self.has_recoverable_draft and self._history_draft is None:
            return None
        return ComposerSessionDraft(
            self._snapshot(),
            self._cleared_draft,
            tuple(self._edits.undo),
            tuple(self._edits.redo),
            self._history_draft,
            self._history_index,
        )

    def restore_session_draft(self: Composer, state: ComposerSessionDraft | None) -> None:
        self.clear()
        if state is None:
            return
        self._restore_draft(state.current)
        self._cleared_draft = state.cleared
        self._edits.undo = list(state.undo)
        self._edits.redo = list(state.redo)
        index = state.history_index
        recalled_text = state.current.text or (state.cleared.text if state.cleared is not None else "")
        if index is not None and 0 <= index < len(self._history) and self._history[index] == recalled_text:
            self._history_index = index
            self._history_draft = state.history_draft

    def reset_local_recovery(self: Composer) -> None:
        self._edits = EditHistory()
        self._cleared_draft = None
        self._history_draft = None

    @property
    def has_recoverable_draft(self: Composer) -> bool:
        return bool(self._text or self._cleared_draft or self._edits.undo or self._edits.redo)

    @property
    def can_recall_cleared(self: Composer) -> bool:
        return not self._text and self._cleared_draft is not None

    def clear_for_recall(self: Composer) -> None:
        """Clear without treating unsent text as a submitted history entry."""
        if self._text:
            draft = self._snapshot()
            # Clearing a browsed history entry is not abandoning its original
            # unsent draft. Keep the browse position until recall/navigation.
            history_index = self._history_index
            history_draft = self._history_draft if history_index is not None else None
            self.clear()
            self._cleared_draft = draft
            self._history_index = history_index
            self._history_draft = history_draft

    @property
    def history(self: Composer) -> tuple[str, ...]:
        """The bounded submitted-prompt history, oldest first."""
        return tuple(self._history)

    def load_history(self: Composer, items: Sequence[str]) -> None:
        """Seed or restore submitted-prompt history from durable session events."""
        self._history.clear()
        self._history_index = None
        for text in items:
            self._push_history(text)

    def _push_history(self: Composer, text: str) -> None:
        if not text.strip():
            return
        if self._history and self._history[-1] == text:
            return
        self._history.append(text)
        if len(self._history) > HISTORY_DEPTH:
            del self._history[0]

    def _history_up(self: Composer) -> None:
        if not self._text and self._cleared_draft is not None:
            history_index = self._history_index
            self._restore_draft(self._cleared_draft)
            self._cleared_draft = None
            self._history_index = history_index
            return
        if not self._history:
            return
        if self._history_index is None:
            self._history_draft = self._snapshot()
            self._history_index = len(self._history) - 1
        elif self._history_index > 0:
            self._history_index -= 1
        else:
            return
        self._edits = EditHistory()
        self._text = self._history[self._history_index]
        self._cursor = 0
        self._paste_blocks = []

    def _history_down(self: Composer) -> None:
        if self._history_index is None:
            return
        self._cleared_draft = None
        self._edits = EditHistory()
        if self._history_index < len(self._history) - 1:
            self._history_index += 1
            self._text = self._history[self._history_index]
            self._paste_blocks = []
        else:
            self._history_index = None
            if self._history_draft is not None:
                self._restore_draft(self._history_draft)
                self._history_draft = None
                return
        self._cursor = len(self._text)
