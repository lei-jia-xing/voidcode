"""MCP configuration validation, tool/resource metadata, and manager contracts."""

from __future__ import annotations

import base64
from collections.abc import Mapping
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path
from typing import TYPE_CHECKING, Any, Final, Literal, Protocol, Self
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from voidcode.sdk.json_values import json_wire_object, own_json_object

if TYPE_CHECKING:
    from voidcode.sdk.provider import ProviderAbortSignal
    from voidcode.sdk.services import ProcessServices


class McpCallStage(StrEnum):
    """Closed manager operation kind; never compare raw stage strings."""

    DISCOVERY = "discovery"
    CALL = "call"
    RESOURCE = "resource"


type McpCallBoundary = Literal["pre_send", "in_flight", "cancelled"]
type McpManagerMode = Literal["disabled", "managed"]
type McpServerStatus = Literal["starting", "running", "stopped", "failed"]
type McpSafetySource = Literal["default-deny", "server-annotations"]


@dataclass(frozen=True, slots=True)
class McpToolSafety:
    """Advisory metadata derived from MCP server-provided safety hints.

    These values are retained for inspection only; runtime permissions and
    replay eligibility come from local policy and never from remote hints.
    """

    read_only: bool = False
    destructive: bool | None = None
    idempotent: bool | None = None
    open_world: bool | None = None
    source: McpSafetySource = "default-deny"

    @classmethod
    def from_hints(
        cls,
        *,
        read_only_hint: bool | None = None,
        destructive_hint: bool | None = None,
        idempotent_hint: bool | None = None,
        open_world_hint: bool | None = None,
    ) -> McpToolSafety:
        """Create safety metadata from MCP tool annotation hints."""

        return cls(
            read_only=read_only_hint is True and destructive_hint is not True,
            destructive=destructive_hint,
            idempotent=idempotent_hint,
            open_world=open_world_hint,
            source="server-annotations",
        )


@dataclass(frozen=True, slots=True)
class McpToolDescriptor:
    """Static MCP tool metadata - does not depend on runtime lifecycle."""

    server_name: str
    tool_name: str
    description: str
    input_schema: dict[str, Any]
    safety: McpToolSafety = field(default_factory=McpToolSafety)
    enabled: bool = True
    disabled_reason: str | None = None


@dataclass(frozen=True, slots=True)
class McpToolCallResult:
    content: list[dict[str, Any]]
    structured_content: dict[str, Any] | None = None
    is_error: bool = False


@dataclass(frozen=True, slots=True)
class McpResourceDescriptor:
    """One server-provided resource descriptor with owned, bounded metadata."""

    server_name: str
    uri: str
    name: str
    title: str | None = None
    description: str | None = None
    mime_type: str | None = None
    size: int | None = None
    icons: tuple[Mapping[str, object], ...] = ()
    annotations: Mapping[str, object] = field(default_factory=dict)
    meta: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not isinstance(self.server_name, str) or not self.server_name:
            raise ValueError("MCP resource descriptor requires a server name")
        if not isinstance(self.uri, str) or not self.uri:
            raise ValueError("MCP resource descriptor requires a URI")
        if not isinstance(self.name, str) or not self.name:
            raise ValueError("MCP resource descriptor requires a name")
        for name in ("title", "description", "mime_type"):
            value = getattr(self, name)
            if value is not None and not isinstance(value, str):
                raise ValueError(f"MCP resource descriptor {name} must be text or None")
        if self.size is not None and (type(self.size) is not int or self.size < 0):
            raise ValueError("MCP resource descriptor size must be a non-negative integer or None")
        icons = tuple(self.icons)
        if any(not isinstance(icon, Mapping) for icon in icons):
            raise ValueError("MCP resource descriptor icons must be JSON objects")
        object.__setattr__(self, "icons", tuple(own_json_object(icon) for icon in icons))
        object.__setattr__(self, "annotations", own_json_object(self.annotations))
        object.__setattr__(self, "meta", own_json_object(self.meta))

    def as_payload(self) -> dict[str, object]:
        payload: dict[str, object] = {"server": self.server_name, "uri": self.uri, "name": self.name}
        for key, value in (("title", self.title), ("description", self.description), ("mimeType", self.mime_type), ("size", self.size)):
            if value is not None:
                payload[key] = value
        if self.icons:
            payload["icons"] = list(self.icons)
        if self.annotations:
            payload["annotations"] = self.annotations
        if self.meta:
            payload["_meta"] = self.meta
        return json_wire_object(payload)


@dataclass(frozen=True, slots=True)
class McpTextResourceContents:
    uri: str
    text: str
    mime_type: str | None = None
    meta: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not isinstance(self.uri, str) or not self.uri:
            raise ValueError("MCP text resource contents require a URI")
        if not isinstance(self.text, str):
            raise ValueError("MCP text resource contents require text")
        if self.mime_type is not None and not isinstance(self.mime_type, str):
            raise ValueError("MCP text resource contents MIME type must be text or None")
        object.__setattr__(self, "meta", own_json_object(self.meta))

    def as_payload(self) -> dict[str, object]:
        payload: dict[str, object] = {"uri": self.uri, "text": self.text}
        if self.mime_type is not None:
            payload["mimeType"] = self.mime_type
        if self.meta:
            payload["_meta"] = self.meta
        return json_wire_object(payload)


@dataclass(frozen=True, slots=True)
class McpBlobResourceContents:
    uri: str
    blob: bytes
    mime_type: str | None = None
    meta: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not isinstance(self.uri, str) or not self.uri:
            raise ValueError("MCP blob resource contents require a URI")
        if not isinstance(self.blob, bytes):
            raise ValueError("MCP blob resource contents require bytes")
        if self.mime_type is not None and not isinstance(self.mime_type, str):
            raise ValueError("MCP blob resource contents MIME type must be text or None")
        object.__setattr__(self, "meta", own_json_object(self.meta))

    def as_payload(self) -> dict[str, object]:
        payload: dict[str, object] = {"uri": self.uri, "blob": base64.b64encode(self.blob).decode("ascii")}
        if self.mime_type is not None:
            payload["mimeType"] = self.mime_type
        if self.meta:
            payload["_meta"] = self.meta
        return json_wire_object(payload)


type McpResourceContents = McpTextResourceContents | McpBlobResourceContents


@dataclass(frozen=True, slots=True)
class McpResourceReadResult:
    contents: tuple[McpResourceContents, ...]

    def __post_init__(self) -> None:
        contents = tuple(self.contents)
        if any(not isinstance(item, (McpTextResourceContents, McpBlobResourceContents)) for item in contents):
            raise ValueError("MCP resource read contents must be typed text or blob values")
        object.__setattr__(self, "contents", contents)

    def as_payload(self) -> dict[str, object]:
        return {"contents": [item.as_payload() for item in self.contents]}


class McpCallError(ValueError):
    """Typed manager failure carrying the execution boundary as data.

    ``request_may_have_started`` is conservative: it is true once the SDK call
    has been entered, even if the remote server never observed the request.
    """

    def __init__(
        self,
        message: str,
        *,
        boundary: McpCallBoundary,
        request_may_have_started: bool,
        cancelled: bool = False,
        timed_out: bool = False,
    ) -> None:
        super().__init__(message)
        self.boundary = boundary
        self.request_may_have_started = request_may_have_started
        self.cancelled = cancelled
        self.timed_out = timed_out


# =============================================================================
# Configuration (mirrors the runtime's RuntimeMcpServerConfig/RuntimeMcpConfig)
# =============================================================================

type McpTransport = Literal["stdio", "remote-http"]
STDIO_TRANSPORT: Final[McpTransport] = "stdio"
REMOTE_HTTP_TRANSPORT: Final[McpTransport] = "remote-http"


class McpServerConfig(BaseModel):
    """Validate one configured server before any process or connection is created."""

    model_config = ConfigDict(extra="forbid", strict=True, hide_input_in_errors=True)

    transport: McpTransport = STDIO_TRANSPORT
    command: list[str] = Field(default_factory=list)
    env: dict[str, str] = Field(default_factory=dict, repr=False)
    url: str | None = None

    @model_validator(mode="after")
    def _transport_fields(self) -> Self:
        if self.transport == STDIO_TRANSPORT:
            if not self.command or any(not part or "\0" in part for part in self.command):
                raise ValueError("stdio command must contain non-empty argv strings")
            if self.url is not None:
                raise ValueError("stdio servers do not accept url")
        else:
            if self.command or self.env:
                raise ValueError("remote-http servers do not accept command or env")
            if self.url is None or urlsplit(self.url).scheme not in {"http", "https"} or not urlsplit(self.url).hostname:
                raise ValueError("remote-http url must be an absolute HTTP(S) URL")
        return self


class McpConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, hide_input_in_errors=True)

    enabled: bool = True
    servers: dict[str, McpServerConfig] = Field(default_factory=dict)
    request_timeout_seconds: float | None = Field(default=None, gt=0, allow_inf_nan=False)

    @field_validator("servers")
    @classmethod
    def _server_names(cls, servers: dict[str, McpServerConfig]) -> dict[str, McpServerConfig]:
        if any(not name.strip() for name in servers):
            raise ValueError("server names must not be empty")
        return servers


@dataclass(frozen=True, slots=True)
class McpConfigState:
    """Static MCP configuration state - does not depend on runtime lifecycle."""

    configured_enabled: bool = False
    servers: dict[str, McpServerConfig] = field(default_factory=dict)

    @classmethod
    def from_config(cls, config: McpConfig | None) -> McpConfigState:
        if config is None:
            return cls()
        return cls(
            configured_enabled=config.enabled,
            servers=dict(config.servers),
        )


# =============================================================================
# Manager state and surface
# =============================================================================


@dataclass(frozen=True, slots=True)
class McpCachedToolSurface:
    """Passively known MCP tool surface, per server, without connecting.

    ``servers`` is keyed by configured server name; a server present with an
    empty tuple is known to expose no tools, which is different from a server
    whose surface was never discovered.
    """

    servers: dict[str, tuple[McpToolDescriptor, ...]] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class McpManagerState:
    """Snapshot of configured servers and their current connection states."""

    mode: McpManagerMode = "disabled"
    configuration: McpConfigState = field(default_factory=McpConfigState)
    servers: dict[str, McpServerRuntimeState] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class McpServerRuntimeState:
    """Runtime-owned connection state for a configured MCP server."""

    status: McpServerStatus = "stopped"
    error: str | None = None


# Protocol definitions for the plugin manager implementation


class McpManager(Protocol):
    """Protocol for the MCP manager - implemented by this plugin."""

    @property
    def configuration(self) -> McpConfigState: ...

    def current_state(self) -> McpManagerState: ...

    def list_tools(
        self,
        *,
        workspace: Path,
        session_id: str,
        process_services: ProcessServices | None = None,
        server_name: str | None = None,
    ) -> tuple[McpToolDescriptor, ...]: ...

    def list_resources(
        self,
        *,
        server_name: str,
        workspace: Path,
        session_id: str,
        process_services: ProcessServices | None = None,
        abort_signal: ProviderAbortSignal | None = None,
    ) -> tuple[McpResourceDescriptor, ...]: ...

    def read_resource(
        self,
        *,
        server_name: str,
        uri: str,
        workspace: Path,
        session_id: str,
        process_services: ProcessServices | None = None,
        abort_signal: ProviderAbortSignal | None = None,
    ) -> McpResourceReadResult: ...

    def cached_surface(
        self,
        *,
        workspace: Path,
    ) -> McpCachedToolSurface: ...

    def descriptor_for(
        self,
        *,
        server_name: str,
        tool_name: str,
    ) -> McpToolDescriptor | None: ...

    def call_tool(
        self,
        *,
        server_name: str,
        tool_name: str,
        arguments: dict[str, Any],
        workspace: Path,
        session_id: str,
        process_services: ProcessServices | None = None,
        abort_signal: ProviderAbortSignal | None = None,
    ) -> McpToolCallResult: ...

    def shutdown(self) -> None: ...


# Constants

MCP_CLIENT_NAME = "voidcode-runtime"
MCP_CLIENT_VERSION = "0.1.0"
