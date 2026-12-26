"""Tally counter: an ordinary third-party plugin over shared per-session state.

One model tool (``tally_add``) and one user command (``tally``) mutate the same
session-scope state document; one finite view (``tally``) renders it. State is
validated strictly on every read (unknown keys refused), and every mutation
goes through optimistic ``get_state``/``replace_state`` versioning.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import cast

from pydantic import BaseModel, ConfigDict, Field

from voidcode.sdk.arguments import JsonArguments
from voidcode.sdk.commands import CommandInvocation, CommandResult, command
from voidcode.sdk.icons import Icon
from voidcode.sdk.invocation import ToolContext
from voidcode.sdk.plugin import Plugin
from voidcode.sdk.services import PluginServices
from voidcode.sdk.state import ModelState
from voidcode.sdk.tools import TextOutput, ToolEffect, ToolFailure, ToolResult, ToolSuccess, tool
from voidcode.sdk.views import ComponentStyle, StatusViewData, ViewContent, view

SCHEMA_VERSION = 1


class TallyState(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)

    schema_version: int = Field(ge=SCHEMA_VERSION, le=SCHEMA_VERSION)
    total: int
    updates: int = Field(ge=0)


TALLY_STATE = ModelState(
    version=SCHEMA_VERSION,
    model=TallyState,
    empty=lambda: TallyState(schema_version=SCHEMA_VERSION, total=0, updates=0),
)


def _delta(arguments: Mapping[str, object]) -> int:
    # The core already enforced the admitted schema (an integer-typed delta)
    # before dispatch; JSON Schema's `integer` also accepts integral floats
    # (3.0), which JSON cannot distinguish from 3 on the wire. Normalize that
    # representation here so committed state stays a true integer.
    value = arguments["delta"]
    if isinstance(value, float):
        value = int(value)
    return cast(int, value)


def _apply(state: TallyState, delta: int) -> TallyState:
    return TallyState(schema_version=SCHEMA_VERSION, total=state.total + delta, updates=state.updates + 1)


_TALLY_ARGS = JsonArguments(
    {
        "type": "object",
        "properties": {"delta": {"type": "integer", "description": "Amount to add (may be negative)."}},
        "required": ["delta"],
        "additionalProperties": False,
    }
)


@tool(
    name="tally_add", icon=Icon(glyph="∑"), description="Add a delta to this session's tally counter.", args=_TALLY_ARGS, effects={ToolEffect.SESSION}
)
def tally_add(args: Mapping[str, object], *, context: ToolContext, services: PluginServices) -> ToolResult:
    _ = context
    delta = _delta(args)
    store = TALLY_STATE.bind(services, scope="session")
    try:
        state, version = store.load()
    except ValueError as exc:
        return ToolFailure(tool_name="tally_add", error=str(exc), output=TextOutput(str(exc)))
    updated = _apply(state, delta)
    store.save(updated, expected_version=version)
    text = f"tally is now {updated.total} after {updated.updates} update(s)"
    return ToolSuccess(tool_name="tally_add", output=TextOutput(text))


@command(name="tally", description="Add a delta to this session's tally counter.", args=_TALLY_ARGS, effects={ToolEffect.SESSION})
def tally(args: Mapping[str, object], *, invocation: CommandInvocation, services: PluginServices) -> CommandResult:
    _ = invocation
    delta = _delta(args)
    store = TALLY_STATE.bind(services, scope="session")
    try:
        state, version = store.load()
    except ValueError as exc:
        return CommandResult(status="error", error=str(exc))
    updated = _apply(state, delta)
    store.save(updated, expected_version=version)
    return CommandResult(
        status="ok",
        output=f"tally is now {updated.total} after {updated.updates} update(s)",
        data={"total": updated.total, "updates": updated.updates},
    )


@view(name="tally")
def tally_view(session_id: str, services: PluginServices) -> ViewContent:
    _ = session_id
    state, _version = TALLY_STATE.bind(services, scope="session").load()
    return ViewContent(
        title="Tally",
        data=StatusViewData(
            label="Tally",
            value=f"{state.total} ({state.updates} update(s))",
            style=ComponentStyle(foreground="#12ab34"),
        ),
    )


def create_plugin(_config: Mapping[str, object] | None = None) -> Plugin:
    return Plugin(
        tools=(tally_add,),
        commands=(tally,),
        views=(tally_view,),
        state=TALLY_STATE,
    )
