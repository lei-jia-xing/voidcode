"""Typed overlay outcomes and bounded draft-value snapshots for plugin views."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from dataclasses import field as dataclass_field
from enum import StrEnum
from types import MappingProxyType
from typing import Literal

from voidcode.sdk.commands import CommandDescriptor
from voidcode.sdk.views import ViewActionKind

#: One form draft value. Plugin prefill and load replies arrive as JSON, so a
#: draft is a bounded JSON value; ``validate_form_submission`` stays the only
#: place field types, omission and numeric coercion are enforced.
type FormValue = str | int | float | bool | None | tuple[FormValue, ...] | Mapping[str, FormValue]

#: One ask draft answer. Text and numeric answers stay raw strings until the
#: shared server validator coerces them; booleans and multi-select id lists
#: are already typed.
type AskValue = str | bool | list[str] | None


@dataclass(frozen=True, slots=True)
class OverlayCancelled:
    """The overlay closed itself without dispatching anything."""


@dataclass(frozen=True, slots=True)
class OverlayActionSelected:
    """One revision-bound command or client action selected in an overlay."""

    action: str
    arguments: Mapping[str, object] = dataclass_field(default_factory=dict)
    prepare_input: bool = False
    kind: ViewActionKind = "command"

    def __post_init__(self) -> None:
        object.__setattr__(self, "arguments", MappingProxyType(dict(self.arguments)))


@dataclass(frozen=True, slots=True)
class ConfirmationDecided:
    """A plugin confirmation decision; the action label stays verbatim."""

    request_id: str
    decision: str


@dataclass(frozen=True, slots=True)
class ApprovalDecided:
    """A native tool-approval decision (allow/deny, optional reason/policy)."""

    request_id: str
    decision: Literal["allow", "deny"]
    grant_session_policy: bool = False
    reason: str | None = None
    grant_policy_pattern: str | None = None


@dataclass(frozen=True, slots=True)
class AskAnswered:
    """One typed ask answer payload for the durable request."""

    request_id: str
    values: Mapping[str, AskValue]

    def __post_init__(self) -> None:
        object.__setattr__(self, "values", MappingProxyType(dict(self.values)))


@dataclass(frozen=True, slots=True)
class AskCancelled:
    """The ask overlay asked to cancel its durable request."""

    request_id: str


@dataclass(frozen=True, slots=True)
class ThemePreviewChanged:
    """Live theme selection moved to ``name``; app updates preview styles."""

    name: str


@dataclass(frozen=True, slots=True)
class ThemeSelected:
    """Confirmed theme choice from the interactive theme picker."""

    name: str


@dataclass(frozen=True, slots=True)
class ThemeCancelled:
    """Cancelled theme picker; restore ``restore`` theme."""

    restore: str


@dataclass(frozen=True, slots=True)
class CopySnippetSelected:
    """Confirmed transcript snippet to copy to clipboard via OSC 52."""

    text: str
    label: str
    byte_len: int


@dataclass(frozen=True, slots=True)
class PaletteActionSelected:
    """One item confirmed inside the fuzzy command palette."""

    entry_id: str
    category: Literal["control", "command", "view"]
    command: CommandDescriptor | None = None
    control_name: str | None = None
    view_target: str | None = None
    revision_id: str = ""


class TuiOverlayAction(StrEnum):
    """Typed internal action ids for local TUI overlays (zero magic strings)."""

    SWITCH_SESSION = "tui.switch_session"
    REWIND_SESSION = "tui.rewind_session"
    REWIND_CONFIRM = "tui.rewind_confirm"
    REVOKE_APPROVAL_POLICY = "tui.revoke_approval_policy"
    SELECT_EFFORT = "tui.select_effort"
    MODEL_SETUP = "tui.model_setup"
    SELECT_LOGIN = "tui.select_login"
