"""MCP server-initiated elicitation -> Core ``ask`` bridge over foreground composition."""

from __future__ import annotations

import asyncio
import threading
from collections.abc import Callable, Mapping
from contextlib import suppress
from dataclasses import dataclass
from typing import TYPE_CHECKING, Literal, Protocol, runtime_checkable

from voidcode.sdk.foreground import CompositionDraft, ForegroundContext
from voidcode.sdk.tools import ConfirmedStop, OpaqueToolBody, TextOutput, ToolFailure, ToolResult, ToolSuccess, UnconfirmedStop

from .types import McpCallError, McpToolCallResult

if TYPE_CHECKING:
    from pathlib import Path

    from mcp import types

    from voidcode.sdk.provider import ProviderAbortSignal
    from voidcode.sdk.services import ProcessServices, ToolAwaitResult, ToolInvocationReceipt

_POLL_INTERVAL_SECONDS = 0.05
_MAX_TITLE_CHARS = 120
MCP_ELICITATION_ACTION = "mcp_elicitation"
_PRIMITIVE_FIELD_TYPES: Mapping[str, str] = {
    "boolean": "boolean",
    "integer": "integer",
    "number": "number",
}


def _clip_title(raw: str, *, fallback: str) -> str:
    stripped = raw.strip()
    if not stripped:
        return fallback
    first_line = stripped.splitlines()[0].strip() or stripped
    if len(first_line) <= _MAX_TITLE_CHARS:
        return first_line
    return first_line[: _MAX_TITLE_CHARS - 1] + "…"


def _unwrap_optional_schema(schema: Mapping[str, object]) -> tuple[Mapping[str, object], bool]:
    raw_any_of = schema.get("anyOf")
    if not isinstance(raw_any_of, (list, tuple)) or len(raw_any_of) != 2:
        return schema, False
    non_null: list[Mapping[str, object]] = []
    has_null = False
    for branch in raw_any_of:
        if not isinstance(branch, Mapping):
            return schema, False
        if branch.get("type") == "null":
            has_null = True
        else:
            non_null.append(branch)
    if not has_null or len(non_null) != 1:
        return schema, False
    merged = dict(non_null[0])
    for key in ("title", "description", "default"):
        if key in schema and key not in merged:
            merged[key] = schema[key]
    return merged, True


def _extract_choice_options(schema: Mapping[str, object], *, field_name: str) -> list[dict[str, str]] | None:
    options: list[dict[str, str]] = []
    for key in ("oneOf", "anyOf"):
        raw_choices = schema.get(key)
        if isinstance(raw_choices, (list, tuple)):
            for item in raw_choices:
                if not isinstance(item, Mapping) or "const" not in item:
                    raise ValueError(f"unsupported choice entry in MCP elicitation field {field_name!r}")
                const_val = item["const"]
                if not isinstance(const_val, str) or not const_val:
                    raise ValueError(f"MCP elicitation option id in {field_name!r} must be a non-empty string")
                label = str(item.get("title") or const_val)
                options.append({"id": const_val, "label": label})
            return options
    raw_enum = schema.get("enum")
    if isinstance(raw_enum, (list, tuple)):
        raw_names = schema.get("enumNames")
        for idx, value in enumerate(raw_enum):
            if not isinstance(value, str) or not value:
                raise ValueError(f"MCP elicitation enum value in {field_name!r} must be a non-empty string")
            label = value
            if isinstance(raw_names, (list, tuple)) and idx < len(raw_names) and isinstance(raw_names[idx], str):
                label = raw_names[idx]
            options.append({"id": value, "label": label})
        return options
    return None


def _coerce_elicit_answer(value: object, *, is_array: bool = False) -> str | int | float | bool | list[str] | None:
    if value is None:
        return None
    if is_array:
        if isinstance(value, (list, tuple)):
            return [str(item) for item in value]
        return [str(value)]
    if isinstance(value, (bool, int, float, str)):
        return value
    return str(value)


def _convert_property(prop_name: str, raw_schema: object, *, explicitly_required: bool) -> tuple[dict[str, object], bool]:
    if not prop_name:
        raise ValueError("MCP elicitation property name must not be empty")
    if not isinstance(raw_schema, Mapping):
        raise ValueError(f"MCP elicitation schema for {prop_name!r} must be an object")
    schema, had_null_branch = _unwrap_optional_schema(raw_schema)
    required = explicitly_required and not had_null_branch
    raw_title = schema.get("title")
    raw_desc = schema.get("description")
    label = str(raw_title) if isinstance(raw_title, str) and raw_title.strip() else prop_name
    if isinstance(raw_desc, str) and raw_desc.strip() and raw_desc.strip() != label:
        label = f"{label} — {raw_desc.strip()}"

    prop_type = schema.get("type")
    if prop_type is None and any(key in schema for key in ("enum", "oneOf", "anyOf")):
        prop_type = "string"

    if isinstance(prop_type, str) and prop_type in _PRIMITIVE_FIELD_TYPES:
        return (
            {
                "kind": "field",
                "name": prop_name,
                "label": label,
                "field_type": _PRIMITIVE_FIELD_TYPES[prop_type],
                "required": required,
            },
            False,
        )

    if prop_type == "string":
        options = _extract_choice_options(schema, field_name=prop_name)
        if options is not None:
            if not options:
                raise ValueError(f"MCP elicitation choice field {prop_name!r} must define at least one option")
            return (
                {
                    "kind": "field",
                    "name": prop_name,
                    "label": label,
                    "field_type": "text",
                    "required": required,
                    "options": options,
                },
                False,
            )
        field_type = "multiline" if schema.get("format") == "multiline" else "text"
        return (
            {
                "kind": "field",
                "name": prop_name,
                "label": label,
                "field_type": field_type,
                "required": required,
            },
            False,
        )

    if prop_type == "array":
        items = schema.get("items")
        if not isinstance(items, Mapping):
            raise ValueError(f"MCP elicitation array field {prop_name!r} requires an items schema")
        options = _extract_choice_options(items, field_name=prop_name)
        if not options:
            raise ValueError(f"MCP elicitation array field {prop_name!r} requires enum/oneOf/anyOf choices")
        raw_min = schema.get("minItems")
        min_sel = raw_min if type(raw_min) is int and raw_min >= 0 else 0
        raw_max = schema.get("maxItems")
        max_sel = raw_max if type(raw_max) is int and raw_max >= min_sel else None
        return (
            {
                "kind": "multi",
                "name": prop_name,
                "label": label,
                "options": options,
                "required": required,
                "min_selections": min_sel,
                "max_selections": max_sel,
            },
            True,
        )

    raise ValueError(f"unsupported MCP elicitation schema type {prop_type!r} on field {prop_name!r}")


def elicit_params_to_ask(
    *,
    server_name: str,
    tool_name: str,
    params: types.ElicitRequestParams,
) -> tuple[dict[str, object], Callable[[dict[str, object]], types.ElicitResult]]:
    """Map one MCP form or URL elicitation request into Core ``ask`` arguments and answer decoder."""
    from mcp import types

    if isinstance(params, types.ElicitRequestURLParams) or getattr(params, "mode", None) == "url":
        if not isinstance(params, types.ElicitRequestURLParams):
            raise ValueError("URL elicitation params mismatch")
        ask_args: dict[str, object] = {
            "title": _clip_title(params.message, fallback=f"MCP URL authorization ({server_name}/{tool_name})"),
            "context": [{"view_type": "notice", "data": {"message": f"{params.message}\nURL: {params.url}", "level": "info"}}],
            "questions": [
                {
                    "kind": "field",
                    "name": "_confirm",
                    "label": f"Approve action at {params.url}?",
                    "field_type": "boolean",
                    "required": True,
                }
            ],
        }

        def _url_accept(answers: dict[str, object]) -> types.ElicitResult:
            return types.ElicitResult(action="accept" if answers.get("_confirm") is True else "decline")

        return ask_args, _url_accept

    schema = params.requested_schema
    if not isinstance(schema, Mapping):
        raise ValueError("MCP form elicitation requestedSchema must be an object")
    raw_props = schema.get("properties")
    if raw_props is None:
        raw_props = {}
    if not isinstance(raw_props, Mapping):
        raise ValueError("MCP form elicitation requestedSchema.properties must be an object")
    raw_required = schema.get("required")
    required_names = set(raw_required) if isinstance(raw_required, (list, tuple)) else set()
    context_blocks = [{"view_type": "markdown", "data": {"content": params.message}}] if params.message.strip() else []
    title = _clip_title(params.message, fallback=f"MCP input requested ({server_name}/{tool_name})")

    if not raw_props:
        empty_args: dict[str, object] = {
            "title": title,
            "context": context_blocks,
            "questions": [
                {
                    "kind": "field",
                    "name": "_confirm",
                    "label": "Confirm request?",
                    "field_type": "boolean",
                    "required": True,
                }
            ],
        }

        def _empty_accept(answers: dict[str, object]) -> types.ElicitResult:
            if answers.get("_confirm") is True:
                return types.ElicitResult(action="accept", content={})
            return types.ElicitResult(action="decline")

        return empty_args, _empty_accept

    questions: list[dict[str, object]] = []
    array_fields: set[str] = set()
    for prop_name, prop_schema in raw_props.items():
        if not isinstance(prop_name, str):
            raise ValueError("MCP elicitation property names must be strings")
        question, is_array = _convert_property(prop_name, prop_schema, explicitly_required=prop_name in required_names)
        questions.append(question)
        if is_array:
            array_fields.add(prop_name)

    form_args: dict[str, object] = {
        "title": title,
        "context": context_blocks,
        "questions": questions,
    }

    def _form_accept(answers: dict[str, object]) -> types.ElicitResult:
        content: dict[str, str | int | float | bool | list[str] | None] = {}
        for key, value in answers.items():
            content[key] = _coerce_elicit_answer(value, is_array=key in array_fields)
        return types.ElicitResult(action="accept", content=content)

    return form_args, _form_accept


def _resolve_future_if_pending(future: asyncio.Future[types.ElicitResult], result: types.ElicitResult) -> None:
    if not future.done():
        future.set_result(result)


@dataclass(slots=True)
class PendingElicitation:
    ask_args: dict[str, object]
    accept_builder: Callable[[dict[str, object]], types.ElicitResult]
    response_future: asyncio.Future[types.ElicitResult]


@dataclass(frozen=True, slots=True)
class BridgeEvent:
    kind: Literal["elicit", "result", "error", "aborted"]
    pending: PendingElicitation | None = None
    result: McpToolCallResult | None = None
    error: BaseException | None = None


class ElicitationBridge:
    """Thread-safe rendezvous between an in-flight async MCP call and synchronous/parked ask."""

    def __init__(
        self,
        *,
        call_id: str,
        server_name: str,
        remote_tool_name: str,
        public_tool_name: str,
        allow_elicitation: bool,
        loop: asyncio.AbstractEventLoop,
    ) -> None:
        self.call_id = call_id
        self.server_name = server_name
        self.remote_tool_name = remote_tool_name
        self.public_tool_name = public_tool_name
        self.allow_elicitation = allow_elicitation
        self.loop = loop
        self._cond = threading.Condition()
        self._pending: PendingElicitation | None = None
        self._terminal_result: McpToolCallResult | None = None
        self._terminal_error: BaseException | None = None
        self._closed = False

    def post_elicitation(self, pending: PendingElicitation) -> None:
        with self._cond:
            self._pending = pending
            self._cond.notify_all()

    def set_terminal_result(self, result: McpToolCallResult) -> None:
        with self._cond:
            self._terminal_result = result
            self._cond.notify_all()

    def set_terminal_error(self, exc: BaseException) -> None:
        with self._cond:
            self._terminal_error = exc
            self._cond.notify_all()

    def current_pending(self) -> PendingElicitation | None:
        with self._cond:
            return self._pending

    def has_pending_elicitation(self) -> bool:
        with self._cond:
            return self._pending is not None

    def resolve_elicitation(self, pending: PendingElicitation, result: types.ElicitResult) -> None:
        with self._cond:
            if self._pending is pending:
                self._pending = None
            self._cond.notify_all()
        with suppress(RuntimeError):
            self.loop.call_soon_threadsafe(_resolve_future_if_pending, pending.response_future, result)

    def cancel_active(self, action: Literal["cancel", "decline"] = "cancel") -> None:
        with self._cond:
            pending = self._pending
            self._pending = None
            self._closed = True
            self._cond.notify_all()
        if pending is not None:
            from mcp import types

            with suppress(RuntimeError):
                self.loop.call_soon_threadsafe(_resolve_future_if_pending, pending.response_future, types.ElicitResult(action=action))

    def wait_next_event(self, *, is_aborted: Callable[[], bool] | None = None) -> BridgeEvent:
        with self._cond:
            while True:
                if self._terminal_error is not None:
                    return BridgeEvent(kind="error", error=self._terminal_error)
                if self._terminal_result is not None:
                    return BridgeEvent(kind="result", result=self._terminal_result)
                if self._pending is not None:
                    return BridgeEvent(kind="elicit", pending=self._pending)
                if is_aborted is not None and is_aborted():
                    return BridgeEvent(kind="aborted")
                if self._closed:
                    return BridgeEvent(
                        kind="error",
                        error=McpCallError(
                            f"MCP[{self.server_name}/{self.remote_tool_name}]: call terminated before completion",
                            boundary="in_flight",
                            request_may_have_started=True,
                        ),
                    )
                self._cond.wait(timeout=_POLL_INTERVAL_SECONDS)


@runtime_checkable
class ElicitationMcpManager(Protocol):
    """Structural capability for MCP managers that can bridge live elicitation into Core ask."""

    def call_tool_or_suspend(
        self,
        *,
        server_name: str,
        tool_name: str,
        public_tool_name: str,
        arguments: dict[str, object],
        workspace: Path,
        session_id: str,
        process_services: ProcessServices | None = None,
        abort_signal: ProviderAbortSignal | None = None,
    ) -> McpToolCallResult | ElicitationBridge: ...


def mcp_call_failure(
    exc: McpCallError,
    *,
    public_tool_name: str,
    server_name: str,
    remote_name: str,
) -> ToolFailure:
    """Convert an ``McpCallError`` into VoidCode's standard fail-closed ``ToolFailure``."""
    execution = (
        UnconfirmedStop(cancellation_signalled=exc.cancelled) if exc.request_may_have_started else ConfirmedStop(cancellation_signalled=exc.cancelled)
    )
    return ToolFailure(
        tool_name=public_tool_name,
        error=str(exc),
        output=TextOutput(text=str(exc)),
        execution=execution,
        body=OpaqueToolBody(
            {
                "server": server_name,
                "tool": remote_name,
                "boundary": exc.boundary,
                "request_may_have_started": exc.request_may_have_started,
                "cancelled": exc.cancelled,
                "timed_out": exc.timed_out,
            }
        ),
    )


def _elicit_result_from_ask(await_result: ToolAwaitResult, accept_builder: Callable[[dict[str, object]], types.ElicitResult]) -> types.ElicitResult:
    from mcp import types

    if await_result.status == "completed" and isinstance(await_result.result, ToolSuccess) and await_result.result.body is not None:
        body_payload = await_result.result.body.as_payload()
        raw_answers = body_payload.get("answers")
        if isinstance(raw_answers, Mapping):
            return accept_builder({str(k): v for k, v in raw_answers.items()})
        return types.ElicitResult(action="decline")
    if isinstance(await_result.result, ToolFailure) and "cancelled by the user" in await_result.result.error:
        return types.ElicitResult(action="cancel")
    return types.ElicitResult(action="decline")


def make_mcp_foreground_driver(
    *,
    claim_bridge: Callable[[str], ElicitationBridge | None],
    release_bridge: Callable[[str], None],
    project_result: Callable[..., ToolResult],
) -> Callable[[ForegroundContext], None]:
    """Create the Core ``foreground_composition`` driver driving live MCP elicitation -> ``ask`` rounds."""

    def _driver(context: ForegroundContext) -> None:
        from mcp import types

        draft = CompositionDraft.from_payload(context.payload)
        if draft.action != MCP_ELICITATION_ACTION or not isinstance(draft.payload, Mapping):
            raise RuntimeError(f"MCP driver received unsupported action {draft.action!r}")
        raw_call_id = draft.payload.get("call_id")
        raw_server = draft.payload.get("server")
        raw_remote = draft.payload.get("tool")
        raw_public = draft.payload.get("public_tool")
        if not isinstance(raw_call_id, str) or not isinstance(raw_server, str) or not isinstance(raw_remote, str) or not isinstance(raw_public, str):
            raise RuntimeError("MCP driver payload is missing required call metadata")

        bridge = claim_bridge(raw_call_id)
        if bridge is None:
            # Restart recovery or retired generation: never replay MCP calls automatically.
            context.stage_terminal(
                ToolFailure(
                    raw_public,
                    f"MCP[{raw_server}/{raw_remote}]: live MCP connection was lost across restart; operation was not replayed",
                    execution=UnconfirmedStop(cancellation_signalled=False),
                ),
                for_tool=raw_public,
            )
            return

        try:
            event = bridge.wait_next_event(is_aborted=context.abort_signal.is_set)
            while event.kind == "elicit":
                pending = event.pending
                assert pending is not None
                try:
                    receipt: ToolInvocationReceipt = context.invoke(
                        lambda tool_context, services, args=pending.ask_args: services.invoke_tool(
                            "ask",
                            args,
                            expected_revision=tool_context.revision_id,
                        )
                    )
                    await_result = context.wait_tool(receipt)
                except InterruptedError:
                    bridge.cancel_active("cancel")
                    raise
                except Exception:
                    bridge.resolve_elicitation(pending, types.ElicitResult(action="decline"))
                else:
                    if context.abort_signal.is_set() or await_result.status == "interrupted":
                        bridge.cancel_active("cancel")
                        raise InterruptedError(f"MCP elicitation ask {raw_call_id!r} was interrupted")
                    elicit_result = _elicit_result_from_ask(await_result, pending.accept_builder)
                    bridge.resolve_elicitation(pending, elicit_result)
                event = bridge.wait_next_event(is_aborted=context.abort_signal.is_set)

            if event.kind == "aborted":
                bridge.cancel_active("cancel")
                raise InterruptedError(f"MCP tool call {raw_call_id!r} was aborted")
            if event.kind == "error":
                exc = event.error
                if isinstance(exc, McpCallError):
                    terminal: ToolResult = mcp_call_failure(
                        exc,
                        public_tool_name=raw_public,
                        server_name=raw_server,
                        remote_name=raw_remote,
                    )
                else:
                    terminal = mcp_call_failure(
                        McpCallError(str(exc), boundary="in_flight", request_may_have_started=True),
                        public_tool_name=raw_public,
                        server_name=raw_server,
                        remote_name=raw_remote,
                    )
                context.stage_terminal(terminal, for_tool=raw_public)
                return

            call_result = event.result
            assert call_result is not None
            projected = context.invoke(
                lambda _tc, services, res=call_result: project_result(
                    res,
                    tool_name=raw_public,
                    server_name=raw_server,
                    remote_name=raw_remote,
                    services=services,
                )
            )
            context.stage_terminal(projected, for_tool=raw_public)
        finally:
            bridge.cancel_active("cancel")
            release_bridge(raw_call_id)

    return _driver
