"""Convert provider messages to the Google GenAI contents format."""

from __future__ import annotations

from google.genai import types

from voidcode.sdk.json_values import json_wire_object
from voidcode.sdk.provider import ProviderExecutionError, ProviderMessage, ProviderTurnRequest

from ._wire_common import tool_name_maps
from .model_catalog import static_catalog_metadata


def tool_response(message: ProviderMessage) -> dict[str, object]:
    # A failed tool reports its error as the response body; the flag travels
    # with it so the model can tell a failure apart from a plain result.
    response: dict[str, object] = {"content": message.content or ""}
    if message.is_error:
        response["is_error"] = True
    return response


def google_contents(request: ProviderTurnRequest, *, default_provider_name: str) -> tuple[str | None, list[dict[str, object]]]:
    provider_name = request.provider_name or default_provider_name
    model_name = request.model_name or "unknown"
    if any(bool(m.images) for m in request.messages):
        metadata = static_catalog_metadata(provider_name, request.model_name or "")
        if metadata is not None and (
            metadata.supports_vision is False or (metadata.modalities_input is not None and "image" not in metadata.modalities_input)
        ):
            raise ProviderExecutionError(
                kind="unsupported_feature",
                provider_name=provider_name,
                model_name=model_name,
                message=f"model '{model_name}' does not support image input",
                retryable=False,
            )
    original_to_provider, _ = tool_name_maps(request)
    system: list[str] = []
    contents: list[dict[str, object]] = []
    wire_ids: dict[str, str | None] = {}
    messages = request.messages
    index = 0
    while index < len(messages):
        message = messages[index]
        if message.role == "system":
            if message.cache_scope == "dynamic":
                if message.content:
                    contents.append({"role": "user", "parts": [{"text": message.content}]})
            elif message.content:
                system.append(message.content)
            index += 1
            continue
        if message.role == "assistant":
            wire_ids.clear()
            replay = json_wire_object(message.metadata).get("google_parts")
            if replay is not None:
                if not isinstance(replay, list):
                    raise ValueError("Google replay parts must be an array")
                replayed_parts = [types.Part.model_validate(part) for part in replay]
                original_calls = [part.function_call for part in replayed_parts if part.function_call is not None]
                for runtime_call, original_call in zip(message.tool_calls, original_calls, strict=True):
                    if runtime_call.tool_call_id is not None:
                        wire_ids[runtime_call.tool_call_id] = original_call.id
                contents.append({"role": "model", "parts": replayed_parts})
                index += 1
                continue
        if message.role == "assistant" and message.tool_calls:
            parts: list[dict[str, object]] = []
            if message.content:
                parts.append({"text": message.content})
            for call in message.tool_calls:
                parts.append(
                    {
                        "function_call": {
                            "id": call.tool_call_id,
                            "name": original_to_provider.get(call.tool_name, call.tool_name),
                            "args": json_wire_object(call.arguments or {}),
                        }
                    }
                )
            contents.append({"role": "model", "parts": parts})
            index += 1
            continue
        if message.role == "tool":
            # One user turn per consecutive batch: Gemini pairs each
            # ``function_response`` with the ``function_call`` it answers,
            # and a batch is exactly the tool messages the model's own
            # assistant turn called. Reasoning is never replayed here.
            parts = []
            while index < len(messages) and messages[index].role == "tool":
                following = messages[index]
                parts.append(
                    {
                        "function_response": {
                            "id": wire_ids.get(following.tool_call_id or "", following.tool_call_id),
                            "name": original_to_provider.get(following.tool_name, following.tool_name)
                            if following.tool_name
                            else following.tool_name,
                            "response": tool_response(following),
                        }
                    }
                )
                if following.images:
                    for img in following.images:
                        parts.append({"inline_data": {"mime_type": img.media_type, "data": img.data}})
                index += 1
            contents.append({"role": "user", "parts": parts})
            continue
        role = "model" if message.role == "assistant" else "user"
        parts: list[dict[str, object]] = [{"text": message.content}] if message.content else []
        if message.images:
            for img in message.images:
                parts.append({"inline_data": {"mime_type": img.media_type, "data": img.data}})
        if parts:
            contents.append({"role": role, "parts": parts})
        index += 1
    return ("\n\n".join(system) if system else None), contents


__all__ = ["google_contents", "tool_response"]
