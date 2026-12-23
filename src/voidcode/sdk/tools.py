"""Tool contracts shared by core, runtime, and plugins.

Definitions for tool inputs and results live here. Output, effect, and diagnostic contracts are re-exported from their own modules.
"""

from __future__ import annotations

import json
import re
from abc import ABC, abstractmethod
from collections.abc import Callable, Mapping
from dataclasses import asdict, dataclass, field, replace
from pathlib import Path
from typing import Any, ClassVar, Final, Literal, Protocol, runtime_checkable

from pydantic import TypeAdapter, ValidationError

# ruff: noqa: F401 - Keep the public voidcode.sdk.tools imports available.
from ._tool_diagnostics import (
    DIAGNOSTIC_DEPTH,
    DIAGNOSTIC_ITEMS,
    ToolDiagnosticKind,
    ToolDiagnostics,
    ToolDiagnosticsDetails,
    is_tool_diagnostic_kind,
)
from ._tool_effects import (
    EXTERNAL_MUTATION_EFFECTS,
    RESTRICTED_DENIAL_EFFECTS,
    ToolEffect,
    classify_external_tool_effects,
    denied_under_restriction,
    has_external_mutations,
    is_read_only_network_query,
    is_read_tier,
)
from ._tool_outputs import (
    RASTER_IMAGE_MIMES,
    TOOL_OUTPUT_BYTES,
    AttachmentOutput,
    CompositeOutput,
    ContentPart,
    EmptyOutput,
    JsonPart,
    MediaPart,
    OutputBounds,
    TablePart,
    TextOutput,
    TextPart,
    ToolOutput,
    clip_utf8_bytes,
    composite_ordered_text,
    content_part_text,
    sniff_raster_image_mime,
)
from .arguments import validation_error_message
from .icons import Icon
from .invocation import ToolContext
from .json_values import decode_payload, json_wire_object, model_adapter, own_json_object
from .services import ArtifactReference, ArtifactServices, PluginServices, ToolSourceServices
from .services.common import SHA256_PATTERN
from .ui import UiViewData

MAX_TOOL_DISPLAY_BYTES: Final[int] = 16 * 1024


def _validate_tool_display(display: UiViewData | None) -> None:
    if display is None:
        return
    if not isinstance(display, UiViewData):
        raise ValueError("tool result display must be a UiViewData or null")
    if len(json.dumps(asdict(display), allow_nan=False).encode("utf-8")) > MAX_TOOL_DISPLAY_BYTES:
        raise ValueError(f"tool result display exceeds {MAX_TOOL_DISPLAY_BYTES} bytes limit")


type ToolReplayPolicy = Literal["safe", "never"]


def required_str(value: object, field: str) -> str:
    if not isinstance(value, str) or not value:
        raise ValueError(f"field {field!r} must be a non-empty string")
    return value


LOCAL_URI_PREFIX: Final = "local://"


def is_local_uri(path: str) -> bool:
    """Whether *path* is a syntactically valid non-root ``local://<path>`` target."""
    if not isinstance(path, str) or not path.startswith(LOCAL_URI_PREFIX):
        return False
    suffix = path[len(LOCAL_URI_PREFIX) :]
    return bool(suffix.strip()) and "\0" not in suffix


type ChangeOperation = Literal["create", "update", "delete", "move"]


@dataclass(frozen=True, slots=True)
class Change:
    """One filesystem change: observed by a helper or attributed to a tool result."""

    path: str
    operation: ChangeOperation = "update"
    old_path: str | None = None
    content_hash: str | None = None
    #: The write landed in sandbox scratch (tmpfs), not on host paths: surface in
    #: output text/body only, never as a committed result change.
    scratch: bool = False

    def __post_init__(self) -> None:
        if not isinstance(self.path, str) or not self.path:
            raise ValueError("change requires a non-empty path")
        if self.operation not in {"create", "update", "delete", "move"}:
            raise ValueError("invalid change operation")
        if self.old_path is not None and (not isinstance(self.old_path, str) or not self.old_path):
            raise ValueError("old_path must be a non-empty string or None")
        if self.operation == "move" and not self.old_path:
            raise ValueError("change move requires old_path")
        if self.content_hash is not None and (not isinstance(self.content_hash, str) or SHA256_PATTERN.fullmatch(self.content_hash) is None):
            raise ValueError("content_hash must be a lowercase sha256 digest or None")
        if type(self.scratch) is not bool:
            raise ValueError("scratch must be a boolean")

    def as_payload(self) -> dict[str, object]:
        payload: dict[str, object] = {"path": self.path, "operation": self.operation}
        if self.old_path is not None:
            payload["old_path"] = self.old_path
        if self.content_hash is not None:
            payload["content_hash"] = self.content_hash
        if self.scratch:
            payload["scratch"] = True
        return payload

    @classmethod
    def from_payload(cls, payload: object) -> Change:
        if not isinstance(payload, Mapping):
            raise ValueError("change payload must be an object")
        return decode_payload(Change, payload, "change")


@dataclass(frozen=True, slots=True)
class ApprovalPreviewSpec:
    """Declarative rule extracting a structured diff preview from tool arguments."""

    kind: Literal["diff"] = "diff"
    path_key: str = "path"
    before_key: str | None = None
    after_key: str | None = None
    batch_key: str | None = None


@dataclass(frozen=True, slots=True)
class ApprovalDiffPreview:
    """Typed diff preview attached to an approval gate (no tool-name guessing)."""

    path: str
    before: str
    after: str
    kind: Literal["diff"] = "diff"

    def as_payload(self) -> dict[str, object]:
        return {"kind": self.kind, "path": self.path, "before": self.before, "after": self.after}

    @staticmethod
    def from_payload(payload: object) -> ApprovalDiffPreview | None:
        if not isinstance(payload, Mapping) or payload.get("kind") != "diff":
            return None
        path = payload.get("path")
        before = payload.get("before")
        after = payload.get("after")
        if not isinstance(path, str) or not path or not isinstance(before, str) or not isinstance(after, str):
            return None
        return ApprovalDiffPreview(path=path, before=before, after=after)


_MAX_APPROVAL_PREVIEW_BYTES: Final[int] = 256 * 1024


def _read_existing_preview_text(path: str, workspace: Path) -> str | None:
    """Safely read an existing workspace text file for approval diffing, or ``None`` if unavailable/unsafe."""
    if is_local_uri(path) or "\0" in path:
        return None
    try:
        ws_root = workspace.resolve(strict=True)
        requested = Path(path)
        literal = requested if requested.is_absolute() else ws_root / requested
        if literal.is_symlink():
            return None
        candidate = literal.resolve(strict=False)
        if not candidate.is_relative_to(ws_root):
            return None
        if not candidate.exists():
            return ""
        if not candidate.is_file():
            return None
        if candidate.stat().st_size > _MAX_APPROVAL_PREVIEW_BYTES:
            return None
        raw = candidate.read_bytes()
        if b"\x00" in raw:
            return None
        return raw.decode("utf-8")
    except OSError, UnicodeDecodeError, ValueError:
        return None


def extract_diff_preview(
    arguments: Mapping[str, object],
    *,
    spec: ApprovalPreviewSpec | None = None,
    workspace: Path | None = None,
) -> ApprovalDiffPreview | None:
    """Extract a structured diff preview from declared spec keys or canonical shape (never by tool name)."""
    path_key = spec.path_key if spec is not None else "path"
    before_key = spec.before_key if spec is not None else "oldString"
    after_key = spec.after_key if spec is not None else "newString"
    batch_key = spec.batch_key if spec is not None else "edits"

    path = arguments.get(path_key)
    if not isinstance(path, str) or not path:
        return None
    if batch_key:
        edits = arguments.get(batch_key)
        if isinstance(edits, (list, tuple)) and edits:
            if before_key is None:
                return None
            before_parts: list[str] = []
            after_parts: list[str] = []
            for item in edits:
                if not isinstance(item, Mapping):
                    return None
                before_val = item.get(before_key)
                after_val = "" if after_key is None else item.get(after_key)
                if not isinstance(before_val, str) or not isinstance(after_val, str):
                    return None
                before_parts.append(before_val)
                after_parts.append(after_val)
            return ApprovalDiffPreview(path=path, before="\n".join(before_parts), after="\n".join(after_parts))
    after_val = "" if after_key is None else arguments.get(after_key)
    if not isinstance(after_val, str):
        return None
    if before_key is None:
        if workspace is None:
            return None
        before_val = _read_existing_preview_text(path, workspace)
        if before_val is None:
            return None
        return ApprovalDiffPreview(path=path, before=before_val, after=after_val)
    before_val = arguments.get(before_key)
    if isinstance(before_val, str):
        return ApprovalDiffPreview(path=path, before=before_val, after=after_val)
    return None


ToolVisibility = Literal["visible", "invisible", "unknown"]
"""One tool name's standing for a session: admitted+visible, admitted+hidden, or not admitted."""


@dataclass(frozen=True, slots=True)
class ToolDefinition:
    name: str
    description: str
    input_schema: Mapping[str, object] = field(default_factory=dict)
    effects: frozenset[ToolEffect] = frozenset({ToolEffect.READ})
    path_argument_keys: tuple[str, ...] = ()
    # Safe read/query tools may be replayed after a process crash. Mutating
    # tools default to never replay unless they explicitly opt in.
    replay_policy: ToolReplayPolicy | None = None
    icon: Icon | None = None
    #: Declared JSON Schema (Draft 2020-12) for this tool's success body payload
    #: (``body.as_payload()`` on ``ToolSuccess``). ``None`` means the producer
    #: declares no contract — unknown, never "any shape is valid". Failure bodies
    #: are diagnostics, not data, and are never validated against this schema.
    output_schema: Mapping[str, object] | None = None
    #: Declarative rule allowing approvals to project structured previews cleanly.
    approval_preview: ApprovalPreviewSpec | None = None
    #: Deferred loading: the dispatch advertises only an index stub (name, description,
    #: empty schema) until the model loads the full definition by reading the
    #: ``tool://<name>`` documentation resource. Discoverability is unchanged;
    #: context cost is not paid until the tool is actually needed.
    deferred: bool = False
    #: Whether this tool exposes ``PluginServices.read_resource`` for arbitrary
    #: resource URIs (such as ``tool://<name>``). Lets Core decide whether a caller's
    #: visible tool set can load deferred tool documentation without hardcoding tool names.
    reads_resources: bool = False
    #: Rich on-demand help page rendered by ``tool://<name>`` (never placed on
    #: the provider tool-calling wire alongside ``description``).
    manual: str | None = None
    #: Whether every declared path target resolves to ``local://`` when invoked on
    #: session scratch files, letting Core permit scratch edits during workspace-read-only
    #: overlays without hardcoding tool names.
    supports_local_uris: bool = False

    def __post_init__(self) -> None:
        object.__setattr__(self, "input_schema", own_json_object(self.input_schema))
        if self.output_schema is not None:
            object.__setattr__(self, "output_schema", own_json_object(self.output_schema))
        if not isinstance(self.effects, frozenset):
            object.__setattr__(self, "effects", frozenset(ToolEffect(e) if isinstance(e, str) else e for e in self.effects))
        if not isinstance(self.path_argument_keys, tuple):
            object.__setattr__(self, "path_argument_keys", tuple(self.path_argument_keys))
        if self.replay_policy == "safe" and any(
            e in (ToolEffect.WRITE, ToolEffect.EXECUTE, ToolEffect.SPAWN, ToolEffect.SESSION) for e in self.effects
        ):
            raise ValueError("mutating tools cannot declare safe replay")
        if type(self.deferred) is not bool:
            raise ValueError("tool definition deferred must be a boolean")
        if type(self.reads_resources) is not bool:
            raise ValueError("tool definition reads_resources must be a boolean")
        if self.manual is not None and not isinstance(self.manual, str):
            raise ValueError("tool definition manual must be a string")
        if type(self.supports_local_uris) is not bool:
            raise ValueError("tool definition supports_local_uris must be a boolean")

    @property
    def effective_replay_policy(self) -> ToolReplayPolicy:
        if self.replay_policy is not None:
            return self.replay_policy
        if self.effects == frozenset({ToolEffect.READ}):
            return "safe"
        return "never"


def _extract_path_values(arguments: Mapping[str, object], key_spec: str) -> list[object]:
    if key_spec.endswith("[]"):
        return []
    head, sep, tail = key_spec.partition("[].")
    if not sep:
        return [arguments[key_spec]] if key_spec in arguments else []
    collection = arguments.get(head)
    if not isinstance(collection, (list, tuple)):
        return []
    extracted: list[object] = []
    for item in collection:
        if isinstance(item, Mapping) and tail in item:
            extracted.append(item[tail])
    return extracted


def all_targets_are_local_uris(definition: ToolDefinition, arguments: Mapping[str, object]) -> bool:
    """True when a local-URI-capable tool declares path targets and every supplied target is ``local://``."""
    if not definition.supports_local_uris or not definition.path_argument_keys:
        return False
    values: list[object] = []
    for key_spec in definition.path_argument_keys:
        values.extend(_extract_path_values(arguments, key_spec))
    if not values:
        return False
    return all(isinstance(value, str) and is_local_uri(value) for value in values)


@dataclass(frozen=True, slots=True)
class ToolCall:
    tool_name: str
    arguments: Mapping[str, object] = field(default_factory=dict)
    tool_call_id: str | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "arguments", own_json_object(self.arguments))

    def __deepcopy__(self, memo: dict[int, object]) -> ToolCall:
        return self


class ToolBody(Protocol):
    """A tool owner's typed payload; not a source of control or call authority."""

    def as_payload(self) -> dict[str, object]: ...


@dataclass(frozen=True, slots=True)
class OpaqueToolBody:
    """JSON returned by an externally shaped MCP or installed-tool endpoint."""

    structured_content: Mapping[str, object]

    def __post_init__(self) -> None:
        object.__setattr__(self, "structured_content", own_json_object(self.structured_content))

    def as_payload(self) -> dict[str, object]:
        return json_wire_object(self.structured_content)

    def __deepcopy__(self, memo: dict[int, object]) -> OpaqueToolBody:
        return self


@dataclass(frozen=True, slots=True)
class ConfirmedStop:
    cancellation_signalled: bool
    side_effect_state: ClassVar[Literal["settled"]] = "settled"
    execution_stopped: ClassVar[Literal[True]] = True


@dataclass(frozen=True, slots=True)
class UnconfirmedStop:
    cancellation_signalled: bool
    side_effect_state: ClassVar[Literal["unknown"]] = "unknown"
    execution_stopped: ClassVar[Literal[False]] = False


type ExecutionObservation = ConfirmedStop | UnconfirmedStop

#: The one confirmed-stop observation every cancelled tool result reports.
CONFIRMED_CANCELLED_STOP = ConfirmedStop(cancellation_signalled=True)


@dataclass(frozen=True, slots=True)
class ReadObservation:
    """One file version a bounded tool result made visible to the model.

    A read-shaped tool declares these on its own result, so the runtime can tell a later call
    (a write, an edit, a structural rewrite) which exact bytes this session's model has already
    seen — without the runtime knowing any product's read semantics. An observation is a claim
    about *this* result: it grants coverage only while it is not clipped, and the runtime never
    merges the lines of two different hashes of the same path.
    """

    path: str
    content_hash: str
    lines: tuple[int, ...] = ()
    line_count: int = 0
    #: The result showed the whole file version, not only a window of it.
    whole_file: bool = False
    #: Something in this observation was cut (a truncated line, a clipped read): it grants
    #: nothing at all, rather than granting a partial truth a guard could rely on.
    clipped: bool = False

    def __post_init__(self) -> None:
        if not isinstance(self.path, str) or not self.path:
            raise ValueError("read observation path must be a non-empty string")
        if not isinstance(self.content_hash, str) or SHA256_PATTERN.match(self.content_hash) is None:
            raise ValueError("read observation content_hash must be a lowercase sha256 digest")
        if not isinstance(self.lines, tuple):
            object.__setattr__(self, "lines", tuple(self.lines))
        seen: set[int] = set()
        for line in self.lines:
            if type(line) is not int or line < 1:
                raise ValueError("read observation lines must be positive integers")
            seen.add(line)
        object.__setattr__(self, "lines", tuple(sorted(seen)))
        if type(self.line_count) is not int or self.line_count < 0:
            raise ValueError("read observation line_count must be a non-negative integer")
        if type(self.whole_file) is not bool:
            raise ValueError("read observation whole_file must be a boolean")
        if type(self.clipped) is not bool:
            raise ValueError("read observation clipped must be a boolean")
        if any(line > self.line_count for line in self.lines):
            raise ValueError("read observation lines must lie within the observed line count")

    def as_payload(self) -> dict[str, object]:
        return {
            "path": self.path,
            "content_hash": self.content_hash,
            "lines": list(self.lines),
            "line_count": self.line_count,
            "whole_file": self.whole_file,
            "clipped": self.clipped,
        }


@dataclass(frozen=True, slots=True)
class ToolSuccess[Body: ToolBody]:
    tool_name: str
    output: ToolOutput = EmptyOutput()
    body: Body | None = None
    #: File versions this success made visible; empty for a result that observed no file.
    coverage: tuple[ReadObservation, ...] = ()
    changes: tuple[Change, ...] = ()
    steering_context: str | None = None
    result_reference: ArtifactReference | None = None
    #: Optional bounded declarative card for client transcript rendering (never sent to the model).
    display: UiViewData | None = None
    status: ClassVar[Literal["ok"]] = "ok"

    def __post_init__(self) -> None:
        if not isinstance(self.coverage, tuple):
            object.__setattr__(self, "coverage", tuple(self.coverage))
        _validate_tool_display(self.display)


@dataclass(frozen=True, slots=True)
class ToolFailure[Body: ToolBody]:
    tool_name: str
    error: str
    output: ToolOutput = EmptyOutput()
    body: Body | None = None
    diagnostics: ToolDiagnostics | None = None
    execution: ExecutionObservation | None = None
    timeout_seconds: int | None = None
    #: Files committed before this invocation failed or was cancelled.
    changes: tuple[Change, ...] = ()
    steering_context: str | None = None
    result_reference: ArtifactReference | None = None
    #: Optional bounded declarative card for client transcript rendering (never sent to the model).
    display: UiViewData | None = None
    status: ClassVar[Literal["error"]] = "error"

    def __post_init__(self) -> None:
        _validate_tool_display(self.display)


type ToolResult = ToolSuccess[Any] | ToolFailure[Any]


def tool_input_validation_failure(tool_name: str, error: ValidationError) -> ToolFailure:
    """Convert a Pydantic argument failure into the public tool result shape."""
    errors: list[dict[str, str]] = []
    for item in error.errors(include_url=False):
        location = ".".join(str(part) for part in item.get("loc", ())) or "<arguments>"
        errors.append(
            {
                "loc": location,
                "msg": str(item.get("msg", "invalid value")),
                "type": str(item.get("type", "value_error")),
            }
        )
    message = validation_error_message(tool_name, error)
    return ToolFailure(
        tool_name=tool_name,
        error=message,
        output=TextOutput(text=message),
        diagnostics=ToolDiagnostics(
            kind="tool_input_validation",
            summary=message,
            details={"reason": "invalid_arguments", "errors": errors[:8]},
            guidance="Retry with arguments that satisfy the tool input schema.",
        ),
    )


def bounded_text_output(
    text: str,
    *,
    services: ArtifactServices | None = None,
    max_bytes: int = TOOL_OUTPUT_BYTES,
    media_type: str = "text/plain; charset=utf-8",
    force_truncated: bool = False,
    source: str | None = None,
) -> tuple[TextOutput, ArtifactReference | None]:
    """Return a UTF-8 byte-bounded ``TextOutput``, spilling full text to ``artifact://`` on truncation."""
    if type(max_bytes) is not int or max_bytes < 1:
        raise ValueError("max_bytes must be a positive integer")
    raw_len = len(text.encode("utf-8"))
    if not force_truncated and raw_len <= max_bytes:
        return TextOutput(text=text, bounds=OutputBounds(source=source)), None

    ref = services.spill_artifact(text, media_type=media_type) if services is not None else None
    note = f"\n... (output truncated; full captured output: {ref.uri})" if ref is not None else "\n... (output truncated)"
    note_bytes = len(note.encode("utf-8"))
    body_budget = max(0, max_bytes - note_bytes)
    clipped, _ = clip_utf8_bytes(text, body_budget)
    rendered = f"{clipped}{note}" if body_budget > 0 else clip_utf8_bytes(note.lstrip("\n"), max_bytes)[0]
    bounds = OutputBounds(truncated=True, partial=True, reference=ref, source=source)
    return TextOutput(text=rendered, bounds=bounds), ref


class PydanticTool[Args](ABC):
    """Tool adapter whose declared model or union is both schema and parsing authority."""

    args_model: type[Args] | None = None
    args_adapter: TypeAdapter[Args] | None = None
    _inferred_schema: tuple[TypeAdapter[Args], Mapping[str, object]] | None = None

    def __init_subclass__(cls, **kwargs: object) -> None:
        super().__init_subclass__(**kwargs)
        raw_def = cls.__dict__.get("definition")
        if not isinstance(raw_def, ToolDefinition) or raw_def.input_schema:
            return
        adapter = cls.args_adapter
        if adapter is None:
            if cls.args_model is None:
                return
            adapter = model_adapter(cls.args_model)
        cls.definition = replace(raw_def, input_schema={"type": "object", **adapter.json_schema()})
        # Keep the inferred schema independent of any later definition or adapter override.
        cls._inferred_schema = adapter, cls.definition.input_schema

    @property
    @abstractmethod
    def definition(self) -> ToolDefinition: ...

    def argument_adapter(self) -> TypeAdapter[Args]:
        if self.args_adapter is not None:
            return self.args_adapter
        if self.args_model is None:
            raise TypeError(f"Tool {self.definition.name} declares no argument model")
        return model_adapter(self.args_model)

    def argument_schema(self) -> dict[str, Any]:
        adapter = self.argument_adapter()
        if self._inferred_schema is not None and self._inferred_schema[0] is adapter:
            return json_wire_object(self._inferred_schema[1])
        return {"type": "object", **adapter.json_schema()}

    def parse_call_arguments(self, call: ToolCall) -> Args | ToolFailure:
        """Validate tool call arguments against the declared schema or model."""
        try:
            return self.argument_adapter().validate_python(json_wire_object(call.arguments))
        except ValidationError as exc:
            return tool_input_validation_failure(self.definition.name, exc)

    def preview_approval(self, arguments: Mapping[str, object], workspace: Path) -> ApprovalDiffPreview | None:
        """Optional pre-execution diff preview for approval gates."""
        _ = (arguments, workspace)
        return None

    def invoke(self, call: ToolCall, *, context: ToolContext, services: PluginServices) -> ToolResult:
        parsed = self.parse_call_arguments(call)
        if isinstance(parsed, ToolFailure):
            return parsed
        return self.invoke_args(parsed, context=context, services=services)

    @abstractmethod
    def invoke_args(self, args: Args, *, context: ToolContext, services: PluginServices) -> ToolResult: ...


@runtime_checkable
class SupportsApprovalPreview(Protocol):
    """Optional tool capability for computing in-memory diff previews before approval."""

    def preview_approval(self, arguments: Mapping[str, object], workspace: Path) -> ApprovalDiffPreview | None: ...


@runtime_checkable
class Tool(Protocol):
    @property
    def definition(self) -> ToolDefinition: ...

    def invoke(self, call: ToolCall, *, context: ToolContext, services: PluginServices) -> ToolResult: ...


@dataclass(frozen=True, slots=True)
class ToolContribution:
    """One session-scoped tool offered by a passive plugin tool source."""

    tool: Tool
    target_id: str

    def __post_init__(self) -> None:
        if not isinstance(self.target_id, str) or not self.target_id or len(self.target_id) > 512 or "\0" in self.target_id:
            raise ValueError("tool contribution target_id must be non-empty text within 512 characters without NUL")


type ToolSource = Callable[[ToolContext, ToolSourceServices], tuple[ToolContribution, ...]]
