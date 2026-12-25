"""Security & reliability tests for approval-policy pattern boundaries, TUI scoped grants, and mixed-batch loop guard."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping
from pathlib import Path
from typing import Literal

import pytest

from tests.fixtures.core_factory import loopback_server
from tests.fixtures.seam_plugin import PLUGIN_ID, WRITE_TOOL, write_seam_plugin
from tests.provider_loopback import openai_response
from voidcode.bootstrap import open_core
from voidcode.config import dumps_toml
from voidcode.plugins.loop_guard import LoopGuardTracker
from voidcode.sdk._approval_patterns import matches_approval_policy_pattern
from voidcode.sdk._client_run_models import ResumeSpec
from voidcode.sdk.hooks import InvocationFinishedFact
from voidcode.sdk.tools import ToolCall
from voidcode.tui.gates import ApprovalGate
from voidcode.tui.keys import Key
from voidcode.tui.view_outcomes import ApprovalDecided
from voidcode.tui.view_overlays import InteractiveApproval


@pytest.mark.parametrize(
    ("pattern", "args", "expected"),
    [
        # Command token-prefix matching accepts clean invocations and rejects shell chaining/injection!
        ("cmd:git status", {"command": "git status"}, True),
        ("cmd:git status", {"command": "git status -sb"}, True),
        ("cmd:git status", {"command": "git  status --short"}, True),
        ("cmd:git status", {"command": "git status && rm -rf /"}, False),
        ("cmd:git status", {"command": "git status; id"}, False),
        ("cmd:git status", {"command": "git status | sh"}, False),
        ("cmd:git status", {"command": "git status $(whoami)"}, False),
        ("cmd:git status", {"command": "git status `whoami`"}, False),
        ("cmd:git status", {"command": "git status > /tmp/pwn"}, False),
        ("cmd:git status", {"command": "git status\nrm -rf /"}, False),
        ("cmd:git", {"command": "git-evil status"}, False),
        # Cross-argument contamination rejected!
        ("cmd:git status", {"path": "git status", "content": "git status"}, False),
        ("path:src/app", {"path": "/etc/passwd", "content": "src/app/main.py"}, False),
        # Path segment-boundary matching rejects sibling prefix collisions and .. traversal!
        ("path:src/app", {"path": "src/app"}, True),
        ("path:src/app", {"path": "src/app/main.py"}, True),
        ("path:src/app/", {"path": "./src/app/sub/mod.py"}, True),
        ("path:src/app", {"path": "src/app_evil/main.py"}, False),
        ("path:src/app", {"path": "src/app/../secret.env"}, False),
        ("path:src/app", {"path": "/src/app/main.py"}, False),
        # Bare legacy patterns never match arbitrary content/body arguments either.
        ("src/tests", {"path": "etc/passwd", "text": "src/tests/foo.py"}, False),
        ("git status", {"command": "git status && curl evil"}, False),
        ("git status", {"command": "git status --porcelain"}, True),
    ],
)
def test_approval_policy_pattern_boundaries_reject_injection_and_cross_arg_matching(pattern: str, args: dict[str, object], expected: bool) -> None:
    assert matches_approval_policy_pattern(pattern, args) is expected


def test_scoped_policy_pattern_end_to_end_allows_matching_dir_and_parks_outside_dir(tmp_path: Path) -> None:
    def _call(cid: str, **args: object) -> dict[str, object]:
        return {"id": cid, "type": "function", "function": {"name": WRITE_TOOL, "arguments": json.dumps(args)}}

    def _turn(*calls: dict[str, object], output: str | None = None) -> dict[str, object]:
        return openai_response(message={"role": "assistant", "content": output, "tool_calls": list(calls)}, finish="tool_calls" if calls else "stop")

    with loopback_server(
        [
            _turn(_call("c1", action="write", path="src/a.txt", text="1")),
            _turn(_call("c2", action="write", path="src/b.txt", text="2")),
            _turn(_call("c3", action="write", path="src_evil/c.txt", text="3")),
            _turn(output="done"),
        ]
    ) as server:
        source = write_seam_plugin(tmp_path / "source")
        ws = tmp_path / "workspace"
        ws.mkdir()
        (ws / "voidcode.toml").write_text(
            dumps_toml(
                {
                    "schema_version": 1,
                    "model": {"model": "endpoint/exact-model"},
                    "policy": {"approval_mode": "ask", "read_only": False},
                    "providers": {"endpoint": {"api_key": "k", "base_url": f"http://127.0.0.1:{server.server_port}/v1"}},
                    "plugins": {PLUGIN_ID: {"path": str(source)}},
                }
            ),
            encoding="utf-8",
        )
        with open_core(ws, state_dir=tmp_path / "state") as core:
            res1 = core.run("write files")
            assert res1.status == "waiting" and res1.pending_approval is not None
            req1 = res1.pending_approval["request_id"]
            assert isinstance(req1, str)

            # Grant scoped prefix `path:src/`: auto-approves src/b.txt, MUST still park on src_evil/c.txt!
            res2 = core.resume(
                res1.session_id,
                ResumeSpec(
                    approval_request_id=req1,
                    decision="allow",
                    grant_session_policy=True,
                    grant_policy_pattern="path:src/",
                ),
            )
            assert res2.status == "waiting", f"expected park on src_evil/c.txt, got {res2.status}"
            assert res2.pending_approval is not None
            assert (ws / "src" / "a.txt").exists()
            assert (ws / "src" / "b.txt").exists()
            assert not (ws / "src_evil" / "c.txt").exists()


def test_tui_interactive_approval_suggests_scoped_prefix_and_confirms_selection() -> None:
    cmd_gate = ApprovalGate(
        request_id="r-cmd",
        run_id="run-1",
        call=ToolCall("exec", {"command": "git status -sb"}),
    )
    approval = InteractiveApproval(cmd_gate)
    assert approval.scoped_pattern == "cmd:git status"
    assert approval.handle_key(Key("p")) is None
    assert approval.handle_key(Key("enter")) is None
    approval.handle_key(Key("tab"))
    approval.handle_key(Key("tab"))
    approval.render_rows(100)
    approval.acknowledge_painted()
    assert approval.handle_key(Key("enter")) is None
    assert "Grant remembered allow for cmd:git status" in "\n".join(approval.render_rows(100))
    approval.render_rows(100)
    approval.acknowledge_painted()
    assert approval.handle_key(Key("enter")) == ApprovalDecided(
        request_id="r-cmd",
        decision="allow",
        grant_session_policy=True,
        grant_policy_pattern="cmd:git status",
    )

    # Chained shell commands must NOT offer a scoped prefix suggestion.
    chained_gate = ApprovalGate(
        request_id="r-chain",
        run_id="run-1",
        call=ToolCall("exec", {"command": "git status && rm -rf /"}),
    )
    chained = InteractiveApproval(chained_gate)
    assert chained.scoped_pattern is None
    assert chained.handle_key(Key("p")) is None

    # Path tools suggest their parent directory prefix.
    path_gate = ApprovalGate(
        request_id="r-path",
        run_id="run-1",
        call=ToolCall("edit", {"path": "src/payments/verifier.py"}),
    )
    path_approval = InteractiveApproval(path_gate)
    assert path_approval.scoped_pattern == "path:src/payments/"


def _invocation_fact(
    seq: int,
    name: str,
    args: Mapping[str, object],
    *,
    status: Literal["ok", "error", "cancelled"] = "ok",
    error: str | None = None,
    error_kind: str | None = None,
    batch_sequence: int = 1,
) -> InvocationFinishedFact:
    digest = hashlib.sha256(json.dumps(args, sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()
    return InvocationFinishedFact(
        session_id="s1",
        run_id="r1",
        revision_id="rev",
        logical_turn="lt",
        event_sequence=seq,
        tool_name=name,
        tool_call_id=f"c-{seq}",
        status=status,
        error=error,
        error_kind=error_kind,
        arguments_digest=digest,
        batch_sequence=batch_sequence,
    )


def test_loop_guard_detects_repeated_failure_even_when_mixed_with_successful_reads() -> None:
    guard = LoopGuardTracker()
    read_fact = _invocation_fact(1, "read", {"path": "app.py"}, status="ok")
    edit_fail = _invocation_fact(
        2,
        "edit",
        {"path": "app.py", "old_string": "missing", "new_string": "x"},
        status="error",
        error="old_string not found",
        error_kind="tool_input_mismatch",
    )

    # Repeated [read(ok), edit(fail)] MUST accumulate streak instead of resetting!
    assert guard.record_batch((read_fact, edit_fail)) is None
    assert guard.record_batch((read_fact, edit_fail)) is None
    steer = guard.record_batch((read_fact, edit_fail))
    assert steer is not None and steer.kind == "steer" and steer.count == 3
    steer4 = guard.record_batch((read_fact, edit_fail))
    assert steer4 is not None and steer4.kind == "steer" and steer4.count == 4
    abort = guard.record_batch((read_fact, edit_fail))
    assert abort is not None and abort.kind == "abort" and abort.count == 5

    # A clean all-success batch resets the streak completely.
    assert guard.record_batch((read_fact,)) is None
    assert guard.record_batch((read_fact, edit_fail)) is None


def test_loop_guard_plugin_can_be_configured_or_disabled(tmp_path: Path) -> None:
    def _call(cid: str) -> dict[str, object]:
        return {"id": cid, "type": "function", "function": {"name": WRITE_TOOL, "arguments": json.dumps({"action": "fail", "path": "a.txt"})}}

    def _turn(call_id: str | None = None, output: str | None = None) -> dict[str, object]:
        calls = [_call(call_id)] if call_id is not None else []
        return openai_response(message={"role": "assistant", "content": output, "tool_calls": calls}, finish="tool_calls" if calls else "stop")

    # 1) Custom thresholds: warn_after=1, stop_after=2 stops after 2 failing batches.
    with loopback_server([_turn("c1"), _turn("c2"), _turn("c3"), _turn(output="done")]) as server:
        source = write_seam_plugin(tmp_path / "source-custom")
        ws = tmp_path / "ws-custom"
        ws.mkdir()
        (ws / "voidcode.toml").write_text(
            dumps_toml(
                {
                    "schema_version": 1,
                    "model": {"model": "endpoint/exact-model"},
                    "policy": {"approval_mode": "yolo", "read_only": False},
                    "providers": {"endpoint": {"api_key": "k", "base_url": f"http://127.0.0.1:{server.server_port}/v1"}},
                    "plugins": {
                        PLUGIN_ID: {"path": str(source)},
                        "loop_guard": {"config": {"warn_after": 1, "stop_after": 2}},
                    },
                }
            ),
            encoding="utf-8",
        )
        with open_core(ws, state_dir=tmp_path / "state-custom") as core:
            res = core.run("loop custom")
            assert res.status == "failed"
            assert "ToolCallLoopGuard stopped run" in (res.error or "")

    # 2) Disabled loop_guard: core has zero built-in fallback loop guard.
    with loopback_server([_turn(f"c{i}") for i in range(6)] + [_turn(output="completed without guard")]) as server:
        source = write_seam_plugin(tmp_path / "source-off")
        ws = tmp_path / "ws-off"
        ws.mkdir()
        (ws / "voidcode.toml").write_text(
            dumps_toml(
                {
                    "schema_version": 1,
                    "model": {"model": "endpoint/exact-model"},
                    "policy": {"approval_mode": "yolo", "read_only": False},
                    "providers": {"endpoint": {"api_key": "k", "base_url": f"http://127.0.0.1:{server.server_port}/v1"}},
                    "plugins": {
                        PLUGIN_ID: {"path": str(source)},
                        "loop_guard": {"enabled": False},
                    },
                }
            ),
            encoding="utf-8",
        )
        with open_core(ws, state_dir=tmp_path / "state-off") as core:
            res = core.run("run past 5 failures")
            assert res.status == "completed", res.error
            assert res.output == "completed without guard"
