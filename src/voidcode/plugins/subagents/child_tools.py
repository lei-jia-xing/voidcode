"""In-child communication and typed deliverable submission tools."""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass
from typing import ClassVar
from urllib.parse import unquote

from pydantic import BaseModel, ConfigDict, Field, model_validator

from voidcode.sdk.icons import Icon
from voidcode.sdk.invocation import ToolContext
from voidcode.sdk.json_values import json_wire_object, json_wire_value, own_json_object, own_json_value
from voidcode.sdk.services import ChildPublicationDraft, PluginServices, ToolSourceServices
from voidcode.sdk.tools import (
    PydanticTool,
    TextOutput,
    ToolContribution,
    ToolDefinition,
    ToolEffect,
    ToolFailure,
    ToolResult,
    ToolSuccess,
)


class SubmitResultArgs(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)

    result: dict[str, object] | list[object] | str = Field(
        description=("Final deliverable for the parent session. Must be a JSON object matching the declared result_schema when one was configured."),
    )


@dataclass(frozen=True, slots=True)
class SubmitResultBody:
    accepted: bool
    output_bytes: int
    structured: bool

    def as_payload(self) -> dict[str, object]:
        return {
            "accepted": self.accepted,
            "output_bytes": self.output_bytes,
            "structured": self.structured,
        }


class SubmitResultTool(PydanticTool[SubmitResultArgs]):
    """Stage a typed child deliverable and finish the active delegated run normally."""

    args_model = SubmitResultArgs

    definition: ClassVar[ToolDefinition] = ToolDefinition(
        name="submit_result",
        icon=Icon(glyph="✓"),
        description=(
            "Submit this delegated task's final accepted deliverable and complete the run cleanly. "
            "When a result_schema is active, result must be a JSON object satisfying that schema."
        ),
        input_schema=SubmitResultArgs.model_json_schema(),
        effects=frozenset({ToolEffect.READ, ToolEffect.SESSION}),
        replay_policy="never",
    )

    def invoke_args(self, args: SubmitResultArgs, *, context: ToolContext, services: PluginServices) -> ToolResult:
        _ = context
        info = services.session_info()
        if info.parent_session_id is None:
            return ToolFailure(self.definition.name, "submit_result is only available inside a delegated child session")
        raw = args.result
        data: Mapping[str, object] | None = None
        if isinstance(raw, Mapping):
            try:
                owned = own_json_object(raw)
                wire = json_wire_object(owned)
                output_text = json.dumps(wire, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)
            except ValueError as exc:
                return ToolFailure(self.definition.name, f"submit_result failed: {exc}")
            data = wire
        elif info.result_schema is not None:
            return ToolFailure(self.definition.name, "declared result_schema requires a JSON object in result")
        elif isinstance(raw, list):
            try:
                owned_list = own_json_value(raw)
                wire_list = json_wire_value(owned_list)
                output_text = json.dumps(wire_list, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)
            except ValueError as exc:
                return ToolFailure(self.definition.name, f"submit_result failed: {exc}")
        elif isinstance(raw, str) and raw.strip():
            output_text = raw
        else:
            return ToolFailure(self.definition.name, "submit_result result must be non-empty")

        try:
            services.publish_child_result(ChildPublicationDraft(output=output_text, data=data, finish_run=True))
        except (ValueError, PermissionError) as exc:
            return ToolFailure(self.definition.name, str(exc))

        encoded_bytes = len(output_text.encode("utf-8"))
        return ToolSuccess(
            self.definition.name,
            TextOutput("Accepted deliverable and marked child run complete."),
            body=SubmitResultBody(accepted=True, output_bytes=encoded_bytes, structured=data is not None),
        )


class SendParentArgs(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)

    message: str = Field(min_length=1, description="Message, progress update, or clarification request for the parent session.")
    progress: bool = Field(
        default=False,
        description="Set true for an interim progress update (?progress) that expects no reply and does not create a wait hold.",
    )
    await_reply: bool = Field(
        default=False,
        description="Set true when this child needs a reply from the parent before completing.",
    )

    @model_validator(mode="after")
    def _validate_mode(self) -> SendParentArgs:
        if not self.message.strip():
            raise ValueError("send_parent message must be non-empty")
        if self.progress and self.await_reply:
            raise ValueError("a progress update cannot await a parent reply")
        return self


@dataclass(frozen=True, slots=True)
class SendParentBody:
    parent_session_id: str
    child_session_id: str
    delivery: str
    parent_status: str
    kind: str
    await_reply: bool
    run_id: str | None = None
    message_id: str | None = None

    def as_payload(self) -> dict[str, object]:
        payload: dict[str, object] = {
            "parent_session_id": self.parent_session_id,
            "child_session_id": self.child_session_id,
            "delivery": self.delivery,
            "parent_status": self.parent_status,
            "kind": self.kind,
            "await_reply": self.await_reply,
        }
        if self.run_id is not None:
            payload["run_id"] = self.run_id
        if self.message_id is not None:
            payload["message_id"] = self.message_id
        return payload


class SendParentTool(PydanticTool[SendParentArgs]):
    """Send an attributed progress note or question from a child session to its direct parent."""

    args_model = SendParentArgs

    definition: ClassVar[ToolDefinition] = ToolDefinition(
        name="send_parent",
        icon=Icon(glyph="↑"),
        description=(
            "Send an attributed update or question to the parent session that spawned this child. "
            "Use progress=true for non-blocking status updates; use await_reply=true when asking "
            "the parent for clarification so wait deadlock checks engage immediately."
        ),
        input_schema=SendParentArgs.model_json_schema(),
        effects=frozenset({ToolEffect.READ, ToolEffect.SESSION}),
        replay_policy="never",
    )

    def invoke_args(self, args: SendParentArgs, *, context: ToolContext, services: PluginServices) -> ToolResult:
        _ = context
        try:
            receipt = services.send_parent(args.message, progress=args.progress, await_reply=args.await_reply)
        except (ValueError, PermissionError, RuntimeError) as exc:
            return ToolFailure(self.definition.name, str(exc))
        note = "interim progress" if receipt.kind == "progress" else ("awaiting parent reply" if receipt.await_reply else "parent message")
        return ToolSuccess(
            self.definition.name,
            TextOutput(f"Sent {note} to parent session {receipt.parent_session_id} ({receipt.delivery})."),
            body=SendParentBody(
                parent_session_id=receipt.parent_session_id,
                child_session_id=receipt.child_session_id,
                delivery=receipt.delivery,
                parent_status=receipt.parent_status,
                kind=receipt.kind,
                await_reply=receipt.await_reply,
                run_id=receipt.run_id,
                message_id=receipt.message_id,
            ),
        )


def subagents_tool_source(context: ToolContext, services: ToolSourceServices) -> tuple[ToolContribution, ...]:
    """Expose child-only delivery and parent communication tools inside delegated sessions."""
    _ = context
    info = services.session_info()
    if info.parent_session_id is None:
        return ()
    return (
        ToolContribution(SubmitResultTool(), "subagents/submit_result"),
        ToolContribution(SendParentTool(), "subagents/send_parent"),
    )


def parse_agent_uri(uri: str) -> tuple[str, tuple[str, ...] | None, str | None]:
    """Parse ``agent://<child_id>[/<json-path>]`` strictly without accepting queries or fragments."""
    rest = uri.partition("://")[2]
    if "?" in rest or "#" in rest:
        raise ValueError("agent:// does not accept URI queries or fragments")
    target, has_sep, raw_path = rest.partition("/")
    if not target or target.strip() != target:
        raise ValueError("agent://<child_session_id> requires a child session id")
    if not has_sep:
        return target, None, None
    raw_segments = raw_path.split("/")
    if not raw_path or any(not seg for seg in raw_segments):
        raise ValueError("agent://<child_session_id>/<json-path> requires non-empty slash-separated segments")
    segments = tuple(unquote(seg) for seg in raw_segments)
    return target, segments, raw_path


def traverse_json_path(root: object, segments: tuple[str, ...]) -> object:
    """Resolve slash-separated object keys and array indices strictly against parsed JSON."""
    current: object = root
    walked: list[str] = []
    for segment in segments:
        walked.append(segment)
        loc = "/" + "/".join(walked)
        if isinstance(current, Mapping):
            if segment not in current:
                raise ValueError(f"JSON path segment {segment!r} not found at {loc}")
            current = current[segment]
        elif isinstance(current, list):
            if not segment.isascii() or not segment.isdigit():
                raise ValueError(f"JSON array index {segment!r} must be a non-negative integer at {loc}")
            index = int(segment)
            if index >= len(current):
                raise ValueError(f"JSON array index {index} out of bounds (length {len(current)}) at {loc}")
            current = current[index]
        else:
            raise ValueError(f"cannot traverse non-container JSON value of type {type(current).__name__} at {loc}")
    return current
