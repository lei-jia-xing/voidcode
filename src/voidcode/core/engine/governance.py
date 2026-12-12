"""Tool governance, visibility filtering, approval policy, and request measurement."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping
from contextlib import AbstractContextManager
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Literal, Protocol

import jsonschema
from jsonschema.protocols import Validator
from referencing import Registry

from voidcode.sdk.services.common import SQLITE_INT_MAX

from ...sdk._client_run_models import ApprovalPolicyRule
from ...sdk.codec import encode_tool_definition
from ...sdk.hooks import (
    RequestWindow,
    ToolOutputReplacement,
    ToolPolicyDecision,
    ToolPolicyDeny,
    ToolPolicyIntent,
    ToolPolicyPhase,
    ToolRewrite,
    WindowSegment,
)
from ...sdk.invocation import ToolContext
from ...sdk.json_values import json_wire_object, own_json_object
from ...sdk.provider import ProviderAbortSignal, ProviderMessage
from ...sdk.resources import documented_tool_name
from ...sdk.tools import (
    AttachmentOutput,
    CompositeOutput,
    EmptyOutput,
    OutputBounds,
    TextOutput,
    TextPart,
    ToolCall,
    ToolDefinition,
    ToolEffect,
    ToolFailure,
    ToolOutput,
    ToolResult,
    composite_ordered_text,
    denied_under_restriction,
    has_external_mutations,
)
from .._snapshot_contracts import ToolVisibilitySnapshot
from ..events import EventType
from ..execution import HookTransform, RewriteStep, _Execution
from ..plugins import EffectiveTool
from ..plugins._dynamic import tool_binding_digest
from ..storage.store import EventDraft, SessionRecord, SqliteStore, canonical_json

#: A hook note/failure is durable evidence, not a result body: bound it so a broken or
#: verbose hook cannot grow an event without limit. The plugin's own 2000-character
#: note bound stays authoritative for what it returns; this is the core's last line.
_HOOK_EVENT_TEXT_BYTES = 8192
_HOOK_EVENT_TRUNCATION = "\n[truncated]"


def bounded_hook_text(text: str) -> tuple[str, bool]:
    """Return UTF-8-bounded text and whether it was clipped for the durable event."""
    encoded = text.encode("utf-8", errors="replace")
    if len(encoded) <= _HOOK_EVENT_TEXT_BYTES:
        return encoded.decode("utf-8"), False
    clipped = encoded[:_HOOK_EVENT_TEXT_BYTES].decode("utf-8", errors="ignore")
    return f"{clipped}{_HOOK_EVENT_TRUNCATION}", True


def _append_output_note(output: ToolOutput, note: str) -> ToolOutput:
    """Append one hook note without changing a result output's type or content.

    Every member of the closed ``ToolOutput`` union has a safe note slot: text results
    append text, composite results append one ``TextPart`` (never dropping media, table,
    or JSON parts), and presentation-only results extend their presentation. Bounds and
    references stay attached to the original output. An output outside that union is a
    producer contract violation; refuse it visibly instead of flattening it to text.
    """
    if isinstance(output, TextOutput):
        return replace(output, text=f"{output.text}\n\n{note}" if output.text else note)
    if isinstance(output, CompositeOutput):
        return replace(output, parts=(*output.parts, TextPart(note)))
    if isinstance(output, (EmptyOutput, AttachmentOutput)):
        return replace(output, presentation=f"{output.presentation}\n\n{note}" if output.presentation else note)
    raise TypeError(f"post-tool hook cannot append a note to output type {type(output).__name__}")


def _deferred_stub(definition: ToolDefinition) -> ToolDefinition:
    """Index-only advertisement of a not-yet-loaded deferred tool."""
    return replace(
        definition,
        description=f"{definition.description}\nDeferred tool: read its full documentation at `tool://{definition.name}` before calling it.",
        input_schema={"type": "object"},
    )


def _hook_observation_text(output: ToolOutput) -> str:
    """The readable result text one post-tool hook observes; never a hook's own note."""
    if isinstance(output, TextOutput):
        return output.text
    if isinstance(output, CompositeOutput):
        return composite_ordered_text(output)
    return output.presentation or ""


def _lifecycle_hook_recorded(execution: _Execution, kind: str, owner: str) -> bool:
    """Whether this run already has a durable lifecycle record for this owner and kind.

    The event is written after the hook runs, so it is exactly the guard that prevents a
    same-run continuation/crash re-entry from firing a side effect twice.
    """
    return any(
        event.event_type == EventType.HOOK_INVOKED
        and event.run_id == execution.run_id
        and event.payload.get("kind") == kind
        and event.payload.get("owner") == owner
        for event in execution.events
    )


@dataclass(frozen=True, slots=True)
class GateOutcome:
    """Gate verdict: ``call`` is the effective call; a denial discards rewrites."""

    denial: str | None
    call: ToolCall
    rewrites: tuple[RewriteStep, ...] = ()


def _hook_event(
    execution: _Execution,
    kind: str,
    owner: str,
    *,
    outcome: Literal["noted", "silent", "failed"],
    note: str = "",
    failure: str = "",
    status: str = "",
) -> EventDraft:
    """Build one durable hook outcome event with bounded text fields."""
    payload: dict[str, object] = {
        "kind": kind,
        "owner": owner,
        "logical_turn": execution.cursor.logical_turn,
        "status": status,
        "outcome": outcome,
    }
    if note:
        bounded, truncated = bounded_hook_text(note)
        payload["note"] = bounded
        payload["note_truncated"] = truncated
    if failure:
        bounded, truncated = bounded_hook_text(failure)
        payload["failure"] = bounded
        payload["failure_truncated"] = truncated
    return EventDraft(EventType.HOOK_INVOKED, "core", "plugin", payload)


def tool_schema_characters(tools: tuple[ToolDefinition, ...]) -> int:
    """Characters of the core-side neutral tool encoding this dispatch advertises."""
    return sum(len(canonical_json(encode_tool_definition(tool))) for tool in tools)


def request_window(
    messages: tuple[ProviderMessage, ...],
    tools: tuple[ToolDefinition, ...],
) -> RequestWindow:
    """Measure the request exactly as it is about to be sent (core truth, no estimates).

    Per-segment facts are character counts and digests of the literal strings, so a client
    panel derives its view from measurements; token counts stay provider-reported usage.
    Image inventory counts carried attachments and their base64-text bytes, never tokens.
    """
    segments: list[WindowSegment] = []
    message_characters = 0
    for message in messages:
        content = message.content or ""
        characters = len(content)
        message_characters += characters
        segments.append(
            WindowSegment(
                role=message.role,
                characters=characters,
                sha256=hashlib.sha256(content.encode("utf-8")).hexdigest(),
                tool_calls=len(message.tool_calls),
                tool_name=message.tool_name,
                reasoning_characters=len(message.reasoning or ""),
                image_count=len(message.images),
                image_bytes=sum(len(image.data.encode("utf-8")) for image in message.images),
                cache_scope=message.cache_scope,
            )
        )
    schema_chars = tool_schema_characters(tools)
    return RequestWindow(
        message_characters=message_characters,
        tool_schema_characters=schema_chars,
        segments=tuple(segments),
        tool_count=len(tools),
    )


def validate_steps(max_steps: int | None) -> None:
    if max_steps is not None and (type(max_steps) is not int or max_steps < 1):
        raise ValueError("max_steps must be a positive integer or null")


def validate_interaction(interaction: Literal["interactive", "unattended"] | None) -> None:
    if interaction is not None and interaction not in ("interactive", "unattended"):
        raise ValueError('interaction must be "interactive", "unattended", or null')


def validate_root_action_budget(budget: int | None) -> None:
    if budget is not None and (type(budget) is not int or not 0 <= budget <= SQLITE_INT_MAX):
        raise ValueError("root_action_budget must fit a non-negative SQLite INTEGER")


class GovernanceSnapshot(ToolVisibilitySnapshot, Protocol):
    """The capability snapshot tool governance operations inspect."""

    @property
    def revision_id(self) -> str: ...

    def definition_of(self, name: str) -> ToolDefinition | None: ...

    def validator_of(self, name: str) -> Validator | None: ...


class GovernanceHost(Protocol):
    """Host requirements for tool governance."""

    @property
    def store(self) -> SqliteStore: ...

    @property
    def policy_read_only(self) -> bool: ...

    @property
    def approval_mode(self) -> str: ...

    @property
    def snapshot(self) -> GovernanceSnapshot | None: ...

    @property
    def default_abort(self) -> ProviderAbortSignal | None: ...

    def active_abort(self, session_id: str) -> ProviderAbortSignal | None: ...

    @property
    def revision_id(self) -> str: ...

    def session(self, session_id: str) -> SessionRecord: ...

    def session_lock(self, session_id: str) -> AbstractContextManager[None]: ...

    def notify_commit(self) -> None: ...

    def commit_hook_events(self, execution: _Execution, events: tuple[EventDraft, ...]) -> None:
        """Commit hook bookkeeping events without advancing the checkpoint.

        Lifecycle hooks are observational: their outcome must be durable before the
        run continues, but must not change the run's decision or checkpoint.
        """
        ...


class ToolGovernance:
    """Enforces tool visibility, pre-tool gates, approval modes, and post-tool hooks."""

    def __init__(self, host: GovernanceHost) -> None:
        self._host = host

    def session_read_only(self, session_id: str) -> bool:
        """Effective read-only for one session: the frozen core policy OR owner overlays."""
        if self._host.policy_read_only:
            return True
        return bool(self._host.store.session_overlays(session_id))

    @staticmethod
    def _context(execution: _Execution) -> ToolContext:
        return ToolContext(
            workspace=Path(execution.session.workspace),
            session_id=execution.session.session_id,
            run_id=execution.run_id,
            invocation_id="catalog",
            revision_id=execution.session.active_revision_id,
            actor="plugin",
            logical_turn=execution.cursor.logical_turn,
            invocation_depth=execution.cursor.deferred_depth,
            origin_visible_tools=execution.cursor.deferred_origin_tools,
            origin_readonly=execution.cursor.deferred_origin_readonly,
            background_action_id=execution.cursor.deferred_action_id,
        )

    @staticmethod
    def _compose_tools(context: ToolContext, snapshot: ToolVisibilitySnapshot) -> tuple[EffectiveTool, ...]:
        composed: list[EffectiveTool] = []
        seen: set[str] = set()
        for definition in snapshot.tools:
            if definition.name in seen:
                raise ValueError(f"effective tool catalog contains duplicate name: {definition.name}")
            seen.add(definition.name)
            if definition.name in snapshot.native_tools:
                tool = None
                owner = "core"
            else:
                tool = snapshot.plugin_runtime.tool_instance(definition.name)
                if tool is None:
                    raise ValueError(f"static tool {definition.name!r} has no runtime binding")
                owner = snapshot.plugin_runtime.owner(definition.name)
            composed.append(
                EffectiveTool(
                    definition=definition,
                    tool=tool,
                    owner=owner,
                    target_id=definition.name,
                    digest=tool_binding_digest(owner, definition.name, definition),
                )
            )
        dynamic = snapshot.plugin_runtime.contribute_tools(context)
        for binding in sorted(dynamic, key=lambda item: item.definition.name):
            name = binding.definition.name
            if name in seen:
                raise ValueError(f"dynamic tool {name!r} collides with an admitted tool")
            seen.add(name)
            composed.append(binding)
        return tuple(composed)

    @staticmethod
    def _filter_tools(
        tools: tuple[EffectiveTool, ...],
        *,
        scope: tuple[str, ...] | None,
        origin_tools: tuple[str, ...] | None,
        restrictive: bool,
    ) -> tuple[EffectiveTool, ...]:
        if scope is not None:
            allowed_scope = set(scope)
            tools = tuple(tool for tool in tools if tool.definition.name in allowed_scope)
        if origin_tools is not None:
            allowed_origin = set(origin_tools)
            tools = tuple(tool for tool in tools if tool.definition.name in allowed_origin)
        if restrictive:
            tools = tuple(tool for tool in tools if not denied_under_restriction(tool.definition.effects))
        return tools

    @staticmethod
    def _catalog_digest(tools: tuple[EffectiveTool, ...]) -> str:
        payload = [{"name": tool.definition.name, "digest": tool.digest} for tool in tools]
        encoded = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)
        return hashlib.sha256(encoded.encode("utf-8")).hexdigest()

    def effective_tools(
        self,
        execution: _Execution,
        snapshot: GovernanceSnapshot,
        *,
        refresh: bool = False,
    ) -> tuple[EffectiveTool, ...]:
        if not refresh and execution.effective_tools is not None:
            return execution.effective_tools
        context = self._context(execution)
        if context.revision_id != snapshot.revision_id:
            raise ValueError("effective tool catalog revision does not match the dispatch snapshot")
        if refresh or execution.catalog_tools is None:
            execution.catalog_tools = self._compose_tools(context, snapshot)
        tools = self._filter_tools(
            execution.catalog_tools,
            scope=execution.session.tool_allowlist,
            origin_tools=execution.cursor.deferred_origin_tools,
            restrictive=self.session_read_only(execution.session.session_id) or execution.cursor.deferred_origin_readonly is True,
        )
        execution.effective_tools = tools
        execution.effective_tools_digest = self._catalog_digest(tools)
        return tools

    def catalog_tool(self, execution: _Execution, snapshot: GovernanceSnapshot, name: str) -> EffectiveTool | None:
        if execution.catalog_tools is None:
            self.effective_tools(execution, snapshot)
        assert execution.catalog_tools is not None
        return next((tool for tool in execution.catalog_tools if tool.definition.name == name), None)

    def effective_tool(self, execution: _Execution, snapshot: GovernanceSnapshot, name: str) -> EffectiveTool | None:
        return next((tool for tool in self.effective_tools(execution, snapshot) if tool.definition.name == name), None)

    def visible_tools(
        self,
        execution: _Execution,
        snapshot: GovernanceSnapshot,
        *,
        refresh: bool = False,
    ) -> tuple[ToolDefinition, ...]:
        """Effective catalog for this dispatch; unloaded deferred tools appear as stubs."""
        tools = self.effective_tools(execution, snapshot, refresh=refresh)
        if not any(tool.definition.deferred for tool in tools):
            return tuple(tool.definition for tool in tools)
        # Without an admitted tool:// reader the model could never load the
        # definition; advertise it in full instead of a dead-end stub.
        if "tool" not in snapshot.plugin_runtime.resource_schemes:
            return tuple(tool.definition for tool in tools)
        documented = self._documented_tools(execution)
        return tuple(
            _deferred_stub(tool.definition) if tool.definition.deferred and tool.definition.name not in documented else tool.definition
            for tool in tools
        )

    @staticmethod
    def _documented_tools(execution: _Execution) -> frozenset[str]:
        """Tools whose ``tool://`` documentation was read (SDK body contract, committed events)."""
        documented: set[str] = set()
        for event in execution.events:
            if event.event_type != EventType.TOOL_COMPLETED:
                continue
            if event.payload.get("deferred") is True and event.payload.get("result_delivery") == "requester":
                # Requester-only deferred results never reach the model (projection
                # skips them), so they cannot have loaded anything.
                continue
            raw_result = event.payload.get("result")
            if not isinstance(raw_result, Mapping) or raw_result.get("status") != "ok":
                continue
            name = documented_tool_name(raw_result.get("body"))
            if name is not None:
                documented.add(name)
        return frozenset(documented)

    def visible_tool_names_for_session(self, session_id: str, snapshot: ToolVisibilitySnapshot) -> tuple[str, ...]:
        session = self._host.store.session(session_id)
        context = ToolContext(
            workspace=snapshot.plugin_runtime.workspace,
            session_id=session_id,
            run_id="",
            invocation_id="catalog",
            revision_id=session.active_revision_id,
            actor="plugin",
        )
        tools = self._filter_tools(
            self._compose_tools(context, snapshot),
            scope=session.tool_allowlist,
            origin_tools=None,
            restrictive=self.session_read_only(session_id),
        )
        return tuple(tool.definition.name for tool in tools)

    def visible_tool_definition(self, session_id: str, name: str, revision_id: str) -> tuple[Mapping[str, object] | None, str]:
        """One definition from the active revision's dispatch snapshot, with this session's filters.

        The same source and the same predicate ``visible_tools`` applies: the session's profile
        scope first, then the effective read-only stance (frozen policy or owner overlays). It
        answers ``(None, reason)`` instead of raising, so a documentation read reports the actual
        visibility instead of guessing it.
        """
        snapshot = self._host.snapshot
        if snapshot is None or snapshot.revision_id != revision_id:
            raise ValueError("the lease's revision is no longer the active capability revision")
        session = self._host.store.session(session_id)
        context = ToolContext(
            workspace=snapshot.plugin_runtime.workspace,
            session_id=session_id,
            run_id="",
            invocation_id="catalog",
            revision_id=session.active_revision_id,
            actor="plugin",
        )
        tools = self._filter_tools(
            self._compose_tools(context, snapshot),
            scope=session.tool_allowlist,
            origin_tools=None,
            restrictive=self.session_read_only(session_id),
        )
        binding = next((tool for tool in tools if tool.definition.name == name), None)
        if binding is None:
            if snapshot.definition_of(name) is None and all(tool.definition.name != name for tool in self._compose_tools(context, snapshot)):
                return None, "unknown"
            return None, "scope" if session.tool_allowlist is not None and name not in session.tool_allowlist else "read_only"
        return encode_tool_definition(binding.definition), "visible"

    def denial(self, call: ToolCall, definition: ToolDefinition, *, read_only: bool | None = None) -> str | None:
        snapshot = self._host.snapshot
        validator = None if snapshot is None else snapshot.validator_of(definition.name)
        if validator is None and definition.input_schema:
            validator = jsonschema.Draft202012Validator(json_wire_object(definition.input_schema), registry=Registry())
        if validator is not None:
            try:
                validator.validate(json_wire_object(call.arguments))
            except jsonschema.ValidationError:
                return "tool arguments failed the admitted JSON schema"
        # read_only denies EXTERNAL mutation only: reads and internal state
        # operations (SESSION) stay available in every mode. The session's effective
        # restriction includes its owner overlays (plan mode) as well as the frozen policy.
        restricted = self._host.policy_read_only if read_only is None else read_only
        if restricted and denied_under_restriction(definition.effects):
            return "read-only policy denies the declared tool effects"
        return None

    def needs_approval(self, definition: ToolDefinition) -> bool:
        effects = definition.effects
        if not has_external_mutations(effects):
            # Reads and internal state operations (SESSION) mutate nothing
            # external, so no mode gates them behind a human decision.
            return False
        mode = self._host.approval_mode
        if mode == "yolo":
            return False
        return not (mode == "write" and effects and effects <= {ToolEffect.READ, ToolEffect.WRITE})

    def tool_policy_decision(
        self,
        execution: _Execution,
        snapshot: GovernanceSnapshot,
        call: ToolCall,
        definition: ToolDefinition,
        effective: EffectiveTool,
        *,
        restrictive: bool,
        phase: ToolPolicyPhase,
    ) -> tuple[str, ToolPolicyDecision] | None:
        """Rule on one effective call via the admitted tool policy, or None when it does not match.

        A policy failure is a denial decision (fail-closed, like a gate failure);
        schema validation and the restrictive stance remain the core's, applied
        by the caller before and after this ruling. Native tools are exempt:
        the reserved ``reload`` tool keeps its core approval park and candidate
        pinning, which a policy ``Allow`` would otherwise skip.
        """
        if call.tool_name in snapshot.native_tools:
            return None
        owner = snapshot.plugin_runtime.tool_policy_owner_for(call.tool_name, frozenset(definition.effects))
        if owner is None:
            return None
        abort_signal = self._hook_abort_signal(execution.session.session_id)
        try:
            grant_satisfied = self.has_approval_policy(
                execution.session.session_id,
                call.tool_name,
                call.arguments,
                definition_digest=effective.digest,
                target_id=effective.target_id,
            )
            intent = ToolPolicyIntent(
                tool_name=call.tool_name,
                tool_call_id=call.tool_call_id,
                arguments=call.arguments,
                definition=definition,
                owner=effective.owner,
                restrictive=restrictive,
                phase=phase,
                grant_satisfied=grant_satisfied,
            )
            decision = snapshot.plugin_runtime.tool_policy(
                owner,
                intent,
                session_id=execution.session.session_id,
                run_id=execution.run_id,
                readonly=restrictive,
                logical_turn=execution.cursor.logical_turn,
                abort_signal=abort_signal,
            )
        except Exception as exc:
            return owner, ToolPolicyDeny(f"tool policy {owner} failed: {type(exc).__name__}: {exc}")
        return owner, decision

    def has_approval_policy(
        self,
        session_id: str,
        tool_name: str,
        arguments: Mapping[str, object],
        *,
        definition_digest: str = "",
        target_id: str = "",
    ) -> bool:
        for policy in self._host.store.approval_policies(session_id):
            if policy.tool_name not in ("*", tool_name):
                continue
            if policy.definition_digest and policy.definition_digest != definition_digest:
                continue
            if policy.target_id and policy.target_id != target_id:
                continue
            if policy.pattern is None:
                return True
            path = arguments.get("path")
            if isinstance(path, str) and (path.startswith(policy.pattern) or path == policy.pattern):
                return True
            command = arguments.get("command")
            if isinstance(command, str) and (command.startswith(policy.pattern) or command == policy.pattern):
                return True
            for val in arguments.values():
                if isinstance(val, str) and (val.startswith(policy.pattern) or val == policy.pattern):
                    return True
        return False

    def list_approval_policies(self, session_id: str) -> list[ApprovalPolicyRule]:
        self._host.session(session_id)
        return [
            ApprovalPolicyRule(
                rule_id=record.rule_id,
                tool_name=record.tool_name,
                pattern=record.pattern,
                created_at=record.created_at,
            )
            for record in self._host.store.approval_policies(session_id)
        ]

    def revoke_approval_policy(self, session_id: str, rule_id: str) -> bool:
        with self._host.session_lock(session_id):
            self._host.session(session_id).require_unarchived()
            revoked = self._host.store.revoke_approval_policy(session_id, rule_id, revision_id=self._host.revision_id)
            if revoked:
                self._host.notify_commit()
            return revoked

    def _hook_abort_signal(
        self,
        session_id: str,
        *,
        include_session_abort: bool = True,
        explicit: ProviderAbortSignal | None = None,
    ) -> ProviderAbortSignal | None:
        if explicit is not None:
            return explicit
        if include_session_abort:
            session_abort = self._host.active_abort(session_id)
            if session_abort is not None:
                return session_abort
        return self._host.default_abort

    def _call_effects(
        self,
        execution: _Execution,
        snapshot: GovernanceSnapshot,
        tool_name: str,
    ) -> frozenset[ToolEffect] | None:
        definition = snapshot.definition_of(tool_name)
        if definition is None:
            effective = self.catalog_tool(execution, snapshot, tool_name)
            definition = effective.definition if effective is not None else None
        return None if definition is None else frozenset(definition.effects)

    def _matched_tool_hooks(
        self,
        execution: _Execution,
        snapshot: GovernanceSnapshot,
        call: ToolCall,
        *,
        kind: Literal["pre", "post"],
    ) -> tuple[tuple[str, tuple[str, ...], bool], ...]:
        runtime = snapshot.plugin_runtime
        hooks = runtime.pre_tool_hooks if kind == "pre" else runtime.post_tool_hooks
        if not hooks:
            return ()
        method = "pre_tool_hooks_for" if kind == "pre" else "post_tool_hooks_for"
        matcher = getattr(runtime, method, None)
        if callable(matcher):
            effects = self._call_effects(execution, snapshot, call.tool_name)
            return tuple(matcher(call.tool_name, effects))
        return tuple(hook for hook in hooks if call.tool_name in hook[1] or "*" in hook[1])

    def gate_denial(
        self,
        execution: _Execution,
        snapshot: GovernanceSnapshot,
        call: ToolCall,
        *,
        readonly: bool,
        abort_signal: ProviderAbortSignal | None = None,
    ) -> str | None:
        """Deny-only gate pass (post-approval resume): a rewrite attempt denies."""
        return self.gate_decision(execution, snapshot, call, readonly=readonly, abort_signal=abort_signal, allow_rewrite=False).denial

    def gate_decision(
        self,
        execution: _Execution,
        snapshot: GovernanceSnapshot,
        call: ToolCall,
        *,
        readonly: bool,
        allow_rewrite: bool,
        abort_signal: ProviderAbortSignal | None = None,
    ) -> GateOutcome:
        """Ask every pre-tool gate, chaining rewrites. Fail-closed: any gate error denies.

        Only mutating gates may rewrite, and only when ``allow_rewrite`` holds. The
        caller re-governs the returned effective call before executing it.
        """
        gates = self._matched_tool_hooks(execution, snapshot, call, kind="pre")
        effective_abort = self._hook_abort_signal(execution.session.session_id, explicit=abort_signal)
        current = call
        rewrites: list[RewriteStep] = []
        for owner, _match, mutating in gates:
            if mutating and readonly:
                # A mutating gate is not asked under a restrictive stance. Record the skip
                # durably (best effort) because a denial cannot carry a non-denial note:
                # returning a skip string here would refuse the call and change semantics.
                try:
                    self._host.commit_hook_events(
                        execution,
                        (
                            EventDraft(
                                EventType.HOOK_SKIPPED,
                                "core",
                                "core",
                                {
                                    "kind": "pre_tool",
                                    "owner": owner,
                                    "reason": "read_only",
                                    "tool_name": call.tool_name,
                                    "tool_call_id": call.tool_call_id,
                                    "logical_turn": execution.cursor.logical_turn,
                                },
                            ),
                        ),
                    )
                except Exception:
                    # Visibility is best effort; the gate outcome (allow) is unchanged.
                    pass
                continue
            try:
                decision = snapshot.plugin_runtime.pre_tool(
                    owner,
                    session_id=execution.session.session_id,
                    run_id=execution.run_id,
                    tool_name=current.tool_name,
                    tool_call_id=current.tool_call_id,
                    arguments=current.arguments,
                    readonly=readonly,
                    logical_turn=execution.cursor.logical_turn,
                    abort_signal=effective_abort,
                )
            except Exception as exc:
                return GateOutcome(f"pre-tool gate {owner} failed: {type(exc).__name__}: {exc}", call)
            if decision is None:
                continue
            if isinstance(decision, ToolRewrite):
                if not mutating:
                    return GateOutcome(
                        f"pre-tool gate {owner} attempted to rewrite arguments but is not a mutating gate",
                        call,
                    )
                rewritten = own_json_object(decision.arguments)
                if rewritten == current.arguments:
                    continue  # Idempotent re-derivation (e.g. post-approval re-ask): no-op.
                if not allow_rewrite:
                    return GateOutcome(
                        f"pre-tool gate {owner} attempted to rewrite the call after it was pinned",
                        call,
                    )
                current = replace(current, arguments=rewritten)
                rewrites.append(RewriteStep(owner=owner, arguments=rewritten))
                continue
            return GateOutcome(f"pre-tool gate {owner} denied the call: {decision}", call)
        return GateOutcome(None, current, tuple(rewrites))

    @staticmethod
    def _replacement_rejection(produced_bounds: OutputBounds, replacement: ToolOutput) -> str | None:
        """Why a replacement must not apply: bounds are the one audit fact it controls."""
        if replacement.bounds != produced_bounds:
            return "output bounds differ from the produced result"
        return None

    def post_tool_hooks(
        self,
        execution: _Execution,
        snapshot: GovernanceSnapshot,
        call: ToolCall,
        result: ToolResult,
        *,
        abort_signal: ProviderAbortSignal | None = None,
    ) -> ToolResult:
        """Run declared post-tool hooks inside this invocation, before its result is durable.

        Only a successful result is offered. Hooks chain in registration order, each
        observing the current output; failures and rejected replacements become visible
        notes and the produced output stands. Applied replacements clip coverage
        (a visibility claim a replacement may have falsified).
        """
        if isinstance(result, ToolFailure):
            return result
        candidates = self._matched_tool_hooks(execution, snapshot, call, kind="post")
        if not candidates:
            return result
        restricted = self.session_read_only(execution.session.session_id)
        effective_abort = self._hook_abort_signal(execution.session.session_id, explicit=abort_signal)
        notes: list[str] = []
        transforms: list[HookTransform] = []
        current_output: ToolOutput = result.output
        for owner, _match, mutating in candidates:
            if mutating and restricted:
                # A mutating hook cannot run under a restrictive stance: formatting writes files.
                notes.append(f"[hook {owner} skipped: read-only policy]")
                continue
            try:
                decision = snapshot.plugin_runtime.post_tool(
                    owner,
                    session_id=execution.session.session_id,
                    run_id=execution.run_id,
                    tool_name=call.tool_name,
                    tool_call_id=call.tool_call_id,
                    status="ok",
                    text=_hook_observation_text(current_output),
                    arguments=call.arguments,
                    readonly=restricted,
                    logical_turn=execution.cursor.logical_turn,
                    changes=result.changes,
                    output=current_output,
                    abort_signal=effective_abort,
                )
            except Exception as exc:
                notes.append(f"[hook {owner} failed: {type(exc).__name__}: {exc}]")
                continue
            if decision is None:
                continue
            if isinstance(decision, ToolOutputReplacement):
                rejection = self._replacement_rejection(result.output.bounds, decision.output)
                if rejection is not None:
                    notes.append(f"[hook {owner} replacement rejected: {rejection}]")
                    continue
                current_output = decision.output
                transforms.append(HookTransform(owner=owner))
                if decision.note:
                    notes.append(decision.note)
                continue
            notes.append(decision)
        if transforms:
            execution.hook_transforms = (*execution.hook_transforms, *transforms)
        if not notes and current_output is result.output and not transforms:
            return result
        if notes:
            current_output = _append_output_note(current_output, "\n\n".join(notes))
        updated = replace(result, output=current_output)
        if transforms:
            updated = replace(updated, coverage=tuple(replace(item, clipped=True) for item in result.coverage))
        return updated

    def lifecycle_events(
        self,
        execution: _Execution,
        snapshot: GovernanceSnapshot,
        kind: Literal["session_start", "session_end"],
        *,
        status: Literal["completed", "failed", "interrupted", ""] = "",
        error: str | None = None,
        abort_signal: ProviderAbortSignal | None = None,
    ) -> tuple[EventDraft, ...]:
        """Notify declared lifecycle hooks and make each outcome durable.

        A hook's note or failure never changes the run's decision. Every invocation
        appends one ``core.hook_invoked`` event (bounded) carrying the note, the failure,
        or ``silent``; an owner/kind already recorded for this run is never asked again.
        ``session_start`` events are committed immediately because no terminal commit
        may ever follow. ``session_end`` events are returned for the caller's terminal
        commit so the end record and the run's terminal fact are one atomic append.
        """
        hooks = [owner for owner, hook_kind in snapshot.plugin_runtime.lifecycle_hooks if hook_kind == kind]
        effective_abort = self._hook_abort_signal(
            execution.session.session_id,
            include_session_abort=(kind == "session_start"),
            explicit=abort_signal,
        )
        drafts: list[EventDraft] = []
        for owner in hooks:
            if _lifecycle_hook_recorded(execution, kind, owner):
                continue
            try:
                note = snapshot.plugin_runtime.run_lifecycle(
                    owner,
                    kind,
                    session_id=execution.session.session_id,
                    run_id=execution.run_id,
                    logical_turn=execution.cursor.logical_turn,
                    status=status,
                    error=error,
                    abort_signal=effective_abort,
                )
            except Exception as exc:
                drafts.append(
                    _hook_event(
                        execution,
                        kind,
                        owner,
                        outcome="failed",
                        failure=f"{type(exc).__name__}: {exc}",
                        status=status,
                    )
                )
                continue
            drafts.append(
                _hook_event(
                    execution,
                    kind,
                    owner,
                    outcome="noted" if note else "silent",
                    note=note or "",
                    status=status,
                )
            )
        if kind == "session_start":
            if drafts:
                self._host.commit_hook_events(execution, tuple(drafts))
            return ()
        return tuple(drafts)
