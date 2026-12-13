"""Governed invocation services: tools, resources, model queries, and suspension."""

from __future__ import annotations

from collections.abc import Mapping
from typing import TYPE_CHECKING, NoReturn
from uuid import uuid4

from voidcode.sdk._ask_models import AskRequestDraft
from voidcode.sdk._ask_validation import (
    AskAlreadyParked,
    SuspendAsk,
)
from voidcode.sdk.json_values import own_json_object
from voidcode.sdk.services import ModelQueryUnavailable, StructuredModelResult, ToolInvocationReceipt

from ..events import EventType
from ..storage.store import CheckpointKind, SessionStatus
from ._lease import ServiceLease

if TYPE_CHECKING:
    from voidcode.sdk.commands import CommandDescriptor
    from voidcode.sdk.foreground import CompositionDraft, CompositionReceipt
    from voidcode.sdk.services._read_protocols import ConfigSummary, HookCatalogEntry, ObserverCatalogEntry
    from voidcode.sdk.tools import ToolDefinition, ToolVisibility
    from voidcode.sdk.views import ViewCatalogEntry

    from ..plugins import CatalogSnapshot, LeaseContext


class SuspendOutsideTool(PermissionError):
    """A non-tool lease attempted suspension; only tool callbacks have a run cursor to park."""


class InvocationServices(ServiceLease):
    """Tool/resource/model-query requests and their typed suspension paths."""

    def _catalog(self) -> CatalogSnapshot:
        lease = self._active_lease()
        if lease.catalog.snapshot is None:
            callback = self._runtime.catalog_callback
            if callback is None:
                raise RuntimeError("catalog service is unavailable in this runtime")
            lease.catalog.snapshot = callback(lease)
        return lease.catalog.snapshot

    def tool_definition(self, name: str) -> ToolDefinition | None:
        binding = self._catalog().visible.get(_tool_name(name))
        return binding.definition if binding is not None else None

    def tool_owner(self, name: str) -> str | None:
        binding = self._catalog().visible.get(_tool_name(name))
        return binding.owner if binding is not None else None

    def tool_definition_status(self, name: str) -> ToolVisibility:
        name = _tool_name(name)
        catalog = self._catalog()
        if name in catalog.visible:
            return "visible"
        return "invisible" if name in catalog.bindings else "unknown"

    def list_tools(self) -> tuple[ToolDefinition, ...]:
        return tuple(tool.definition for tool in self._catalog().visible.values())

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

    def invoke_tool(
        self,
        name: str,
        arguments: Mapping[str, object] | None = None,
        *,
        expected_revision: str,
    ) -> ToolInvocationReceipt:
        from voidcode.sdk.codec import encode_tool_call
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
        binding = self._catalog().visible.get(name)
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
            CompositionIdempotencyConflict,
            CompositionNestedRefused,
            CompositionReceipt,
            SuspendComposition,
        )

        lease = self._active_lease()
        self._check_suspend_lease(lease, "suspend_foreground_composition")
        park = SuspendComposition(draft, idempotency_key=idempotency_key)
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
        with self._runtime.lease_lock:
            if lease.revoked:
                raise PermissionError("Service lease was revoked")
            lease.staging.suspend = park
        raise park

    def _live_parked_composition(self, session_id: str) -> str | None:
        """The live composition identity in the durable checkpoint, if any."""
        return self._live_parked_value(session_id, "composition_id")

    def suspend_for_ask(self, draft: AskRequestDraft, *, idempotency_key: str | None = None) -> NoReturn:
        """Stage the validated ask draft on a tool lease and raise SuspendAsk."""
        lease = self._active_lease()
        self._check_suspend_lease(lease, "suspend_for_ask")
        park = SuspendAsk(draft, idempotency_key=idempotency_key)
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


def _tool_name(name: str) -> str:
    if not isinstance(name, str) or not name.strip():
        raise ValueError("tool lookup requires a non-empty name")
    return name.strip()
