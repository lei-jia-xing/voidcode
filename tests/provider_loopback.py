from __future__ import annotations

import json
import threading
import time
from collections.abc import Callable, Generator, Mapping, Sequence
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Self, cast

from tests.fixtures.narrowing import as_mapping


class OpenAILoopbackServer(ThreadingHTTPServer):
    def __init__(self, replies: list[dict[str, object]]) -> None:
        super().__init__(("127.0.0.1", 0), _OpenAILoopbackHandler)
        self.replies = replies
        self.requests: list[dict[str, object]] = []
        self.request_headers: list[dict[str, str]] = []
        self.response_bodies: list[bytes] = []
        self.response_content_types: list[str] = []
        self.model_listing_status = 200
        #: HTTP status for chat-completions requests; 401 lets a test prove error redaction.
        self.chat_status = 200
        #: Optional test hook run after each request is recorded, before its reply
        #: is chosen. Returning a reply overrides the queued one for that request.
        self.before_reply: Callable[[dict[str, object], int], dict[str, object] | None] | None = None
        #: Seconds to sleep between SSE frames so a TUI test can observe live output.
        self.stream_delay = 0.0
        #: Split streamed assistant content into deltas of at most this many chars.
        self.stream_chunk_chars = 0

    def serve_forever(self, poll_interval: float = 0.01) -> None:
        """Keep test-server teardown prompt; the stdlib default waits up to 0.5s."""
        super().serve_forever(poll_interval=poll_interval)


class _OpenAILoopbackHandler(BaseHTTPRequestHandler):
    def do_GET(self) -> None:
        server = cast(OpenAILoopbackServer, self.server)
        request: dict[str, object] = {"method": "GET", "path": self.path}
        server.request_headers.append({name: value for name, value in self.headers.items()})
        server.requests.append(request)
        if self.path != "/v1/models":
            self.send_error(404)
            return
        override = server.before_reply(request, len(server.requests)) if server.before_reply is not None else None
        response = override if override is not None else server.replies.pop(0)
        encoded = json.dumps(response).encode()
        server.response_bodies.append(encoded)
        server.response_content_types.append("application/json")
        self.send_response(server.model_listing_status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(encoded)))
        self.end_headers()
        self.wfile.write(encoded)

    def do_POST(self) -> None:
        server = cast(OpenAILoopbackServer, self.server)
        payload = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        server.request_headers.append({name: value for name, value in self.headers.items()})
        server.requests.append(payload)
        if self.path != "/v1/chat/completions":
            self.send_error(404)
            return
        override = server.before_reply(payload, len(server.requests)) if server.before_reply is not None else None
        response = override if override is not None else server.replies.pop(0)
        streaming = payload.get("stream") is True
        stream_options = payload.get("stream_options")
        include_usage = isinstance(stream_options, dict) and stream_options.get("include_usage") is True
        frames: list[bytes] = []
        if server.chat_status != 200 or "choices" not in response:
            encoded = json.dumps(response).encode()
            content_type = "application/json"
        else:
            if streaming:
                frames = _stream_response_frames(response, include_usage=include_usage, chunk_chars=server.stream_chunk_chars)
                encoded = b"".join(frames)
            else:
                encoded = json.dumps(response).encode()
            content_type = "text/event-stream" if streaming else "application/json"
        server.response_bodies.append(encoded)
        server.response_content_types.append(content_type)
        self.send_response(server.chat_status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(encoded)))
        self.end_headers()
        if frames and server.stream_delay > 0:
            for frame in frames:
                self.wfile.write(frame)
                self.wfile.flush()
                time.sleep(server.stream_delay)
        else:
            self.wfile.write(encoded)

    def log_message(self, format: str, *args: object) -> None:
        _ = format, args


def _stream_response_body(response: dict[str, object], *, include_usage: bool) -> bytes:
    return b"".join(_stream_response_frames(response, include_usage=include_usage))


def _stream_response_frames(response: dict[str, object], *, include_usage: bool, chunk_chars: int = 0) -> list[bytes]:
    choice = cast(dict[str, object], cast(list[object], response["choices"])[0])
    message = cast(dict[str, object], choice["message"])
    head: dict[str, object] = {"role": "assistant"}
    trailing: list[dict[str, object]] = []
    content = message.get("content")
    if chunk_chars > 0 and isinstance(content, str) and len(content) > chunk_chars:
        # Progressive content deltas let a live TUI render partial text and a
        # reader observe it before the turn settles.
        trailing = [{"content": content[start : start + chunk_chars]} for start in range(0, len(content), chunk_chars)]
        head["content"] = ""
    else:
        for key in ("content", "reasoning_content", "reasoning"):
            if key in message and message[key] is not None:
                head[key] = message[key]
    raw_calls = message.get("tool_calls")
    calls = [cast(dict[str, object], call) for call in raw_calls] if isinstance(raw_calls, list) else []
    # Faithful wire shape: one indexed tool-call entry per delta chunk, never
    # the whole message list in one delta (the wire never sends that).
    call_deltas = [{"tool_calls": [{**call, "index": index}]} for index, call in enumerate(calls)]
    chunks = [
        {
            "id": response["id"],
            "object": "chat.completion.chunk",
            "created": response["created"],
            "model": response["model"],
            "choices": [{"index": 0, "delta": head, "finish_reason": None}],
        },
        *(
            {
                "id": response["id"],
                "object": "chat.completion.chunk",
                "created": response["created"],
                "model": response["model"],
                "choices": [{"index": 0, "delta": delta, "finish_reason": None}],
            }
            for delta in trailing
        ),
        *(
            {
                "id": response["id"],
                "object": "chat.completion.chunk",
                "created": response["created"],
                "model": response["model"],
                "choices": [{"index": 0, "delta": delta, "finish_reason": None}],
            }
            for delta in call_deltas
        ),
        {
            "id": response["id"],
            "object": "chat.completion.chunk",
            "created": response["created"],
            "model": response["model"],
            "choices": [
                {
                    "index": 0,
                    "delta": {},
                    "finish_reason": choice["finish_reason"],
                }
            ],
        },
    ]
    # The real wire sends the usage block as a terminal usage-only chunk after
    # the finish chunk, and only when the request asked for it with
    # stream_options.include_usage. A reply without a usage block (usage=None)
    # sends no chunk, so unknown usage stays unknown; a reported zero stays a
    # zero because the block is forwarded verbatim.
    usage = response.get("usage")
    if include_usage and isinstance(usage, dict):
        chunks.append(
            {
                "id": response["id"],
                "object": "chat.completion.chunk",
                "created": response["created"],
                "model": response["model"],
                "choices": [],
                "usage": usage,
            }
        )
    return [
        *(f"data: {json.dumps(chunk, separators=(',', ':'))}\n\n".encode() for chunk in chunks),
        b"data: [DONE]\n\n",
    ]


_DEFAULT_USAGE: dict[str, object] = {"prompt_tokens": 120, "completion_tokens": 45, "prompt_tokens_details": {"cached_tokens": 30}}


def openai_response(
    *,
    message: dict[str, object],
    finish: str,
    usage: dict[str, object] | None | bool = True,
) -> dict[str, object]:
    """Build a faithful OpenAI chat-completion reply, usage block included by default.

    Pass ``usage=None`` explicitly only when the test's subject IS unknown-usage
    refusal; every other consumer gets the realistic wire behavior. ``usage=False``
    omits the block for legacy shape tests that assert its absence.
    """
    response_message = dict(message)
    if response_message.get("tool_calls") and not response_message.get("reasoning_content"):
        response_message["reasoning_content"] = "loopback tool-call reasoning"
    reply: dict[str, object] = {
        "id": "chatcmpl-loopback",
        "object": "chat.completion",
        "created": 1,
        "model": "deepseek-v4-pro",
        "choices": [{"index": 0, "message": response_message, "finish_reason": finish}],
    }
    if usage is True:
        reply["usage"] = dict(_DEFAULT_USAGE)
    elif usage is not None and usage is not False:
        reply["usage"] = usage
    return reply


class _LoopbackHttpServer(ThreadingHTTPServer):
    """Shared local HTTP loopback server base for non-OpenAI-Chat provider protocols."""

    def __init__(self, replies: list[dict[str, object]], handler_cls: type[BaseHTTPRequestHandler]) -> None:
        super().__init__(("127.0.0.1", 0), handler_cls)
        self.replies = replies
        self.requests: list[dict[str, object]] = []
        self.request_headers: list[dict[str, str]] = []
        self.paths: list[str] = []
        self.status = 200
        self.before_reply: Callable[[dict[str, object], int], dict[str, object] | None] | None = None
        self.stream_delay = 0.0

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self.server_port}/v1"

    def serve_forever(self, poll_interval: float = 0.01) -> None:
        super().serve_forever(poll_interval=poll_interval)

    @contextmanager
    def running(self) -> Generator[Self]:
        worker = threading.Thread(target=self.serve_forever, daemon=True)
        worker.start()
        try:
            yield self
        finally:
            self.shutdown()
            worker.join(timeout=5)
            self.server_close()

    def _read_and_select_reply(self, handler: BaseHTTPRequestHandler) -> tuple[dict[str, object], dict[str, object]]:
        length = int(handler.headers.get("Content-Length") or 0)
        raw_body = handler.rfile.read(length) if length else b"{}"
        payload = json.loads(raw_body)
        self.request_headers.append({name: value for name, value in handler.headers.items()})
        self.requests.append(payload)
        self.paths.append(handler.path)
        override = self.before_reply(payload, len(self.requests)) if self.before_reply is not None else None
        reply = override if override is not None else self.replies.pop(0)
        return payload, reply

    def _write_response(
        self,
        handler: BaseHTTPRequestHandler,
        *,
        status: int,
        content_type: str,
        frames: Sequence[bytes],
    ) -> None:
        body = b"".join(frames)
        handler.send_response(status)
        handler.send_header("Content-Type", content_type)
        handler.send_header("Content-Length", str(len(body)))
        handler.end_headers()
        if self.stream_delay > 0 and len(frames) > 1:
            for frame in frames:
                handler.wfile.write(frame)
                handler.wfile.flush()
                time.sleep(self.stream_delay)
        else:
            handler.wfile.write(body)


def _responses_stream_frames(response: Mapping[str, object]) -> list[bytes]:
    pre_scripted = response.get("events")
    if isinstance(pre_scripted, list):
        return [
            f"event: {event['type']}\ndata: {json.dumps(event, separators=(',', ':'))}\n\n".encode()
            for event in pre_scripted
            if isinstance(event, Mapping) and isinstance(event.get("type"), str)
        ]
    events: list[dict[str, object]] = []
    seq = 0
    output_items = response.get("output")
    if isinstance(output_items, list):
        for out_idx, item in enumerate(output_items):
            if not isinstance(item, Mapping):
                continue
            item_type = item.get("type")
            if item_type == "reasoning":
                summary = item.get("summary")
                if isinstance(summary, list):
                    for sum_idx, part in enumerate(summary):
                        if isinstance(part, Mapping) and isinstance(part.get("text"), str):
                            events.append(
                                {
                                    "type": "response.reasoning_summary_text.delta",
                                    "sequence_number": seq,
                                    "item_id": item.get("id", "rs_1"),
                                    "output_index": out_idx,
                                    "summary_index": sum_idx,
                                    "delta": part["text"],
                                }
                            )
                            seq += 1
            elif item_type == "message":
                content = item.get("content")
                if isinstance(content, list):
                    for content_idx, part in enumerate(content):
                        if isinstance(part, Mapping) and isinstance(part.get("text"), str):
                            events.append(
                                {
                                    "type": "response.output_text.delta",
                                    "sequence_number": seq,
                                    "item_id": item.get("id", "msg_1"),
                                    "output_index": out_idx,
                                    "content_index": content_idx,
                                    "delta": part["text"],
                                }
                            )
                            seq += 1
            elif item_type == "function_call":
                call_item = dict(item)
                args_str = str(call_item.get("arguments", "{}"))
                events.append(
                    {
                        "type": "response.output_item.added",
                        "sequence_number": seq,
                        "output_index": out_idx,
                        "item": {**call_item, "arguments": "", "status": "in_progress"},
                    }
                )
                seq += 1
                events.append(
                    {
                        "type": "response.function_call_arguments.delta",
                        "sequence_number": seq,
                        "item_id": call_item.get("id", "fc_1"),
                        "output_index": out_idx,
                        "delta": args_str,
                    }
                )
                seq += 1
                events.append(
                    {
                        "type": "response.function_call_arguments.done",
                        "sequence_number": seq,
                        "item_id": call_item.get("id", "fc_1"),
                        "output_index": out_idx,
                        "arguments": args_str,
                    }
                )
                seq += 1
                events.append(
                    {
                        "type": "response.output_item.done",
                        "sequence_number": seq,
                        "output_index": out_idx,
                        "item": call_item,
                    }
                )
                seq += 1
    events.append({"type": "response.completed", "sequence_number": seq, "response": dict(response)})
    return [f"event: {ev['type']}\ndata: {json.dumps(ev, separators=(',', ':'))}\n\n".encode() for ev in events]


class _OpenAIResponsesHandler(BaseHTTPRequestHandler):
    def do_POST(self) -> None:
        server = cast(OpenAIResponsesLoopbackServer, self.server)
        payload, reply = server._read_and_select_reply(self)
        if self.path != "/v1/responses":
            self.send_error(404)
            return
        if payload.get("stream") is True and server.status == 200 and "error" not in reply:
            server._write_response(
                self,
                status=server.status,
                content_type="text/event-stream",
                frames=_responses_stream_frames(reply),
            )
        else:
            encoded = json.dumps(reply).encode()
            server._write_response(self, status=server.status, content_type="application/json", frames=[encoded])

    def log_message(self, format: str, *args: object) -> None:
        _ = format, args


class OpenAIResponsesLoopbackServer(_LoopbackHttpServer):
    """Local OpenAI Responses API loopback server supporting sync and SSE turns."""

    def __init__(self, replies: list[dict[str, object]]) -> None:
        super().__init__(replies, _OpenAIResponsesHandler)


def openai_responses_response(
    *,
    response_id: str = "resp_loopback",
    output_text: str | None = None,
    tool_calls: Sequence[Mapping[str, object]] = (),
    reasoning_summary: str | None = None,
    status: str = "completed",
    usage: Mapping[str, object] | None | bool = True,
) -> dict[str, object]:
    """Build a faithful OpenAI Responses API reply for loopback tests."""
    output: list[dict[str, object]] = []
    if reasoning_summary is not None:
        output.append(
            {
                "id": "rs_loopback",
                "type": "reasoning",
                "summary": [{"type": "summary_text", "text": reasoning_summary}],
                "encrypted_content": "encrypted-loopback-reasoning",
            }
        )
    if output_text is not None:
        output.append(
            {
                "id": "msg_loopback",
                "type": "message",
                "role": "assistant",
                "status": "completed",
                "content": [{"type": "output_text", "text": output_text, "annotations": []}],
            }
        )
    for idx, call in enumerate(tool_calls):
        raw_args = call.get("arguments", {})
        args_str = raw_args if isinstance(raw_args, str) else json.dumps(raw_args, separators=(",", ":"))
        output.append(
            {
                "id": f"fc_{idx}",
                "type": "function_call",
                "status": "completed",
                "call_id": call.get("call_id", f"call-{idx + 1}"),
                "name": call["name"],
                "arguments": args_str,
            }
        )
    resolved_usage = (
        {
            "input_tokens": 120,
            "input_tokens_details": {"cached_tokens": 30},
            "output_tokens": 45,
            "output_tokens_details": {"reasoning_tokens": 5},
            "total_tokens": 165,
        }
        if usage is True
        else (None if usage is False else dict(usage) if isinstance(usage, Mapping) else None)
    )
    return {
        "id": response_id,
        "object": "response",
        "created_at": 1,
        "completed_at": 2,
        "model": "gpt-5-loopback",
        "status": status,
        "output": output,
        "usage": resolved_usage,
    }


def _anthropic_stream_frames(response: Mapping[str, object]) -> list[bytes]:
    usage = response.get("usage")
    in_usage: dict[str, object] = {}
    out_usage: dict[str, object] = {}
    if isinstance(usage, Mapping):
        for key in ("input_tokens", "cache_read_input_tokens", "cache_creation_input_tokens"):
            if key in usage:
                in_usage[key] = usage[key]
        if "output_tokens" in usage:
            out_usage["output_tokens"] = usage["output_tokens"]
    events: list[tuple[str, dict[str, object]]] = [
        (
            "message_start",
            {
                "type": "message_start",
                "message": {
                    "id": response.get("id", "msg_loopback"),
                    "type": "message",
                    "role": "assistant",
                    "model": response.get("model", "claude-loopback"),
                    "content": [],
                    "stop_reason": None,
                    "usage": in_usage,
                },
            },
        )
    ]
    blocks = response.get("content")
    if isinstance(blocks, list):
        for idx, raw_block in enumerate(blocks):
            if not isinstance(raw_block, Mapping):
                continue
            btype = raw_block.get("type")
            if btype == "thinking":
                events.append(
                    (
                        "content_block_start",
                        {"type": "content_block_start", "index": idx, "content_block": {"type": "thinking", "thinking": ""}},
                    )
                )
                events.append(
                    (
                        "content_block_delta",
                        {
                            "type": "content_block_delta",
                            "index": idx,
                            "delta": {"type": "thinking_delta", "thinking": str(raw_block.get("thinking", ""))},
                        },
                    )
                )
                if "signature" in raw_block:
                    events.append(
                        (
                            "content_block_delta",
                            {
                                "type": "content_block_delta",
                                "index": idx,
                                "delta": {"type": "signature_delta", "signature": str(raw_block["signature"])},
                            },
                        )
                    )
                events.append(("content_block_stop", {"type": "content_block_stop", "index": idx}))
            elif btype == "text":
                events.append(("content_block_start", {"type": "content_block_start", "index": idx, "content_block": {"type": "text", "text": ""}}))
                events.append(
                    (
                        "content_block_delta",
                        {"type": "content_block_delta", "index": idx, "delta": {"type": "text_delta", "text": str(raw_block.get("text", ""))}},
                    )
                )
                events.append(("content_block_stop", {"type": "content_block_stop", "index": idx}))
            elif btype == "tool_use":
                events.append(
                    (
                        "content_block_start",
                        {
                            "type": "content_block_start",
                            "index": idx,
                            "content_block": {
                                "type": "tool_use",
                                "id": raw_block.get("id", f"toolu_{idx + 1}"),
                                "name": raw_block["name"],
                                "input": {},
                            },
                        },
                    )
                )
                events.append(
                    (
                        "content_block_delta",
                        {
                            "type": "content_block_delta",
                            "index": idx,
                            "delta": {
                                "type": "input_json_delta",
                                "partial_json": json.dumps(raw_block.get("input", {}), separators=(",", ":")),
                            },
                        },
                    )
                )
                events.append(("content_block_stop", {"type": "content_block_stop", "index": idx}))
    events.append(
        (
            "message_delta",
            {
                "type": "message_delta",
                "delta": {"stop_reason": response.get("stop_reason", "end_turn")},
                "usage": out_usage,
            },
        )
    )
    events.append(("message_stop", {"type": "message_stop"}))
    return [f"event: {ev_name}\ndata: {json.dumps(ev_body, separators=(',', ':'))}\n\n".encode() for ev_name, ev_body in events]


class _AnthropicHandler(BaseHTTPRequestHandler):
    def do_POST(self) -> None:
        server = cast(AnthropicLoopbackServer, self.server)
        payload, reply = server._read_and_select_reply(self)
        if not self.path.endswith("/messages"):
            self.send_error(404)
            return
        if payload.get("stream") is True and server.status == 200 and reply.get("type") != "error":
            server._write_response(
                self,
                status=server.status,
                content_type="text/event-stream",
                frames=_anthropic_stream_frames(reply),
            )
        else:
            encoded = json.dumps(reply).encode()
            server._write_response(self, status=server.status, content_type="application/json", frames=[encoded])

    def log_message(self, format: str, *args: object) -> None:
        _ = format, args


class AnthropicLoopbackServer(_LoopbackHttpServer):
    """Local Anthropic Messages API loopback server supporting sync and SSE turns."""

    def __init__(self, replies: list[dict[str, object]]) -> None:
        super().__init__(replies, _AnthropicHandler)


def anthropic_response(
    *,
    output_text: str | None = None,
    tool_calls: Sequence[Mapping[str, object]] = (),
    thinking: str | None = None,
    thinking_signature: str = "sig-loopback",
    stop_reason: str | None = None,
    usage: Mapping[str, object] | None | bool = True,
) -> dict[str, object]:
    """Build a faithful Anthropic Messages API reply for loopback tests."""
    blocks: list[dict[str, object]] = []
    if thinking is not None:
        blocks.append({"type": "thinking", "thinking": thinking, "signature": thinking_signature})
    if output_text is not None:
        blocks.append({"type": "text", "text": output_text})
    for idx, call in enumerate(tool_calls):
        blocks.append(
            {
                "type": "tool_use",
                "id": call.get("id", f"toolu_{idx + 1}"),
                "name": call["name"],
                "input": dict(as_mapping(call.get("input", {}), what="input")),
            }
        )
    resolved_stop = stop_reason if stop_reason is not None else ("tool_use" if tool_calls else "end_turn")
    reply: dict[str, object] = {
        "id": "msg_loopback",
        "type": "message",
        "role": "assistant",
        "model": "claude-sonnet-4-5",
        "content": blocks,
        "stop_reason": resolved_stop,
    }
    if usage is True:
        reply["usage"] = {"input_tokens": 120, "cache_read_input_tokens": 30, "output_tokens": 45}
    elif isinstance(usage, Mapping):
        reply["usage"] = dict(usage)
    return reply


def _google_stream_frames(response: Mapping[str, object]) -> list[bytes]:
    candidates = response.get("candidates")
    if not isinstance(candidates, list) or not candidates:
        return [f"data: {json.dumps(dict(response), separators=(',', ':'))}\n\n".encode()]
    first = candidates[0]
    parts = first.get("content", {}).get("parts", []) if isinstance(first, Mapping) else []
    finish_reason = first.get("finishReason", "STOP") if isinstance(first, Mapping) else "STOP"
    frames: list[bytes] = []
    if isinstance(parts, list) and len(parts) > 1:
        for part in parts[:-1]:
            chunk = {"candidates": [{"content": {"role": "model", "parts": [part]}}]}
            frames.append(f"data: {json.dumps(chunk, separators=(',', ':'))}\n\n".encode())
        terminal_parts = [parts[-1]]
    else:
        terminal_parts = list(parts) if isinstance(parts, list) else []
    terminal: dict[str, object] = {
        "candidates": [{"content": {"role": "model", "parts": terminal_parts}, "finishReason": finish_reason}],
    }
    if "usageMetadata" in response:
        terminal["usageMetadata"] = response["usageMetadata"]
    frames.append(f"data: {json.dumps(terminal, separators=(',', ':'))}\n\n".encode())
    return frames


class _GoogleGenAIHandler(BaseHTTPRequestHandler):
    def do_POST(self) -> None:
        server = cast(GoogleGenAILoopbackServer, self.server)
        _payload, reply = server._read_and_select_reply(self)
        path_only = self.path.split("?", 1)[0]
        if ":streamGenerateContent" in path_only and server.status == 200 and "error" not in reply:
            server._write_response(
                self,
                status=server.status,
                content_type="text/event-stream",
                frames=_google_stream_frames(reply),
            )
        elif ":generateContent" in path_only:
            encoded = json.dumps(reply).encode()
            server._write_response(self, status=server.status, content_type="application/json", frames=[encoded])
        else:
            self.send_error(404)

    def log_message(self, format: str, *args: object) -> None:
        _ = format, args


class GoogleGenAILoopbackServer(_LoopbackHttpServer):
    """Local Google GenAI loopback server supporting generateContent & SSE streaming."""

    def __init__(self, replies: list[dict[str, object]]) -> None:
        super().__init__(replies, _GoogleGenAIHandler)

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self.server_port}/v1beta"


def google_genai_response(
    *,
    output_text: str | None = None,
    tool_calls: Sequence[Mapping[str, object]] = (),
    thought: str | None = None,
    finish_reason: str = "STOP",
    usage: Mapping[str, object] | None | bool = True,
) -> dict[str, object]:
    """Build a faithful Google GenAI GenerateContentResponse dict for loopback tests."""
    parts: list[dict[str, object]] = []
    if thought is not None:
        parts.append({"text": thought, "thought": True})
    if output_text is not None:
        parts.append({"text": output_text})
    for idx, call in enumerate(tool_calls):
        parts.append(
            {
                "functionCall": {
                    "id": call.get("id", f"call-{idx + 1}"),
                    "name": call["name"],
                    "args": dict(as_mapping(call.get("args", {}), what="args")),
                }
            }
        )
    reply: dict[str, object] = {
        "candidates": [{"content": {"role": "model", "parts": parts}, "finishReason": finish_reason}],
    }
    if usage is True:
        reply["usageMetadata"] = {"promptTokenCount": 120, "candidatesTokenCount": 45, "cachedContentTokenCount": 30}
    elif isinstance(usage, Mapping):
        reply["usageMetadata"] = dict(usage)
    return reply
