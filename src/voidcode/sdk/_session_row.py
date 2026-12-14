"""Lightweight session identity and listing row contracts shared by CLI, storage, and RPC."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Annotated, Final

from pydantic import Field, TypeAdapter

from .json_values import decode_payload

SESSION_ID_PATTERN: Final = r"^[^/\x00]+$"
SESSION_ID_MAX_LENGTH: Final = 128
type SessionId = Annotated[str, Field(min_length=1, max_length=SESSION_ID_MAX_LENGTH, pattern=SESSION_ID_PATTERN)]
_SESSION_ID_ADAPTER: TypeAdapter[SessionId] = TypeAdapter(SessionId)


def validated_session_id(value: str) -> str:
    """Validate the session token shared by CLI, RPC, local, and Core ingresses."""
    return _SESSION_ID_ADAPTER.validate_python(value)


@dataclass(frozen=True, slots=True)
class SessionRow:
    """One workspace session as clients list it."""

    session_id: str
    workspace: str
    status: str
    active_revision_id: str
    run_id: str | None
    turn: int
    last_event_sequence: int
    summary: str | None = None
    created_at: int | None = None
    updated_at: int | None = None
    forked_from_session_id: str | None = None
    forked_through_sequence: int | None = None
    archived_at: int | None = None

    def __post_init__(self) -> None:
        for name in ("session_id", "workspace", "status", "active_revision_id"):
            value = getattr(self, name)
            if not isinstance(value, str) or not value:
                raise ValueError(f"session row requires a non-empty {name}")
        for name in ("turn", "last_event_sequence"):
            value = getattr(self, name)
            if type(value) is not int or value < 0:
                raise ValueError(f"session row {name} must be a non-negative integer")
        for name in ("summary", "forked_from_session_id"):
            value = getattr(self, name)
            if value is not None and not isinstance(value, str):
                raise ValueError(f"session row {name} must be a string or null")
        for name in ("created_at", "updated_at", "forked_through_sequence", "archived_at"):
            value = getattr(self, name)
            if value is not None and (type(value) is not int or value < 0):
                raise ValueError(f"session row {name} must be a non-negative integer or null")

    @staticmethod
    def from_payload(payload: Mapping[str, object]) -> SessionRow:
        return decode_payload(_SESSION_ROW_ADAPTER, payload, "session")

    def as_payload(self) -> dict[str, object]:
        payload: dict[str, object] = {
            "session_id": self.session_id,
            "workspace": self.workspace,
            "status": self.status,
            "active_revision_id": self.active_revision_id,
            "run_id": self.run_id,
            "turn": self.turn,
            "last_event_sequence": self.last_event_sequence,
        }
        if self.summary is not None:
            payload["summary"] = self.summary
        if self.created_at is not None:
            payload["created_at"] = self.created_at
        if self.updated_at is not None:
            payload["updated_at"] = self.updated_at
        if self.forked_from_session_id is not None:
            payload["forked_from_session_id"] = self.forked_from_session_id
        if self.forked_through_sequence is not None:
            payload["forked_through_sequence"] = self.forked_through_sequence
        if self.archived_at is not None:
            payload["archived_at"] = self.archived_at
        return payload


_SESSION_ROW_ADAPTER: TypeAdapter[SessionRow] = TypeAdapter(SessionRow)


@dataclass(frozen=True, slots=True)
class SessionSearchHit:
    """One full-text search hit across workspace session history."""

    session: SessionRow
    match_sequence: int
    match_role: str
    snippet: str

    def __post_init__(self) -> None:
        if type(self.match_sequence) is not int or self.match_sequence < 1:
            raise ValueError("session search hit match_sequence must be an integer >= 1")
        if not isinstance(self.match_role, str) or not self.match_role:
            raise ValueError("session search hit match_role must be a non-empty string")
        if not isinstance(self.snippet, str):
            raise ValueError("session search hit snippet must be a string")

    @staticmethod
    def from_payload(payload: Mapping[str, object]) -> SessionSearchHit:
        return decode_payload(_SESSION_SEARCH_HIT_ADAPTER, payload, "session search hit")

    def as_payload(self) -> dict[str, object]:
        return {
            "session": self.session.as_payload(),
            "match_sequence": self.match_sequence,
            "match_role": self.match_role,
            "snippet": self.snippet,
        }


_SESSION_SEARCH_HIT_ADAPTER: TypeAdapter[SessionSearchHit] = TypeAdapter(SessionSearchHit)
