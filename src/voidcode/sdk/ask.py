"""Model-initiated persistent user ask: questions, answers, and their validator.

Single-valued questions reuse ``FormField`` verbatim; multi-choice is the one
new shape (``AskMultiSelect``). ``validate_ask_answer`` is the single shared
validator used by both clients (inline errors) and Core (answer admission),
so the two can never drift. Definitions live in ``_ask_models`` (questions,
drafts, requests) and ``_ask_validation`` (answers and validation); this
module is the historical import surface.
"""

from __future__ import annotations

# ruff: noqa: F401 - compatibility re-exports are the point of this facade.
from ._ask_models import (
    AskContextBlock,
    AskContextKind,
    AskMultiSelect,
    AskQuestion,
    AskRequest,
    AskRequestDraft,
)
from ._ask_validation import (
    AskAlreadyParked,
    AskAnswer,
    AskAnswerStatus,
    AskError,
    AskResultBody,
    AskValidationError,
    SuspendAsk,
    validate_ask_answer,
)

__all__ = [
    "AskAlreadyParked",
    "AskAnswer",
    "AskAnswerStatus",
    "AskContextBlock",
    "AskContextKind",
    "AskError",
    "AskMultiSelect",
    "AskQuestion",
    "AskRequest",
    "AskRequestDraft",
    "AskResultBody",
    "AskValidationError",
    "SuspendAsk",
    "validate_ask_answer",
]
