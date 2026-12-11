"""Governed invocation services: tools, resources, model queries, and suspension."""

from __future__ import annotations

import threading
from collections.abc import Mapping
from typing import TYPE_CHECKING, NoReturn
from uuid import uuid4

from voidcode.sdk._ask_models import AskRequestDraft
from voidcode.sdk._ask_validation import (
    AskAlreadyParked,
    SuspendAsk,
)
from voidcode.sdk.json_values import own_json_object
from voidcode.sdk.services import ArtifactReference, ModelQueryUnavailable, StructuredModelResult, ToolInvocationReceipt

from ..artifacts import SHA256_PATTERN
from ..events import EventType
from ..storage.store import CheckpointKind, SessionStatus
from ._lease import ServiceLease

if TYPE_CHECKING:
    from voidcode.sdk.commands import CommandDescriptor
    from voidcode.sdk.foreground import CompositionDraft, CompositionReceipt
    from voidcode.sdk.resources import ResourcePage, ResourceReadRequest
    from voidcode.sdk.services._read_protocols import CatalogSnapshot, ConfigSummary, HookCatalogEntry, ObserverCatalogEntry
    from voidcode.sdk.tools import ToolDefinition, ToolVisibility
    from voidcode.sdk.views import ViewCatalogEntry

    from ..plugins import LeaseContext


class SuspendOutsideTool(PermissionError):
    """A non-tool lease attempted suspension; only tool callbacks have a run cursor to park."""


class InvocationServices(ServiceLease):
    """Tool/resource/model-query requests and their typed suspension paths."""

    def _abort_signal_for(self, lease: LeaseContext) -> _LeaseAbortSignal | _CancelledAbortSignal:
        """The caller's cancellation handle, so reader paging can stop promptly."""
        event = self._runtime.cancel_event_for(lease)
        if event.is_set():
            return _CancelledAbortSignal()
        return _LeaseAbortSignal(event)

    def tool_definition(self, name: str) -> ToolDefinition | None:
        """One definition from the active revision's dispatch snapshot, with this session's visibility.

        Answered by the core, never from a runtime-local copy: only the core knows the reserved
        core surface and the session's profile scope and read-only stance. ``None`` covers both an
        unknown name and a name this session may not see.
        """
        from voidcode.sdk.tools import ToolDefinition as Definition

        lease = self._active_lease()
        callback = self._runtime.tool_definition_callback
        if callback is None:
            raise RuntimeError("tool definitions are unavailable")
        if not isinstance(name, str) or not name.strip():
            raise ValueError("tool_definition requires a non-empty name")
        definition, _reason = callback(lease.identity.session_id, name.strip(), lease.identity.revision_id)
        if definition is None:
            return None
        if isinstance(definition, Definition):
            return definition
        if not isinstance(definition, Mapping):
            raise RuntimeError("tool definitions are unavailable")
        from voidcode.sdk.codec import decode_tool_definition

        return decode_tool_definition(definition)

    def _catalog(self) -> CatalogSnapshot:
        lease = self._active_lease()
        if self._catalog_cache is not None:
            return self._catalog_cache
        callback = self._runtime.catalog_callback
        if callback is None:
            raise RuntimeError("catalog service is unavailable in this runtime")
        self._catalog_cache = callback(lease.identity.session_id)
        return self._catalog_cache

    def tool_owner(self, name: str) -> str | None:
        _lease = self._active_lease()
        if not isinstance(name, str) or not name.strip():
            raise ValueError("tool_owner requires a non-empty name")
        return dict(self._catalog().tool_owners).get(name.strip())

    def tool_definition_status(self, name: str) -> ToolVisibility:
        lease = self._active_lease()
        callback = self._runtime.tool_definition_callback
        if callback is None:
            raise RuntimeError("tool definitions are unavailable")
        if not isinstance(name, str) or not name.strip():
            raise ValueError("tool_definition_status requires a non-empty name")
        definition, reason = callback(lease.identity.session_id, name.strip(), lease.identity.revision_id)
        if definition is not None:
            return "visible"
        return "unknown" if reason == "unknown" else "invisible"

    def list_tools(self) -> tuple[ToolDefinition, ...]:
        catalog = self._catalog()
        visible = set(catalog.visible_tools)
        return tuple(definition for definition in catalog.tools if definition.name in visible)

    def list_commands(self) -> tuple[CommandDescriptor, ...]:
        return self._catalog().commands

    def list_providers(self) -> tuple[str, ...]:
        return self._catalog().providers

    def list_views(self) -> tuple[ViewCatalogEntry, ...]:
        return self._catalog().views

    def list_queries(self) -> tuple[str, ...]:
        return self._catalog().queries

    def config_summary(self) -> ConfigSummary:
        _lease = self._active_lease()
        callback = self._runtime.config_summary_callback
        if callback is None:
            raise RuntimeError("config summary is unavailable in this runtime")
        return callback()

    def list_observers(self) -> tuple[ObserverCatalogEntry, ...]:
        return self._catalog().observers

    def list_hooks(self) -> tuple[HookCatalogEntry, ...]:
        return self._catalog().hooks

    def request_activation(self, reason: str = "") -> None:
        lease = self._active_lease()
        self._check_hook("request_activation")
        if not isinstance(reason, str):
            raise ValueError("request_activation reason must be a string")
        if len(reason) > 500:
            raise ValueError("request_activation reason exceeds 500 characters")
        callback = self._runtime.activation_request_callback
        if callback is None:
            raise RuntimeError("capability activation is unavailable")
        callback(lease.identity, reason)

    def query(self, name: str, arguments: Mapping[str, object] | None = None) -> Mapping[str, object] | None:
        identity = self._active_lease().identity
        return self._runtime.execute_query(
            str(name), own_json_object(dict(arguments or {})), session_id=identity.session_id, workspace=identity.workspace
        )

    def read_resource(self, request: ResourceReadRequest) -> ResourcePage | None:
        from voidcode.sdk.invocation import ToolContext

        lease = self._active_lease()
        self._check_hook("read_resource")
        abort_signal = self._abort_signal_for(lease)
        context = ToolContext(
            workspace=lease.identity.workspace,
            session_id=lease.identity.session_id,
            run_id=lease.identity.run_id,
            invocation_id=lease.identity.invocation_id,
            revision_id=lease.identity.revision_id,
            actor=lease.identity.actor,
            invocation_depth=lease.identity.invocation_depth,
            abort_signal=abort_signal,
        )
        return self._runtime.read_resource(request, context=context)

    def invoke_tool(
        self,
        name: str,
        arguments: Mapping[str, object] | None = None,
        *,
        expected_revision: str,
    ) -> ToolInvocationReceipt:
        from voidcode.sdk.codec import encode_tool_call
        from voidcode.sdk.invocation import ToolContext
        from voidcode.sdk.tools import ToolCall

        from ..storage.store import EventDraft

        lease = self._active_lease()
        self._check_hook("invoke_tool")
        if not isinstance(name, str) or not name.strip():
            raise ValueError("invoke_tool requires a non-empty name")
        if expected_revision != self._runtime.revision_id:
            raise ValueError("invoke_tool expected_revision differs from the active revision")
        if not isinstance(arguments, Mapping) and arguments is not None:
            raise ValueError("invoke_tool arguments must be an object")
        if lease.identity.background_action_id is not None and (
            lease.identity.origin_visible_tools is None or lease.identity.origin_readonly is None or not lease.identity.root_action_id
        ):
            raise PermissionError("background tool requests require captured origin tool, stance, and root authorization")
        if lease.identity.foreground_composition_id is not None and (
            lease.identity.origin_visible_tools is None or lease.identity.origin_readonly is None or not lease.identity.root_action_id
        ):
            raise PermissionError("foreground composition tool requests require captured origin tool, stance, and root authorization")
        request_id = uuid4().hex
        depth = lease.identity.invocation_depth + 1
        call = ToolCall(name, own_json_object(dict(arguments or {})), tool_call_id=request_id)
        root_id = lease.identity.root_action_id or ""
        binding_context = ToolContext(
            workspace=lease.identity.workspace,
            session_id=lease.identity.session_id,
            run_id=lease.identity.run_id,
            invocation_id=lease.identity.invocation_id,
            revision_id=lease.identity.revision_id,
            actor=lease.identity.actor,
            invocation_depth=lease.identity.invocation_depth,
            abort_signal=lease.abort_signal,
            origin_visible_tools=lease.identity.origin_visible_tools,
            origin_readonly=lease.identity.origin_readonly,
            foreground_composition_id=lease.identity.foreground_composition_id,
            background_action_id=lease.identity.background_action_id,
        )
        binding = self._runtime.resolve_tool(name, binding_context)
        payload: dict[str, object] = {
            "request_id": request_id,
            "call": encode_tool_call(call),
            "expected_revision": expected_revision,
            "requester": lease.identity.owner,
            "root_id": root_id,
            "root_action_budget": lease.identity.initial_root_budget,
            "caller_invocation_id": lease.identity.invocation_id,
            "depth": depth,
        }
        if binding is not None:
            payload["owner"] = binding.owner
            payload["definition_digest"] = binding.digest
            payload["target_id"] = binding.target_id
        if lease.identity.origin_visible_tools is not None:
            payload["origin_visible_tools"] = list(lease.identity.origin_visible_tools)
        if lease.identity.origin_readonly is not None:
            payload["origin_readonly"] = lease.identity.origin_readonly
        if lease.identity.background_action_id is not None:
            payload["background_action_id"] = lease.identity.background_action_id
            payload["result_delivery"] = "requester"
        if lease.identity.foreground_composition_id is not None:
            payload["foreground_composition_id"] = lease.identity.foreground_composition_id
            payload["result_delivery"] = "requester"
        with self._runtime.lease_lock:
            if lease.revoked:
                raise PermissionError("Service lease was revoked")
            lease.staging.events.append(EventDraft(EventType.TOOL_DEFERRED, "core", "plugin", payload))
        return ToolInvocationReceipt(request_id=request_id, tool_name=name, depth=depth)

    def _check_suspend_lease(self, lease: LeaseContext, method: str) -> None:
        """Refuse suspension from any lease that is not a tool callback's own."""
        if lease.identity.tool_callback and not lease.identity.hook and lease.identity.background_action_id is None:
            return
        if lease.identity.hook:
            kind = "hook"
        elif lease.identity.background_action_id is not None:
            kind = "background"
        elif lease.identity.actor == "user":
            kind = "command"
        else:
            kind = "non-tool"
        raise SuspendOutsideTool(f"{method} requires a tool-callback lease; {kind} leases cannot suspend because they have no run cursor to park")

    def _live_parked_value(self, session_id: str, key: str) -> str | None:
        """Checkpoint payload string under ``key`` when the session is parked WAITING.

        Advisory (no session lock): park-commit re-checks authoritatively.
        """
        store = self._runtime.require_store()
        try:
            session = store.session(session_id)
        except KeyError:
            return None
        if session.status is not SessionStatus.WAITING:
            return None
        checkpoint = store.checkpoint(session_id)
        if checkpoint is None or checkpoint.kind is CheckpointKind.TERMINAL or checkpoint.run_id != session.run_id:
            return None
        candidate = checkpoint.payload.get(key)
        return candidate if isinstance(candidate, str) and candidate else None

    def _live_parked_ask(self, session_id: str) -> str | None:
        """The live parked ask request id for this session, if the store shows one."""
        return self._live_parked_value(session_id, "ask_request_id")

    def suspend_foreground_composition(self, draft: CompositionDraft, *, idempotency_key: str | None = None) -> CompositionReceipt:
        """Stage a governed composition, or return its existing idempotent identity."""
        from hashlib import sha256

        from voidcode.sdk.foreground import (
            CompositionDraft,
            CompositionIdempotencyConflict,
            CompositionNestedRefused,
            CompositionReceipt,
            SuspendComposition,
        )

        lease = self._active_lease()
        self._check_suspend_lease(lease, "suspend_foreground_composition")
        if not isinstance(draft, CompositionDraft):
            raise ValueError("suspend_foreground_composition requires a CompositionDraft")
        if idempotency_key is not None and (not isinstance(idempotency_key, str) or not idempotency_key):
            raise ValueError("composition idempotency key must be non-empty text or null")
        if lease.identity.foreground_composition_id is not None:
            raise CompositionNestedRefused("a foreground composition driver cannot suspend a nested composition")
        if lease.staging.suspend is not None:
            raise CompositionNestedRefused("a foreground composition suspension is already staged on this lease")
        if idempotency_key is not None:
            composition_id = sha256("\0".join((lease.identity.session_id, lease.identity.owner, idempotency_key)).encode("utf-8")).hexdigest()
            existing = self._runtime.require_store().background_action(composition_id)
            if existing is not None:
                action = existing.payload.get("action")
                tool_name = action.get("tool_name") if isinstance(action, Mapping) else None
                if (
                    existing.owner != lease.identity.owner
                    or existing.session_id != lease.identity.session_id
                    or existing.revision_id != lease.identity.revision_id
                    or existing.root_id != lease.identity.root_action_id
                    or existing.idempotency_key != idempotency_key
                    or not isinstance(action, Mapping)
                    or action.get("kind") != "foreground_composition"
                    or action.get("draft") != draft.as_payload()
                    or existing.payload.get("root_action_budget") != lease.identity.initial_root_budget
                    or not isinstance(tool_name, str)
                ):
                    raise CompositionIdempotencyConflict("composition idempotency key was already used for a different draft or authorization")
                return CompositionReceipt(composition_id, tool_name, lease.identity.invocation_depth)
        live_id = self._live_parked_composition(lease.identity.session_id)
        if live_id is not None:
            raise CompositionNestedRefused(f"session {lease.identity.session_id!r} already holds foreground composition {live_id!r}")
        park = SuspendComposition(draft, idempotency_key=idempotency_key)
        with self._runtime.lease_lock:
            if lease.revoked:
                raise PermissionError("Service lease was revoked")
            lease.staging.suspend = park
        raise park

    def _live_parked_composition(self, session_id: str) -> str | None:
        """The live composition identity in the durable checkpoint, if any."""
        return self._live_parked_value(session_id, "composition_id")

    def suspend_for_ask(self, draft: AskRequestDraft, *, idempotency_key: str | None = None) -> NoReturn:
        """Validate refs/shape on the lease, stage the ask intent, raise SuspendAsk (never returns).

        Tool-callback leases only. Media digests are shape-checked here; existence
        is resolved by the plugin via read_artifact BEFORE suspending. A second
        suspend while the session holds a live park is refused with AskAlreadyParked.
        """
        lease = self._active_lease()
        self._check_suspend_lease(lease, "suspend_for_ask")
        park = SuspendAsk(draft, idempotency_key=idempotency_key)
        for reference in draft.media:
            if (
                not isinstance(reference, ArtifactReference)
                or not isinstance(reference.sha256, str)
                or SHA256_PATTERN.fullmatch(reference.sha256) is None
                or type(reference.bytes) is not int
                or reference.bytes < 0
                or not isinstance(reference.media_type, str)
                or not reference.media_type
            ):
                raise ValueError("ask media requires ArtifactReference entries with a lowercase sha256 digest, byte count, and media type")
        if lease.staging.suspend is not None:
            raise AskAlreadyParked("AskAlreadyParked: a suspension is already staged on this lease; refusing a second suspend")
        live_request = self._live_parked_ask(lease.identity.session_id)
        if live_request is not None:
            raise AskAlreadyParked(
                f"AskAlreadyParked: session {lease.identity.session_id!r} already holds live ask {live_request!r}; refusing a second suspend"
            )
        with self._runtime.lease_lock:
            if lease.revoked:
                raise PermissionError("Service lease was revoked")
            lease.staging.suspend = park
        raise park

    def model_query(self, prompt: str, *, model: str | None = None, max_output_tokens: int | None = None, include_context: bool = False) -> str:
        lease = self._active_lease()
        self._check_hook("model_query")
        callback = self._runtime.model_query_callback
        if callback is None:
            raise ModelQueryUnavailable("governed model queries are unavailable")
        if model is not None and not isinstance(model, str):
            raise ValueError("model must be a string or null")
        if max_output_tokens is not None and type(max_output_tokens) is not int:
            raise ValueError("max_output_tokens must be an integer or null")
        if type(include_context) is not bool:
            raise ValueError("include_context must be a boolean")
        return callback(
            lease.identity.session_id,
            str(prompt),
            model,
            max_output_tokens,
            include_context,
            lease.identity.owner,
            lease.abort_signal,
        )

    def model_query_structured(
        self,
        prompt: str,
        *,
        result_schema: Mapping[str, object],
        model: str | None = None,
        max_output_tokens: int | None = None,
        include_context: bool = False,
    ) -> StructuredModelResult:
        lease = self._active_lease()
        self._check_hook("model_query_structured")
        callback = self._runtime.model_query_structured_callback
        if callback is None:
            raise ModelQueryUnavailable("governed model queries are unavailable")
        if not isinstance(result_schema, Mapping):
            raise ValueError("result_schema must be an object")
        if model is not None and not isinstance(model, str):
            raise ValueError("model must be a string or null")
        if max_output_tokens is not None and type(max_output_tokens) is not int:
            raise ValueError("max_output_tokens must be an integer or null")
        if type(include_context) is not bool:
            raise ValueError("include_context must be a boolean")
        return callback(
            lease.identity.session_id,
            str(prompt),
            result_schema,
            model,
            max_output_tokens,
            include_context,
            lease.identity.owner,
            lease.abort_signal,
        )


class _LeaseAbortSignal:
    """A ``ProviderAbortSignal`` view over one lease's runtime cancel event."""

    def __init__(self, event: threading.Event) -> None:
        self._event = event

    @property
    def cancelled(self) -> bool:
        return bool(self._event.is_set())

    @property
    def reason(self) -> str | None:
        return "cancelled" if self.cancelled else None

    def set_cancelled(self, value: bool, *, reason: str | None = None) -> None:
        del reason
        if value:
            self._event.set()
        else:
            self._event.clear()


class _CancelledAbortSignal:
    """An already-cancelled signal for a revoked parent lease."""

    @property
    def cancelled(self) -> bool:
        return True

    @property
    def reason(self) -> str | None:
        return "cancelled"

    def set_cancelled(self, value: bool, *, reason: str | None = None) -> None:
        del value, reason
