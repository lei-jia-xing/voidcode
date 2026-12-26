"""Multiplexed WebSocket JSON-RPC client implementing SessionTransport."""

from __future__ import annotations

import asyncio
import concurrent.futures
import json
import queue
import threading
import urllib.parse
from collections.abc import AsyncGenerator, Callable, Mapping
from typing import Literal
from uuid import uuid4

import httpx
from pydantic import ValidationError
from websockets.exceptions import ConnectionClosed
from websockets.sync.client import ClientConnection, connect
from websockets.typing import Origin, Subprotocol

from voidcode.sdk._client_admission import AdmissionReceipt, decode_admission
from voidcode.sdk._client_common import (
    ArtifactPageWire,
    ClientError,
    HealthStatus,
    SessionRow,
    SessionSearchHit,
)
from voidcode.sdk._client_frames import (
    ErrorFrame,
    EventFrame,
    HeadFrame,
    SessionFrame,
    parse_session_frame,
)
from voidcode.sdk._client_protocol import (
    ClientCapabilities,
    SessionTransport,
)
from voidcode.sdk._client_rewind_models import (
    RewindPlanReceipt,
    RewindPoint,
    RewindReceipt,
)
from voidcode.sdk._client_run_models import (
    AdmissionSnapshot,
    ApprovalPolicyListReceipt,
    ApprovalPolicyRevokeReceipt,
    CancelReceipt,
    FollowupListReceipt,
    FollowupWithdrawReceipt,
    ResumeRequest,
    ResumeSpec,
    RunCancelReceipt,
    RunResult,
    RunSpec,
)
from voidcode.sdk._client_stream import StreamCancellation, StreamStopped, wait_stream_operation
from voidcode.sdk.arguments import validation_error_message
from voidcode.sdk.commands import (
    CommandCatalog,
    CommandInputSnapshot,
    CommandResult,
)
from voidcode.sdk.json_values import json_wire_object
from voidcode.sdk.maintenance import PrunePlan, StateGcPlan
from voidcode.sdk.resources import ResourceContractError, ResourceUnavailable
from voidcode.sdk.services import (
    ArtifactPage,
    ContinuationResult,
    QueryContractError,
    QueryUnavailable,
    SessionUsageReport,
)
from voidcode.sdk.trace import SessionTraceReport
from voidcode.sdk.transcript import ContextHistory, TranscriptPage, decode_context_history, decode_transcript_page
from voidcode.sdk.views import ViewsSnapshot
from voidcode.transport.models import RPC_MAX_MESSAGE_BYTES, RPC_QUEUE_MESSAGES, RPC_SUBPROTOCOL, RpcFailure, RpcNotification, RpcSuccess


class _StreamEnd:
    """Sentinel closing one live RPC session stream."""


_END = _StreamEnd()
type _StreamQueueItem = SessionFrame | Exception | _StreamEnd


class _StreamSubscription:
    """One iterator's send/retire ordering, independent of the socket lock."""

    def __init__(self) -> None:
        self.identity = uuid4().hex
        self.sink: queue.Queue[_StreamQueueItem] = queue.Queue(maxsize=RPC_QUEUE_MESSAGES)
        self._lock = threading.Lock()
        self._retired = False
        self._claimed = False

    @property
    def retired(self) -> bool:
        with self._lock:
            return self._retired

    def claim_send(self) -> bool:
        with self._lock:
            if self._retired:
                return False
            self._claimed = True
            return True

    def retire(self) -> bool:
        with self._lock:
            self._retired = True
            return self._claimed


class CoreRpcClient(SessionTransport):
    """One reconnectable connection; lost operations are never transparently retried."""

    #: Remote core: its workspace is not this process's filesystem, and model
    #: configuration must be changed from the server workspace.
    capabilities = ClientCapabilities()

    def __init__(self, base_url: str, *, token: str | None = None) -> None:
        parsed = urllib.parse.urlsplit(base_url.rstrip("/"))
        if parsed.scheme not in {"http", "https", "ws", "wss"} or not parsed.netloc:
            raise ValueError("server URL must use http(s) or ws(s)")
        http_scheme = "https" if parsed.scheme in {"https", "wss"} else "http"
        self.base_url = urllib.parse.urlunsplit((http_scheme, parsed.netloc, parsed.path.rstrip("/"), "", ""))
        self.origin = f"{http_scheme}://{parsed.netloc}"
        self.token = token
        ws_scheme = "wss" if http_scheme == "https" else "ws"
        self._url = urllib.parse.urlunsplit((ws_scheme, parsed.netloc, parsed.path.rstrip("/") + "/api/rpc", "", ""))
        self._lock = threading.RLock()
        self._socket: ClientConnection | None = None
        self._reader_thread: threading.Thread | None = None
        self._pending: dict[str, concurrent.futures.Future[object]] = {}
        self._run_observers: dict[str, Callable[[AdmissionReceipt | RunResult], None]] = {}
        self._streams: dict[str, queue.Queue[_StreamQueueItem]] = {}
        self._closed = False

    def __enter__(self) -> CoreRpcClient:
        return self

    def __exit__(self, *_args: object) -> None:
        self.close()

    def close(self) -> None:
        with self._lock:
            self._closed = True
            socket = self._socket
            worker = self._reader_thread
        if socket is not None:
            socket.close()
        if worker is not None and worker is not threading.current_thread():
            worker.join(timeout=5)

    def _connect(self) -> ClientConnection:
        # Caller owns _lock, including registration of the first pending call.
        if self._closed:
            raise ClientError("RPC client is closed")
        if self._socket is not None:
            return self._socket
        socket: ClientConnection | None = None
        try:
            socket = connect(
                self._url,
                origin=Origin(self.origin),
                subprotocols=[Subprotocol(RPC_SUBPROTOCOL)],
                proxy=None,
                max_size=RPC_MAX_MESSAGE_BYTES,
                max_queue=RPC_QUEUE_MESSAGES,
                close_timeout=2,
            )
            identity = uuid4().hex
            socket.send(json.dumps({"jsonrpc": "2.0", "id": identity, "method": "connection.authenticate", "params": {"token": self.token}}))
            raw = json.loads(socket.recv(timeout=10))
            if "error" in raw:
                error = RpcFailure.model_validate(raw).error
                socket.close()
                raise ClientError(error.message, status_code=int((error.data or {}).get("status", 0)), code=(error.data or {}).get("code"))
            response = RpcSuccess.model_validate(raw)
            if response.id != identity or response.result != {"protocol_version": 1}:
                socket.close()
                raise ClientError("malformed RPC authentication response")
        except ClientError:
            raise
        except Exception as exc:
            if socket is not None:
                socket.close()
            raise ClientError(f"RPC connection failed: {type(exc).__name__}") from exc
        self._socket = socket
        self._reader_thread = threading.Thread(target=self._reader, args=(socket,), name="voidcode-rpc-reader", daemon=True)
        self._reader_thread.start()
        return socket

    def _reader(self, socket: ClientConnection) -> None:
        error = ClientError("RPC connection lost; operation outcome may be unknown; inspect session history before retrying", code="outcome_unknown")
        try:
            for text in socket:
                if not isinstance(text, str):
                    raise ValueError("JSON-RPC requires text messages")
                raw = json.loads(text)
                if isinstance(raw, dict) and "method" in raw:
                    notice = RpcNotification.model_validate(raw)
                    if notice.method == "session.run_update":
                        request_id = notice.params.get("request_id")
                        if not isinstance(request_id, str):
                            raise ValueError("run admission has no RPC request identity")
                        with self._lock:
                            observer = self._run_observers.get(request_id)
                        if observer is not None:
                            raw_receipt = notice.params.get("receipt")
                            raw_result = notice.params.get("result")
                            if isinstance(raw_receipt, dict) and raw_result is None:
                                observer(decode_admission(raw_receipt))
                            elif isinstance(raw_result, dict) and raw_receipt is None:
                                observer(RunResult.from_payload(raw_result))
                            else:
                                raise ValueError("run update must carry exactly one receipt or result")
                        continue
                    identity = notice.params.get("subscription_id")
                    with self._lock:
                        sink = self._streams.get(identity)
                    if sink is not None:
                        if notice.method == "session.frame":
                            frame = parse_session_frame(notice.params["frame"])
                            sink.put_nowait(frame)
                        elif notice.method == "subscription.closed":
                            sink.put_nowait(_END)
                        else:
                            raise ValueError("unknown RPC notification")
                else:
                    response = RpcFailure.model_validate(raw) if isinstance(raw, dict) and "error" in raw else RpcSuccess.model_validate(raw)
                    with self._lock:
                        future = self._pending.pop(str(response.id), None)
                        self._run_observers.pop(str(response.id), None)
                    if future is not None:
                        if isinstance(response, RpcFailure):
                            data = response.error.data or {}
                            future.set_exception(ClientError(response.error.message, status_code=int(data.get("status", 0)), code=data.get("code")))
                        else:
                            future.set_result(response.result)
        except ValueError as exc:
            error = ClientError(f"malformed RPC message: {type(exc).__name__}", status_code=400, code="protocol_error")
        except queue.Full:
            error = ClientError("RPC event queue overflow; reconnect from applied cursor", code="stream_overflow")
        except Exception as exc:
            if not self._closed:
                error = ClientError(f"RPC connection lost ({type(exc).__name__}); operation outcome may be unknown", code="outcome_unknown")
        finally:
            socket.close()
            with self._lock:
                if self._socket is socket:
                    self._socket = None
                    for future in self._pending.values():
                        if not future.done():
                            future.set_exception(error)
                    self._pending.clear()
                    self._run_observers.clear()
                    for sink in self._streams.values():
                        while not sink.empty():
                            try:
                                sink.get_nowait()
                            except queue.Empty:
                                break
                        sink.put_nowait(error)

    def _call(
        self,
        method: str,
        params: Mapping[str, object] | None = None,
        *,
        timeout: float = 300,
        subscription: _StreamSubscription | None = None,
        on_update: Callable[[AdmissionReceipt | RunResult], None] | None = None,
    ) -> dict[str, object]:
        identity = uuid4().hex
        future: concurrent.futures.Future[object] = concurrent.futures.Future()
        with self._lock:
            if subscription is not None and subscription.retired:
                raise StreamStopped
            socket = self._connect()
            # Connecting may block. Claim the send only after it returns, so a
            # retired iterator can refuse a late worker before any subscription
            # is registered or sent. The socket lock orders claimed sends
            # before their matching unsubscribe.
            if subscription is not None:
                if not subscription.claim_send():
                    raise StreamStopped
                self._streams[subscription.identity] = subscription.sink
            self._pending[identity] = future
            if on_update is not None:
                self._run_observers[identity] = on_update
            try:
                socket.send(json.dumps({"jsonrpc": "2.0", "id": identity, "method": method, "params": dict(params or {})}, allow_nan=False))
            except Exception as exc:
                self._pending.pop(identity, None)
                self._run_observers.pop(identity, None)
                raise ClientError("RPC send failed; operation outcome may be unknown", code="outcome_unknown") from exc
        try:
            result = future.result(timeout=timeout)
        except TimeoutError as exc:
            with self._lock:
                self._pending.pop(identity, None)
                self._run_observers.pop(identity, None)
            raise ClientError("RPC response timed out; operation outcome may be unknown", code="outcome_unknown") from exc
        if not isinstance(result, dict):
            raise ClientError("RPC result must be an object")
        if not all(isinstance(key, str) for key in result):
            raise ClientError("RPC result keys must be strings")
        return dict(result)

    def health(self) -> HealthStatus:
        headers = {"Authorization": f"Bearer {self.token}"} if self.token else {}
        try:
            response = httpx.get(self.base_url + "/api/health", headers=headers, timeout=10, trust_env=False)
            if response.is_error:
                raise ClientError.from_refusal(response.json(), status_code=response.status_code)
            return HealthStatus.from_payload(response.json())
        except httpx.RequestError as exc:
            raise ClientError(f"health connection failed: {type(exc).__name__}") from exc

    def command_catalog(self) -> CommandCatalog:
        return CommandCatalog.from_payload(self._call("command.catalog"))

    def list_sessions(self, limit: int = 100, *, include_archived: bool = False) -> list[SessionRow]:
        payload = self._call("session.list", {"limit": limit, "include_archived": include_archived})
        rows = payload.get("sessions")
        if not isinstance(rows, list) or not all(isinstance(row, Mapping) for row in rows):
            raise ClientError("malformed session.list response", status_code=502, code="protocol_error")
        return [SessionRow.from_payload(row) for row in rows]

    def search_sessions(self, query: str, *, limit: int = 20, include_archived: bool = False) -> list[SessionSearchHit]:
        payload = self._call("session.search", {"query": query, "limit": limit, "include_archived": include_archived})
        hits = payload.get("hits")
        if not isinstance(hits, list) or not all(isinstance(hit, Mapping) for hit in hits):
            raise ClientError("malformed session.search response", status_code=502, code="protocol_error")
        return [SessionSearchHit.from_payload(hit) for hit in hits]

    def set_session_archived(self, session_id: str, *, archived: bool) -> SessionRow:
        return SessionRow.from_payload(self._call("session.set_archived", {"session_id": session_id, "archived": archived}))

    def session_prune_plan(self, session_id: str) -> PrunePlan:
        return PrunePlan.from_payload(self._call("session.prune_plan", {"session_id": session_id}))

    def state_gc_plan(self, *, spool_age_days: int | None = None) -> StateGcPlan:
        return StateGcPlan.from_payload(self._call("state.gc_plan", {"spool_age_days": spool_age_days}))

    def create_session(self, session_id: str | None = None) -> SessionRow:
        return SessionRow.from_payload(self._call("session.create", {"session_id": session_id}))

    def rewind_points(self, session_id: str) -> tuple[RewindPoint, ...]:
        raw = self._call("session.rewind_points", {"session_id": session_id})
        points = raw.get("points")
        if not isinstance(points, list):
            raise ClientError("malformed rewind_points response", status_code=502, code="protocol_error")
        return tuple(RewindPoint.from_payload(item) for item in points)

    def rewind_plan(
        self,
        session_id: str,
        *,
        before_sequence: int | None = None,
        through_sequence: int | None = None,
    ) -> RewindPlanReceipt:
        return RewindPlanReceipt.from_payload(
            self._call(
                "session.rewind_plan",
                {
                    "session_id": session_id,
                    "before_sequence": before_sequence,
                    "through_sequence": through_sequence,
                },
            )
        )

    def rewind(
        self,
        session_id: str,
        *,
        before_sequence: int | None = None,
        through_sequence: int | None = None,
        new_session_id: str | None = None,
        carry_summary: bool = False,
        branch_summary: str | None = None,
    ) -> RewindReceipt:
        params: dict[str, object] = {
            "session_id": session_id,
            "before_sequence": before_sequence,
            "through_sequence": through_sequence,
            "new_session_id": new_session_id,
        }
        if carry_summary:
            params["carry_summary"] = True
        if branch_summary is not None:
            params["branch_summary"] = branch_summary
        return RewindReceipt.from_payload(self._call("session.rewind", params))

    def resolve_session(self, reference: str, *, include_archived: bool = True) -> SessionRow:
        return SessionRow.from_payload(self._call("session.resolve", {"reference": reference, "include_archived": include_archived}))

    def get_session(self, session_id: str) -> SessionRow:
        return SessionRow.from_payload(self._call("session.get", {"session_id": session_id}))

    def show(self, session_id: str, events: bool = False) -> Mapping[str, object]:
        return self._call("session.show", {"session_id": session_id, "events": events})

    def read_artifact(self, sha256: str, *, offset: int = 0, limit: int = 65536) -> ArtifactPage:
        payload = self._call("artifact.read", {"sha256": sha256, "offset": offset, "limit": limit})
        try:
            wire = ArtifactPageWire.from_payload(payload)
        except (TypeError, ValueError) as exc:
            raise ClientError("malformed artifact page response", status_code=502, code="protocol_error") from exc
        page = wire.as_page()
        if page.artifact.sha256 != sha256 or page.offset != offset or len(page.data) > limit:
            raise ClientError("malformed artifact page response", status_code=502, code="protocol_error")
        return page

    def run(self, session_id: str, spec: RunSpec, *, on_update: Callable[[AdmissionReceipt | RunResult], None] | None = None) -> RunResult:
        params: dict[str, object] = {"session_id": session_id, "prompt": spec.prompt}
        if spec.max_steps is not None:
            params["max_steps"] = spec.max_steps
        if spec.root_action_budget is not None:
            params["root_action_budget"] = spec.root_action_budget
        if spec.interaction is not None:
            params["interaction"] = spec.interaction
        if spec.output_schema is not None:
            params["output_schema"] = json_wire_object(spec.output_schema)
        if spec.images:
            params["images"] = [img.as_payload() for img in spec.images]
        if on_update is not None:
            params["notify_updates"] = True
        return RunResult.from_payload(self._call("session.run", params, on_update=on_update))

    def resume(self, session_id: str, spec: ResumeSpec | None = None) -> RunResult:
        try:
            request = ResumeRequest(session_id=session_id, **(spec or ResumeSpec()).model_dump())
        except ValidationError as exc:
            raise ClientError(validation_error_message("resume", exc), status_code=400, code="invalid_params") from None
        params = request.model_dump(mode="json", exclude_none=True, exclude_defaults=True)
        return RunResult.from_payload(self._call("session.resume", params))

    def answer_ask(
        self,
        session_id: str,
        request_id: str,
        values: Mapping[str, object],
        *,
        expected_revision: str,
    ) -> RunResult:
        payload = {
            "session_id": session_id,
            "request_id": request_id,
            "values": dict(values),
            "expected_revision": expected_revision,
        }
        return RunResult.from_payload(self._call("ask.answer", payload))

    def cancel_ask(
        self,
        session_id: str,
        request_id: str,
        *,
        expected_revision: str,
    ) -> RunResult:
        payload = {
            "session_id": session_id,
            "request_id": request_id,
            "expected_revision": expected_revision,
        }
        return RunResult.from_payload(self._call("ask.cancel", payload))

    def approval_policy_status(self, session_id: str) -> ApprovalPolicyListReceipt:
        body = self._call("approval_policy.list", {"session_id": session_id})
        return ApprovalPolicyListReceipt.from_payload(body)

    def revoke_approval_policy(self, session_id: str, rule_id: str) -> bool:
        body = self._call("approval_policy.revoke", {"session_id": session_id, "rule_id": rule_id})
        return bool(ApprovalPolicyRevokeReceipt.from_payload(body).revoked)

    def command_input(
        self, session_id: str, name: str, expected_revision: str, *, arguments: Mapping[str, object] | None = None
    ) -> CommandInputSnapshot:
        return CommandInputSnapshot.from_payload(
            self._call(
                "command.input",
                {
                    "session_id": session_id,
                    "name": name,
                    "arguments": dict(arguments or {}),
                    "expected_revision": expected_revision,
                },
            )
        )

    def invoke_command(self, session_id: str, name: str, arguments: Mapping[str, object] | None = None, expected_revision: str = "") -> CommandResult:
        return CommandResult.from_payload(
            self._call(
                "command.invoke",
                {
                    "session_id": session_id,
                    "name": name,
                    "arguments": dict(arguments or {}),
                    "expected_revision": expected_revision,
                },
            )
        )

    def confirm(self, session_id: str, request_id: str, decision: Literal["allow", "deny"], expected_revision: str = "") -> CommandResult:
        return CommandResult.from_payload(
            self._call(
                "action.confirm",
                {
                    "session_id": session_id,
                    "request_id": request_id,
                    "decision": decision,
                    "expected_revision": expected_revision,
                },
            )
        )

    def views(self, session_id: str) -> ViewsSnapshot:
        return ViewsSnapshot.from_payload(self._call("session.views", {"session_id": session_id}))

    def complete_paths(self, session_id: str, request: Mapping[str, object]) -> Mapping[str, object] | None:
        """Ask the server's files query; typed absence/contract failures survive RPC."""
        try:
            payload = self._call("workspace.complete_paths", {"session_id": session_id, **dict(request)})
        except ClientError as exc:
            if exc.code == "query_unavailable":
                raise QueryUnavailable(str(exc)) from None
            if exc.code == "query_contract":
                raise QueryContractError(str(exc)) from None
            raise
        if set(payload) != {"answer"}:
            raise QueryContractError("workspace path response must contain exactly 'answer'")
        answer = payload["answer"]
        if answer is None:
            return None
        if not isinstance(answer, Mapping):
            raise QueryContractError("workspace path answer must be an object or null")
        return answer

    def complete_resources(self, session_id: str, query: str, *, limit: int = 50) -> Mapping[str, object]:
        """List server-scoped ``@local://``, ``@artifact://``, or ``@skill://`` candidates."""
        try:
            payload = self._call("resource.complete", {"session_id": session_id, "query": query, "limit": limit})
        except ClientError as exc:
            if exc.code == "resource_unavailable":
                raise ResourceUnavailable(str(exc)) from None
            if exc.code == "resource_contract":
                raise ResourceContractError(str(exc)) from None
            raise
        if set(payload) != {"answer"} or not isinstance(payload["answer"], Mapping):
            raise ResourceContractError("resource completion response must contain an object 'answer'")
        return payload["answer"]

    def preview_resource(self, session_id: str, uri: str) -> Mapping[str, object] | None:
        """Read one compact server-side preview for a highlighted ``@`` resource candidate."""
        try:
            payload = self._call("resource.preview", {"session_id": session_id, "uri": uri})
        except ClientError as exc:
            if exc.code == "resource_unavailable":
                raise ResourceUnavailable(str(exc)) from None
            if exc.code == "resource_contract":
                raise ResourceContractError(str(exc)) from None
            raise
        if set(payload) != {"preview"}:
            raise ResourceContractError("resource preview response must contain exactly 'preview'")
        preview = payload["preview"]
        if preview is not None and not isinstance(preview, Mapping):
            raise ResourceContractError("resource preview must be an object or null")
        return preview

    def drain(self, session_id: str, *, limit: int = 10) -> list[ContinuationResult]:
        payload = self._call("session.drain", {"session_id": session_id, "limit": limit})
        rows = payload.get("continuations")
        if not isinstance(rows, list) or not all(isinstance(row, Mapping) for row in rows):
            raise ClientError("malformed session.drain response", status_code=502, code="protocol_error")
        return [ContinuationResult.from_payload(row) for row in rows]

    def usage(self, session_id: str, *, since_sequence: int = 0, until_sequence: int | None = None) -> SessionUsageReport:
        return SessionUsageReport.from_payload(
            self._call(
                "session.usage",
                {
                    "session_id": session_id,
                    "since_sequence": since_sequence,
                    "until_sequence": until_sequence,
                },
            )
        )

    def trace(
        self,
        session_id: str,
        *,
        since_sequence: int = 0,
        until_sequence: int | None = None,
        include_children: bool = True,
    ) -> SessionTraceReport:
        return SessionTraceReport.from_payload(
            self._call(
                "session.trace",
                {
                    "session_id": session_id,
                    "since_sequence": since_sequence,
                    "until_sequence": until_sequence,
                    "include_children": include_children,
                },
            )
        )

    def cancel(self, session_id: str) -> CancelReceipt:
        return CancelReceipt.from_payload(self._call("session.cancel", {"session_id": session_id}))

    def admission_snapshot(self, session_id: str, receipt: AdmissionReceipt, *, include_result: bool = False) -> AdmissionSnapshot:
        return AdmissionSnapshot.from_payload(
            self._call("session.admission_snapshot", {"session_id": session_id, "receipt": receipt.as_payload(), "include_result": include_result})
        )

    def cancel_run(self, session_id: str, run_id: str) -> RunCancelReceipt:
        return RunCancelReceipt.from_payload(self._call("run.cancel", {"session_id": session_id, "run_id": run_id}))

    def list_followups(self, session_id: str) -> FollowupListReceipt:
        return FollowupListReceipt.from_payload(self._call("followup.list", {"session_id": session_id}))

    def withdraw_followup(self, session_id: str, continuation_id: str, expected_revision: str = "") -> FollowupWithdrawReceipt:
        return FollowupWithdrawReceipt.from_payload(
            self._call(
                "followup.withdraw",
                {
                    "session_id": session_id,
                    "continuation_id": continuation_id,
                    "expected_revision": expected_revision,
                },
            )
        )

    def transcript(self, session_id: str, *, after_sequence: int = 0, limit: int = 100) -> TranscriptPage:
        return decode_transcript_page(self._call("session.transcript", {"session_id": session_id, "after_sequence": after_sequence, "limit": limit}))

    def context_history(self, session_id: str, *, limit: int = 100) -> ContextHistory:
        return decode_context_history(self._call("session.context", {"session_id": session_id, "limit": limit}))

    def _ack_stream(self, subscription: _StreamSubscription, cursor: int) -> None:
        with self._lock:
            socket = self._socket
            if socket is None or subscription.retired:
                return
            try:
                socket.send(
                    json.dumps(
                        {
                            "jsonrpc": "2.0",
                            "method": "session.ack",
                            "params": {"subscription_id": subscription.identity, "through_sequence": cursor},
                        }
                    )
                )
            except ConnectionClosed:
                # The reader reports a concurrent connection loss, not the ack.
                pass

    def _unsubscribe_stream(self, identity: str) -> None:
        with self._lock:
            self._streams.pop(identity, None)
            connected = self._socket is not None
        if connected and not self._closed:
            try:
                self._call("session.unsubscribe", {"subscription_id": identity}, timeout=5)
            except ClientError:
                pass

    async def events_stream(
        self,
        session_id: str,
        after_sequence: int = 0,
        *,
        follow: bool = True,
        cancel: StreamCancellation | None = None,
        tail_limit: int | None = None,
    ) -> AsyncGenerator[SessionFrame]:
        subscription = _StreamSubscription()
        identity = subscription.identity
        stopped = cancel.attach(asyncio.get_running_loop()) if cancel is not None else None
        try:
            if cancel is not None and cancel.is_closed:
                return
            subscribe_params: dict[str, object] = {
                "subscription_id": identity,
                "session_id": session_id,
                "after_sequence": after_sequence,
                "follow": follow,
            }
            if tail_limit is not None:
                subscribe_params["tail_limit"] = tail_limit
            await wait_stream_operation(asyncio.to_thread(self._call, "session.subscribe", subscribe_params, subscription=subscription), stopped)
            while cancel is None or not cancel.is_closed:
                try:
                    frame = await wait_stream_operation(asyncio.to_thread(subscription.sink.get, True, 0.2), stopped)
                except queue.Empty:
                    continue
                if isinstance(frame, _StreamEnd):
                    return
                if isinstance(frame, Exception):
                    raise frame
                if cancel is not None and cancel.is_closed:
                    return
                yield frame
                if cancel is not None and cancel.is_closed:
                    return
                default_head_cursor = (
                    frame.hydration.through_sequence if isinstance(frame, HeadFrame) and frame.hydration is not None else after_sequence
                )
                cursor = (
                    max((event.sequence for event in frame.events), default=default_head_cursor)
                    if isinstance(frame, HeadFrame)
                    else (frame.event.sequence if isinstance(frame, EventFrame) else None)
                )
                if cursor is not None:
                    await wait_stream_operation(asyncio.to_thread(self._ack_stream, subscription, cursor), stopped)
                if isinstance(frame, ErrorFrame):
                    return
        except StreamStopped:
            return
        finally:
            if cancel is not None and stopped is not None:
                cancel.detach(stopped)
            if subscription.retire():
                # Schedule cleanup before awaiting it; shielding keeps a
                # caller-owned timeout from cancelling the cleanup worker.
                await asyncio.shield(asyncio.get_running_loop().run_in_executor(None, self._unsubscribe_stream, identity))
