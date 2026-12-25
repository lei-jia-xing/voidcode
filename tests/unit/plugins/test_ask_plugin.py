"""Contract tests for the bundled structured ask tool."""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
from typing import NoReturn, cast

import pytest
from jsonschema import Draft202012Validator, ValidationError

from voidcode.plugins.ask import ask_tool, create_plugin
from voidcode.plugins.ask.tool import _AskArguments
from voidcode.sdk._ask_models import (
    AskContextBlock,
    AskMultiSelect,
    AskRequestDraft,
)
from voidcode.sdk._ask_validation import (
    AskResultBody,
    SuspendAsk,
)
from voidcode.sdk.invocation import ToolContext
from voidcode.sdk.json_values import json_wire_object
from voidcode.sdk.services import ArtifactPage, ArtifactReference, PluginServices
from voidcode.sdk.tools import ToolCall, ToolEffect, ToolFailure
from voidcode.sdk.views import ChoiceOption, FormField


class _AskServices:
    def __init__(self, artifact: ArtifactReference) -> None:
        self.artifact = artifact
        self.operations: list[str] = []

    def read_artifact(self, sha256: str, *, offset: int = 0, limit: int = 65536) -> ArtifactPage:
        self.operations.append("read_artifact")
        assert sha256 == self.artifact.sha256
        assert offset == 0 and limit == 1
        return ArtifactPage(artifact=self.artifact, offset=offset, data=b"x", eof=True)

    def suspend_for_ask(self, draft: AskRequestDraft, *, idempotency_key: str | None = None) -> NoReturn:
        self.operations.append("suspend_for_ask")
        raise SuspendAsk(draft, idempotency_key=idempotency_key)


class _MissingArtifactServices(_AskServices):
    def read_artifact(self, sha256: str, *, offset: int = 0, limit: int = 65536) -> ArtifactPage:
        self.operations.append("read_artifact")
        raise FileNotFoundError(sha256)


def _context(workspace: Path) -> ToolContext:
    return ToolContext(
        workspace=workspace,
        session_id="session-1",
        run_id="run-1",
        invocation_id="invoke-1",
        revision_id="rev-1",
        actor="model",
    )


def _call(arguments: Mapping[str, object]) -> ToolCall:
    return ToolCall(tool_name="ask", arguments=arguments, tool_call_id="ask-call")


def _arguments(artifact: ArtifactReference) -> dict[str, object]:
    return {
        "title": "Choose a direction",
        "questions": [
            {
                "kind": "field",
                "name": "count",
                "label": "How many?",
                "field_type": "integer",
                "required": False,
            },
            {
                "kind": "multi",
                "name": "features",
                "label": "Which features?",
                "options": [{"id": "fast", "label": "Fast"}, {"id": "safe", "label": "Safe"}],
                "required": True,
                "min_selections": 1,
                "max_selections": 2,
                "context": "Choose all that apply.",
            },
        ],
        "context": [{"view_type": "notice", "data": {"message": "Current options are limited."}}],
        "media": [artifact.as_payload()],
        "timeout_ms": 120_000,
    }


def test_create_plugin_registers_typed_session_tool_and_answer_schema() -> None:
    plugin = create_plugin()
    assert len(plugin.tools) == 1
    tool = plugin.tools[0]
    assert tool is ask_tool
    assert tool.definition.effects == frozenset({ToolEffect.SESSION})
    assert tool.definition.effective_replay_policy == "never"
    assert tool.definition.deferred is True
    assert json_wire_object(tool.definition.input_schema) == _AskArguments.model_json_schema()
    Draft202012Validator.check_schema(json_wire_object(tool.definition.input_schema))

    output_schema = tool.definition.output_schema
    assert output_schema is not None
    validator = Draft202012Validator(json_wire_object(output_schema))
    validator.validate(AskResultBody(answers={"count": 2}).as_payload())
    with pytest.raises(ValidationError):
        validator.validate({"answers": {}, "status": "cancelled"})


def test_ask_tool_preserves_full_draft_and_checks_media_before_suspending(tmp_path: Path) -> None:
    artifact = ArtifactReference(sha256="a" * 64, bytes=1, media_type="image/png")
    services = _AskServices(artifact)
    tool = ask_tool

    with pytest.raises(SuspendAsk) as suspended:
        tool.invoke(_call(_arguments(artifact)), context=_context(tmp_path), services=cast(PluginServices, services))

    expected = AskRequestDraft(
        title="Choose a direction",
        questions=(
            FormField(name="count", label="How many?", field_type="integer", required=False),
            AskMultiSelect(
                name="features",
                label="Which features?",
                options=(ChoiceOption(id="fast", label="Fast"), ChoiceOption(id="safe", label="Safe")),
                required=True,
                min_selections=1,
                max_selections=2,
                context="Choose all that apply.",
            ),
        ),
        context=(AskContextBlock(view_type="notice", data={"message": "Current options are limited."}),),
        media=(artifact,),
        timeout_ms=120_000,
    )
    assert suspended.value.draft == expected
    assert services.operations == ["read_artifact", "suspend_for_ask"]


def test_ask_tool_rejects_malformed_args_before_media_read_or_suspend(tmp_path: Path) -> None:
    artifact = ArtifactReference(sha256="b" * 64, bytes=1, media_type="image/png")
    services = _AskServices(artifact)
    invalid = {**_arguments(artifact), "unexpected": True}

    result = ask_tool.invoke(_call(invalid), context=_context(tmp_path), services=cast(PluginServices, services))

    assert isinstance(result, ToolFailure)
    assert services.operations == []


def test_ask_tool_maps_recommended_option_into_draft(tmp_path: Path) -> None:
    artifact = ArtifactReference(sha256="a" * 64, bytes=1, media_type="image/png")
    services = _AskServices(artifact)
    arguments = {
        "title": "T",
        "questions": [
            {
                "kind": "multi",
                "name": "features",
                "label": "Which features?",
                "options": [{"id": "fast", "label": "Fast"}, {"id": "safe", "label": "Safe", "recommended": True}],
            }
        ],
    }

    with pytest.raises(SuspendAsk) as suspended:
        ask_tool.invoke(_call(arguments), context=_context(tmp_path), services=cast(PluginServices, services))

    multi = suspended.value.draft.questions[0]
    assert isinstance(multi, AskMultiSelect)
    assert [option.recommended for option in multi.options] == [False, True]


def test_ask_tool_rejects_two_recommended_options(tmp_path: Path) -> None:
    services = _AskServices(ArtifactReference(sha256="a" * 64, bytes=1, media_type="image/png"))
    arguments = {
        "title": "T",
        "questions": [
            {
                "kind": "multi",
                "name": "features",
                "label": "Which features?",
                "options": [
                    {"id": "fast", "label": "Fast", "recommended": True},
                    {"id": "safe", "label": "Safe", "recommended": True},
                ],
            }
        ],
    }

    result = ask_tool.invoke(_call(arguments), context=_context(tmp_path), services=cast(PluginServices, services))

    assert isinstance(result, ToolFailure)
    assert "recommended" in (result.error or "")
    assert services.operations == []


def test_missing_ask_media_stops_before_suspension(tmp_path: Path) -> None:
    artifact = ArtifactReference(sha256="c" * 64, bytes=1, media_type="image/png")
    services = _MissingArtifactServices(artifact)

    with pytest.raises(FileNotFoundError):
        ask_tool.invoke(_call(_arguments(artifact)), context=_context(tmp_path), services=cast(PluginServices, services))

    assert services.operations == ["read_artifact"]
