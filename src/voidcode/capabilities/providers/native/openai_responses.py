"""Request serialization and response parsing for OpenAI's Responses API."""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from dataclasses import replace
from typing import TypeGuard

from voidcode.sdk.json_values import json_wire_object
from voidcode.sdk.provider import (
    ImageAttachment,
    ProviderDoneReason,
    ProviderExecutionError,
    ProviderMessage,
    ProviderTokenUsage,
    ProviderTurnRequest,
    ProviderTurnResult,
)
from voidcode.sdk.tools import ToolCall

from ._schema import (
    adapt_schema_for_strict,
    normalize_schema_for_moonshot,
    normalize_schema_for_openai_responses_checked,
)
from ._wire_common import (
    TransportError,
    build_usage,
    parse_tool_arguments,
    resolve_extra_request_headers,
    response_metadata,
    tool_name_maps,
    usage_int,
)
from .model_catalog import static_catalog_metadata
from .openai_wire import extract_cache_write_tokens, extract_usage_cost_usd, session_id
from .reasoning_effort import clamp_effort_to_supported, normalize_reasoning_effort
from .thinking_rules import is_kimi_family_model

_RESPONSE_STATE_KEY = "openai_responses"


def _mapping_items(value: object) -> TypeGuard[Sequence[Mapping[str, object]]]:
    return isinstance(value, (list, tuple)) and all(isinstance(item, Mapping) for item in value)


def _malformed_response(message: str, *, provider_name: str, model_name: str, reason: str) -> ProviderExecutionError:
    return ProviderExecutionError(
        kind="provider_error",
        provider_name=provider_name,
        model_name=model_name,
        message=message,
        retryable=False,
        details={"source": "api", "reason": reason},
    )


def decode_responses_payload(value: object) -> dict[str, object]:
    """Decode the SDK model without adding unset defaults to authentic output items."""
    if isinstance(value, Mapping):
        return dict(value)
    model_dump = getattr(value, "model_dump", None)
    if callable(model_dump):
        dumped = model_dump(mode="json", exclude_unset=True)
        if isinstance(dumped, Mapping):
            return dict(dumped)
    raise ValueError("provider response must be a mapping")


def _stored_output_items(message: ProviderMessage, *, provider_name: str, model_name: str) -> list[Mapping[str, object]] | None:
    if _RESPONSE_STATE_KEY not in message.metadata:
        return None
    state = message.metadata[_RESPONSE_STATE_KEY]
    if not isinstance(state, Mapping):
        raise _malformed_response(
            "stored OpenAI Responses state was malformed", provider_name=provider_name, model_name=model_name, reason="malformed_response_state"
        )
    if "output" not in state:
        return None
    output = state["output"]
    if not _mapping_items(output):
        raise _malformed_response(
            "stored OpenAI Responses output items were malformed",
            provider_name=provider_name,
            model_name=model_name,
            reason="malformed_response_state",
        )
    return [json_wire_object(item) for item in output]


def _previous_response(request: ProviderTurnRequest) -> tuple[int, str] | None:
    for index in range(len(request.messages) - 1, -1, -1):
        message = request.messages[index]
        if message.role != "assistant":
            continue
        state = message.metadata.get(_RESPONSE_STATE_KEY)
        if not isinstance(state, Mapping):
            continue
        if state.get("stored") is False:
            continue
        response_id = state.get("id")
        if isinstance(response_id, str) and response_id:
            return index, response_id
    return None


def _image_url(image: ImageAttachment) -> str:
    return f"data:{image.media_type};base64,{image.data}"


def _user_image_message(message: ProviderMessage, *, emitted: set[tuple[str, str]]) -> dict[str, object]:
    content: list[dict[str, object]] = [{"type": "input_text", "text": message.content or ""}]
    for image in message.images:
        identity = (image.media_type, image.data)
        emitted.add(identity)
        content.append({"type": "input_image", "image_url": _image_url(image)})
    return {"role": "user", "content": content}


def _tool_image_feedback(message: ProviderMessage, *, emitted: set[tuple[str, str]]) -> dict[str, object] | None:
    images: list[ImageAttachment] = []
    for image in message.images:
        identity = (image.media_type, image.data)
        if identity not in emitted:
            emitted.add(identity)
            images.append(image)
    if not images:
        return None
    label = (
        f"[Tool output images for tool call {message.tool_call_id or 'unknown'} ({message.tool_name or 'unknown'}); these images are tool results]"
    )
    content: list[dict[str, object]] = [{"type": "input_text", "text": label}]
    content.extend({"type": "input_image", "image_url": _image_url(image)} for image in images)
    return {"role": "user", "content": content}


def build_responses_input(
    request: ProviderTurnRequest,
    *,
    provider_name: str,
    model_name: str,
    use_previous_response_id: bool = True,
) -> tuple[list[Mapping[str, object]], str | None, str | None]:
    """Build Responses input, a repeated instruction string, and an optional state anchor."""
    original_to_provider, _ = tool_name_maps(request)
    previous = _previous_response(request) if use_previous_response_id else None
    start_index, previous_response_id = (previous[0] + 1, previous[1]) if previous is not None else (0, None)
    instructions = "\n\n".join(
        message.content
        for message in request.messages
        if message.role == "system" and message.cache_scope != "dynamic" and message.content is not None
    )
    input_items: list[Mapping[str, object]] = []
    emitted_images: set[tuple[str, str]] = set()

    for message in request.messages[start_index:]:
        if message.role == "system":
            if message.cache_scope == "dynamic" and message.content:
                input_items.append({"role": "developer", "content": message.content})
            continue
        if message.role == "user":
            if message.images:
                input_items.append(_user_image_message(message, emitted=emitted_images))
            else:
                input_items.append({"role": "user", "content": message.content or ""})
            continue
        if message.role == "assistant":
            stored_items = _stored_output_items(message, provider_name=provider_name, model_name=model_name)
            if stored_items is not None:
                input_items.extend(stored_items)
                continue
            if message.content is not None:
                input_items.append({"role": "assistant", "content": message.content})
            for call in message.tool_calls:
                input_items.append(
                    {
                        "type": "function_call",
                        "call_id": call.tool_call_id,
                        "name": original_to_provider.get(call.tool_name, call.tool_name),
                        "arguments": json.dumps(json_wire_object(call.arguments), ensure_ascii=False, sort_keys=True),
                    }
                )
            continue

        if message.tool_call_id is None:
            raise _malformed_response(
                "tool result was missing its OpenAI Responses call id",
                provider_name=provider_name,
                model_name=model_name,
                reason="malformed_tool_result",
            )
        input_items.append({"type": "function_call_output", "call_id": message.tool_call_id, "output": message.content or ""})
        image_feedback = _tool_image_feedback(message, emitted=emitted_images)
        if image_feedback is not None:
            input_items.append(image_feedback)

    return input_items, instructions or None, previous_response_id


def _reasoning_parameters(request: ProviderTurnRequest, *, model_name: str) -> tuple[dict[str, object] | None, bool]:
    metadata = static_catalog_metadata("openai", model_name)
    if metadata is not None and metadata.supports_reasoning is False:
        return None, False
    effort = normalize_reasoning_effort(request.reasoning_effort)
    if isinstance(effort, int):
        if effort != 0:
            raise ProviderExecutionError(
                kind="unsupported_feature",
                provider_name=request.provider_name or "openai",
                model_name=model_name,
                message="The OpenAI Responses API accepts reasoning effort levels, not numeric token budgets",
                retryable=False,
                details={"source": "payload", "reason": "unsupported_reasoning_budget"},
            )
        effort = "off"
    if effort == "off":
        return {"effort": "none"}, False
    reasoning: dict[str, object] = {"summary": "auto"}
    if effort is not None:
        supported = metadata.supported_effort_levels if metadata is not None else None
        reasoning["effort"] = clamp_effort_to_supported(effort, supported)
    return reasoning, True


def build_responses_payload(
    request: ProviderTurnRequest,
    *,
    provider_name: str,
    model_name: str,
    extra_request_headers: Mapping[str, str],
    stream: bool,
    store: bool = True,
) -> dict[str, object]:
    metadata = static_catalog_metadata(provider_name, model_name)
    if (
        any(message.images for message in request.messages)
        and metadata is not None
        and (metadata.supports_vision is False or (metadata.modalities_input is not None and "image" not in metadata.modalities_input))
    ):
        raise ProviderExecutionError(
            kind="unsupported_feature",
            provider_name=provider_name,
            model_name=model_name,
            message=f"model '{model_name}' does not support image input",
            retryable=False,
        )

    input_items, instructions, previous_response_id = build_responses_input(
        request,
        provider_name=provider_name,
        model_name=model_name,
        use_previous_response_id=store,
    )
    payload: dict[str, object] = {
        "model": model_name,
        "input": input_items,
        "stream": stream,
        "store": store,
    }
    if instructions is not None:
        payload["instructions"] = instructions
    if previous_response_id is not None:
        payload["previous_response_id"] = previous_response_id
    sid = session_id(request)
    if provider_name == "openai" and sid:
        payload["prompt_cache_key"] = sid
    if request.available_tools and (metadata is None or metadata.supports_tools is not False):
        original_to_provider, _ = tool_name_maps(request)
        is_moonshot = provider_name == "moonshot" or (bool(model_name) and is_kimi_family_model(model_name))
        allow_strict = provider_name == "openai" and metadata is not None and not is_moonshot
        tools: list[dict[str, object]] = []
        for tool in request.available_tools:
            # Top-level union/allOf schemas cannot safely use strict mode: strict
            # requires emitting null for every unused branch field, which breaks
            # extra="forbid" discriminated unions.
            sanitized, top_level_flattened = normalize_schema_for_openai_responses_checked(tool.input_schema)
            if is_moonshot:
                schema = normalize_schema_for_moonshot(sanitized)
                strict_emitted = False
            elif allow_strict and not top_level_flattened:
                schema, strict_emitted = adapt_schema_for_strict(sanitized, strict=True)
            else:
                schema = sanitized
                strict_emitted = False
            entry: dict[str, object] = {
                "type": "function",
                "name": original_to_provider.get(tool.name, tool.name),
                "description": tool.description,
                "parameters": schema,
            }
            if strict_emitted:
                entry["strict"] = True
            tools.append(entry)
        payload["tools"] = tools
    reasoning, preserve_reasoning = _reasoning_parameters(request, model_name=model_name)
    if reasoning is not None:
        payload["reasoning"] = reasoning
    if preserve_reasoning:
        payload["include"] = ["reasoning.encrypted_content"]
    max_output_tokens = request.max_output_tokens if request.max_output_tokens is not None else request.metadata.get("max_output_tokens")
    if isinstance(max_output_tokens, int) and not isinstance(max_output_tokens, bool) and max_output_tokens > 0:
        payload["max_output_tokens"] = max_output_tokens
    extra_headers = resolve_extra_request_headers(extra_request_headers, session_id(request))
    if extra_headers:
        payload["extra_headers"] = extra_headers
    return payload


def _parse_response_tool_calls(
    output_items: Sequence[Mapping[str, object]],
    request: ProviderTurnRequest,
    *,
    provider_name: str,
    model_name: str,
) -> tuple[ToolCall, ...]:
    reverse = tool_name_maps(request)[1]
    calls: list[ToolCall] = []
    for item in output_items:
        if item.get("type") != "function_call":
            continue
        name = item.get("name")
        call_id = item.get("call_id")
        if not isinstance(name, str) or not name or not isinstance(call_id, str) or not call_id:
            raise _malformed_response(
                "provider returned a malformed function call",
                provider_name=provider_name,
                model_name=model_name,
                reason="malformed_tool_call",
            )
        try:
            arguments = parse_tool_arguments(item.get("arguments"))
        except (TypeError, ValueError) as exc:
            raise _malformed_response(
                "provider returned malformed function call arguments",
                provider_name=provider_name,
                model_name=model_name,
                reason="malformed_tool_call_arguments",
            ) from exc
        calls.append(ToolCall(tool_name=reverse.get(name, name), arguments=arguments, tool_call_id=call_id))
    return tuple(calls)


def responses_usage(payload: Mapping[str, object]) -> ProviderTokenUsage | None:
    raw = payload.get("usage")
    if not isinstance(raw, Mapping):
        return None
    input_tokens = usage_int(raw.get("input_tokens"))
    output_tokens = usage_int(raw.get("output_tokens"))
    details = raw.get("input_tokens_details")
    cache_read = usage_int(details.get("cached_tokens")) if isinstance(details, Mapping) else None
    cache_write = extract_cache_write_tokens(details, raw)
    uncached = input_tokens - cache_read if input_tokens is not None and cache_read is not None and cache_read <= input_tokens else None
    cost_usd = extract_usage_cost_usd(raw.get("cost"))
    usage = build_usage(
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        cache_read_tokens=cache_read,
        cache_write_tokens=cache_write,
        uncached_input_tokens=uncached,
    )
    if usage is None:
        return None if cost_usd is None else ProviderTokenUsage(cost_usd=cost_usd)
    return usage if cost_usd is None else replace(usage, cost_usd=cost_usd)


def _done_reason(payload: Mapping[str, object], *, has_tool_calls: bool) -> ProviderDoneReason:
    status = payload.get("status")
    if status == "completed":
        return "tool_calls" if has_tool_calls else "completed"
    if status == "cancelled" or status == "canceled":
        return "cancelled"
    if status == "incomplete":
        details = payload.get("incomplete_details")
        reason = details.get("reason") if isinstance(details, Mapping) else None
        if reason in {"max_output_tokens", "length"}:
            return "length"
        if reason == "content_filter":
            return "content_filter"
        if reason == "pause_turn":
            return "pause_turn"
    if status == "paused":
        return "pause_turn"
    return "unknown"


def _raise_response_error(payload: Mapping[str, object]) -> None:
    error = payload.get("error")
    if error is None and payload.get("type") != "error" and payload.get("status") != "failed":
        return
    detail: dict[str, object] = {"source": "api"}
    if isinstance(error, Mapping):
        detail.update(error)
    elif error is not None:
        detail["error"] = error
    if isinstance(payload.get("message"), str):
        detail["message"] = payload["message"]
    if isinstance(payload.get("status_code"), int):
        detail["status_code"] = payload["status_code"]
    raise TransportError(detail)


def parse_responses_response(
    payload: Mapping[str, object],
    request: ProviderTurnRequest,
    *,
    provider_name: str,
    model_name: str,
    stored: bool = True,
) -> ProviderTurnResult:
    _raise_response_error(payload)
    raw_output = payload.get("output")
    if not _mapping_items(raw_output):
        raise _malformed_response(
            "provider response contained malformed output items",
            provider_name=provider_name,
            model_name=model_name,
            reason="malformed_response",
        )
    output_items = raw_output
    tool_calls = _parse_response_tool_calls(output_items, request, provider_name=provider_name, model_name=model_name)
    output_text: list[str] = []
    reasoning_text: list[str] = []
    for item in output_items:
        if item.get("type") == "reasoning":
            summary = item.get("summary")
            if isinstance(summary, list):
                for part in summary:
                    if isinstance(part, Mapping) and part.get("type") == "summary_text" and isinstance(part.get("text"), str):
                        reasoning_text.append(part["text"])
        elif item.get("type") == "message":
            content = item.get("content")
            if isinstance(content, list):
                for part in content:
                    if not isinstance(part, Mapping):
                        continue
                    if part.get("type") == "output_text" and isinstance(part.get("text"), str):
                        output_text.append(part["text"])
                    elif part.get("type") == "refusal" and isinstance(part.get("refusal"), str):
                        output_text.append(part["refusal"])

    result_metadata = response_metadata(payload)
    response_state: dict[str, object] = {"output": output_items}
    response_id = payload.get("id")
    if isinstance(response_id, str) and response_id:
        response_state["id"] = response_id
    if not stored:
        response_state["stored"] = False
    result_metadata[_RESPONSE_STATE_KEY] = response_state
    status = payload.get("status")
    finish_reason_reported = status in {"completed", "incomplete", "cancelled", "canceled"}
    return ProviderTurnResult(
        tool_calls=tool_calls,
        output="".join(output_text),
        reasoning="".join(reasoning_text) or None,
        usage=responses_usage(payload),
        done_reason=_done_reason(payload, has_tool_calls=bool(tool_calls)),
        finish_reason_reported=finish_reason_reported,
        metadata=result_metadata,
    )


__all__ = [
    "build_responses_input",
    "build_responses_payload",
    "decode_responses_payload",
    "parse_responses_response",
    "responses_usage",
]
