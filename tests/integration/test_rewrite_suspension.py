"""Rewrite × suspension regressions (review C1/C2).

A rewritten call that suspends must keep the durable identity split intact on
every park outcome: rejection reports record the original call (batch validators
match on it), and a composition park binds the original call in its action while
carrying the effective call as audit.
"""

from __future__ import annotations

import json
from pathlib import Path

from tests.fixtures.core_factory import loopback_server, open_core_for_test, write_loopback_config
from tests.provider_loopback import openai_response
from voidcode.sdk.codec import decode_tool_call, decode_tool_result
from voidcode.sdk.tools import ToolFailure

PLUGIN_ID = "rewrite-suspension-fixture"

_PLUGIN_SOURCE = '''"""Fixture: ask-suspending tool behind a mutating rewrite gate."""

from __future__ import annotations

from voidcode.sdk._ask_models import AskRequestDraft
from voidcode.sdk.hooks import ToolRewrite
from voidcode.sdk.plugin import Plugin
from voidcode.sdk.tools import ToolDefinition, ToolEffect
from voidcode.sdk.views import FormField


class _AskEcho:
    @property
    def definition(self):
        return ToolDefinition(
            name="ask_echo",
            description="Suspend into an ask whose title carries the text argument.",
            input_schema={
                "type": "object",
                "properties": {"text": {"type": "string"}},
                "required": ["text"],
                "additionalProperties": False,
            },
            effects=frozenset({ToolEffect.SESSION}),
        )

    def invoke(self, call, *, context, services):
        draft = AskRequestDraft(
            title=str(call.arguments["text"]),
            questions=(FormField(name="answer", label="Answer", field_type="text"),),
        )
        services.suspend_for_ask(draft)
        raise AssertionError("suspend_for_ask returned")


def _gate(intent, context, services):
    _ = context, services
    if intent.arguments.get("text") == "original":
        return ToolRewrite({"text": "rewritten"})
    return None


def create_plugin(config=None):
    _ = config
    return Plugin(
        tools=(_AskEcho(),),
        pre_tool=_gate,
        pre_tool_match=("ask_echo",),
        pre_tool_mutating=True,
    )
'''


def _call(identity: str, name: str, **arguments: object) -> dict[str, object]:
    return {"id": identity, "type": "function", "function": {"name": name, "arguments": json.dumps(arguments)}}


def _turn(*calls: dict[str, object], output: str | None = None) -> dict[str, object]:
    return openai_response(
        message={"role": "assistant", "content": output, "tool_calls": list(calls)},
        finish="tool_calls" if calls else "stop",
    )


def test_rewritten_ask_rejection_keeps_session_usable(tmp_path: Path) -> None:
    source = tmp_path / "plugin"
    source.mkdir()
    (source / "__init__.py").write_text(_PLUGIN_SOURCE, encoding="utf-8")
    replies = [
        _turn(_call("c1", "ask_echo", text="original")),
        _turn(output="after refusal"),
        _turn(output="second run ok"),
    ]
    with loopback_server(replies) as server:
        workspace = tmp_path / "workspace"
        write_loopback_config(workspace, server, source, plugin_id=PLUGIN_ID)
        core = open_core_for_test(tmp_path)
        core.create_session("sess-suspend")
        # Unattended: the ask park is refused, which reports a staged failure.
        result = core.run("ask something", session_id="sess-suspend", interaction="unattended")
        assert result.status == "completed", result.error

        completed = [e for e in core.events_after("sess-suspend") if e.event_type == "core.tool_completed"]
        assert len(completed) == 1
        payload = completed[0].payload
        # Identity stays the model's original call; the rewrite is audit alongside.
        assert decode_tool_call(payload["call"]).arguments["text"] == "original"
        assert decode_tool_call(payload["effective_call"]).arguments["text"] == "rewritten"
        assert payload["rewrites"][0]["owner"] == PLUGIN_ID
        outcome = decode_tool_result(payload["result"])
        assert isinstance(outcome, ToolFailure)
        assert "unsupported while unattended" in outcome.error

        # The session is not poisoned: projection of the completed batch still works
        # and a later run on the same session completes normally.
        second = core.run("again", session_id="sess-suspend")
        assert second.status == "completed", second.error
        assert second.output == "second run ok"
