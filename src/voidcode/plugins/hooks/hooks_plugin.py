"""Hooks plugin: user-configured shell command hooks for tool gates and session lifecycle."""

from __future__ import annotations

import logging
from typing import Literal

from voidcode.sdk.hooks import RunLifecycle, ToolIntent, ToolOutcome
from voidcode.sdk.invocation import ToolContext
from voidcode.sdk.services import PluginServices

from .hook_config import RuntimeHooksConfig
from .hook_executor import HookExecutionOutcome, run_hooks

logger = logging.getLogger(__name__)

#: Bound on hook text handed back to the core.
MAX_NOTE_CHARACTERS = 2000
_TRUNCATION_SUFFIX = "[truncated]"


def _declared_texts(outcome: HookExecutionOutcome, *keys: Literal["diagnostic", "guidance"]) -> list[str]:
    """Every non-empty declared diagnostic/guidance string, in execution order."""
    texts: list[str] = []
    for event in outcome.events:
        for key in keys:
            value = event.guidance if key == "guidance" else event.diagnostic
            if value is not None and value.strip():
                texts.append(value)
    return texts


def _bounded(text: str, limit: int = MAX_NOTE_CHARACTERS) -> str:
    return text if len(text) <= limit else text[:limit] + _TRUNCATION_SUFFIX


def _cancel_reason(outcome: HookExecutionOutcome, *, default: str) -> str:
    if outcome.cancelled:
        event = outcome.events[-1]
        for candidate in (event.diagnostic, event.guidance):
            if candidate and candidate.strip():
                return candidate
    return default


def _note(outcome: HookExecutionOutcome, *, lifecycle: bool = False) -> str | None:
    if lifecycle:
        texts = _declared_texts(outcome, "guidance", "diagnostic")
    else:
        texts = _declared_texts(outcome, "guidance")
        if not texts and outcome.cancelled:
            texts = [_cancel_reason(outcome, default="")]
    text = "\n".join(texts)
    if outcome.error is None:
        return _bounded(text) or None
    # Reserve room for the failure even when an earlier command filled the note.
    room = MAX_NOTE_CHARACTERS - len(outcome.error) - 1
    if not text or room <= 0:
        return _bounded(outcome.error)
    return f"{_bounded(text, room)}\n{outcome.error}"


class ToolHooks:
    """The configured argv hook commands for the tool surfaces and the session lifecycle."""

    def __init__(self, config: RuntimeHooksConfig) -> None:
        self._config = config

    def pre_tool(self, intent: ToolIntent, context: ToolContext, _services: PluginServices) -> str | None:
        outcome = run_hooks(self._config, intent, context)
        if outcome.error is not None:
            return _bounded(outcome.error)
        if outcome.cancelled:
            reason = _cancel_reason(outcome, default="cancelled by pre-tool hook")
            return _bounded(f"tool '{intent.tool_name}' blocked: {reason}")
        return None

    def post_tool(self, outcome: ToolOutcome, context: ToolContext, _services: PluginServices) -> str | None:
        execution = run_hooks(self._config, outcome, context)
        if execution.error is not None:
            logger.warning("Post-tool hook failed for %s: %s", outcome.tool_name, execution.error)
        return _note(execution)

    def lifecycle(self, lifecycle: RunLifecycle, context: ToolContext, _services: PluginServices) -> str | None:
        """Run the start/end argv commands for their side effects and report what they said."""
        outcome = run_hooks(self._config, lifecycle, context)
        if outcome.error is not None:
            logger.warning("Lifecycle hook failed for %s: %s", lifecycle.phase, outcome.error)
        return _note(outcome, lifecycle=True)
