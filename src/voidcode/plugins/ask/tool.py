"""The bundled model-facing structured user ask tool."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Annotated, ClassVar, Literal

from pydantic import Field, TypeAdapter, model_validator

from voidcode.sdk._ask_models import (
    AskContextBlock,
    AskContextKind,
    AskMultiSelect,
    AskQuestion,
    AskRequestDraft,
)
from voidcode.sdk.arguments import Arguments
from voidcode.sdk.invocation import ToolContext
from voidcode.sdk.services import ArtifactReference, PluginServices
from voidcode.sdk.tools import PydanticTool, ToolDefinition, ToolEffect, ToolResult
from voidcode.sdk.views import ChoiceOption, FormField, FormFieldType


class _AskChoice(Arguments):
    id: str = Field(description="Stable option identifier returned in answers.")
    label: str = Field(description="Human-readable label shown to the user.")
    recommended: bool = Field(
        default=False,
        description="Mark at most one option per question as the recommended preselected choice.",
    )


def _single_recommended(options: list[_AskChoice] | None) -> None:
    if options is not None and sum(option.recommended for option in options) > 1:
        raise ValueError("at most one option per question may be recommended")


class _AskFieldQuestion(Arguments):
    kind: Literal["field"]
    name: str = Field(description="Unique answer key returned under answers.")
    label: str = Field(description="Question prompt shown to the user.")
    field_type: FormFieldType = Field(default="text", description="Input kind: text, integer, boolean, or select.")
    required: bool = Field(default=True, description="Whether the user must provide an answer.")
    options: list[_AskChoice] | None = Field(default=None, description="Choices for a single-select question.")

    @model_validator(mode="after")
    def _check_recommended(self) -> _AskFieldQuestion:
        _single_recommended(self.options)
        return self


class _AskMultiSelect(Arguments):
    kind: Literal["multi"]
    name: str = Field(description="Unique answer key returned under answers.")
    label: str = Field(description="Question prompt shown to the user.")
    options: list[_AskChoice] = Field(description="Selectable choices (at least one).")
    required: bool = Field(default=True, description="Whether the user must submit this question.")
    min_selections: int = Field(default=0, description="Minimum number of selected option ids.")
    max_selections: int | None = Field(default=None, description="Optional maximum number of selected option ids.")
    context: str | None = Field(default=None, description="Optional short helper text displayed under the question.")

    @model_validator(mode="after")
    def _check_recommended(self) -> _AskMultiSelect:
        _single_recommended(self.options)
        return self


_AskQuestionArgs = Annotated[_AskFieldQuestion | _AskMultiSelect, Field(discriminator="kind")]


class _AskContext(Arguments):
    view_type: AskContextKind = Field(description="Declarative view kind rendered above the questions.")
    data: dict[str, object] = Field(description="Payload matching the selected view_type.")


class _AskMedia(Arguments):
    sha256: str = Field(description="SHA-256 hex digest of an existing session artifact.")
    bytes: int = Field(description="Exact byte length of the stored artifact.")
    media_type: str = Field(description="Exact MIME type of the stored artifact.")


class _AskArguments(Arguments):
    title: str = Field(description="Short heading summarizing why user input is needed.")
    questions: list[_AskQuestionArgs] = Field(description="One or more structured questions to present together.")
    context: list[_AskContext] = Field(default_factory=list, description="Optional declarative context blocks shown before the form.")
    media: list[_AskMedia] = Field(default_factory=list, description="Optional stored artifact media references to attach.")
    timeout_ms: int | None = Field(default=None, description="Optional timeout in milliseconds before the ask expires.")


_ASK_INPUT_SCHEMA: Mapping[str, object] = {"type": "object", **TypeAdapter(_AskArguments).json_schema()}
_ASK_OUTPUT_SCHEMA: Mapping[str, object] = {
    "type": "object",
    "properties": {
        "answers": {"type": "object"},
        "status": {"type": "string", "const": "answered"},
    },
    "required": ["answers", "status"],
    "additionalProperties": False,
}


def _choice(option: _AskChoice) -> ChoiceOption:
    return ChoiceOption(id=option.id, label=option.label, recommended=option.recommended)


def _question(question: _AskFieldQuestion | _AskMultiSelect) -> AskQuestion:
    if isinstance(question, _AskFieldQuestion):
        options = None if question.options is None else tuple(_choice(option) for option in question.options)
        return FormField(
            name=question.name,
            label=question.label,
            field_type=question.field_type,
            required=question.required,
            options=options,
        )
    return AskMultiSelect(
        name=question.name,
        label=question.label,
        options=tuple(_choice(option) for option in question.options),
        required=question.required,
        min_selections=question.min_selections,
        max_selections=question.max_selections,
        context=question.context,
    )


class AskTool(PydanticTool[_AskArguments]):
    """Open one durable, typed user ask and let Core resume this tool on settlement."""

    args_model = _AskArguments

    definition: ClassVar[ToolDefinition] = ToolDefinition(
        name="ask",
        description=(
            "Ask the user for missing information or preferences using one structured form. "
            "Do not use this to request tool approval or confirmation; Core handles those separately."
        ),
        input_schema=_ASK_INPUT_SCHEMA,
        output_schema=_ASK_OUTPUT_SCHEMA,
        effects=frozenset({ToolEffect.SESSION}),
        replay_policy="never",
    )

    def invoke_args(self, args: _AskArguments, *, context: ToolContext, services: PluginServices) -> ToolResult:
        context.require_session_id()
        questions = tuple(_question(question) for question in args.questions)
        context_blocks = tuple(AskContextBlock(view_type=block.view_type, data=block.data) for block in args.context)
        media = tuple(ArtifactReference(sha256=item.sha256, bytes=item.bytes, media_type=item.media_type) for item in args.media)
        draft = AskRequestDraft(
            title=args.title,
            questions=questions,
            context=context_blocks,
            media=media,
            timeout_ms=args.timeout_ms,
        )
        for reference in draft.media:
            page = services.read_artifact(reference.sha256, offset=0, limit=1)
            if page.artifact != reference:
                raise ValueError("ask media metadata does not match the stored artifact")
        services.suspend_for_ask(draft)


__all__ = ["AskTool"]
