"""A third-party policy's review text survives the actual human approval clients."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

from tests.fixtures.core_factory import loopback_server, write_loopback_config
from tests.fixtures.tui_pty import TuiPty
from tests.provider_loopback import openai_response
from voidcode.core.storage.store import SqliteStore
from voidcode.sdk.hooks import PolicyApprovalContext

_OWNER = "review-note"
_QUESTION = "REVIEW-QUESTION: Is the fixture authorized for this change?"
_CONTROL = "\x1b]52;c;SGVsbG8=\x07"
_PREVIEW = "PREVIEW-BEGIN\n" + "\n".join(f"Inspection finding {i}: local review evidence." for i in range(30)) + f"\n{_CONTROL}\nPREVIEW-END"


def _source(root: Path) -> Path:
    """An ordinary SDK-only extension, not a fake approval event."""
    root.mkdir()
    (root / "__init__.py").write_text(
        f"""
from pydantic import Field
from voidcode.sdk import Arguments, PydanticTool, TextOutput, ToolDefinition, ToolSuccess
from voidcode.sdk.hooks import ToolPolicyAsk, ToolPolicyAllow
from voidcode.sdk.plugin import Plugin, strict_plugin_config
from voidcode.sdk.tools import ToolEffect, Change

class NoteArgs(Arguments):
    content: str = Field(min_length=1)

class Note(PydanticTool[NoteArgs]):
    args_model = NoteArgs
    definition = ToolDefinition(name="sdk_note", description="Write a reviewed synthetic note", effects=frozenset({{ToolEffect.WRITE}}))
    def invoke_args(self, args, *, context, services):
        (context.workspace / "sdk-note.txt").write_text(args.content)
        return ToolSuccess("sdk_note", output=TextOutput("SDK-NOTE-WRITTEN"), changes=(Change("sdk-note.txt", "create"),))

def policy(intent, context, services):
    if intent.phase == "resume":
        return ToolPolicyAllow()
    return ToolPolicyAsk({_QUESTION!r}, {_PREVIEW!r})

def create_plugin(config):
    strict_plugin_config(config, {_OWNER!r})
    return Plugin(tools=(Note(),), tool_policy=policy, tool_policy_match=("sdk_note",))
""",
        encoding="utf-8",
    )
    return root


def _call_response() -> dict[str, object]:
    call = {
        "id": "note-local-only",
        "type": "function",
        "function": {"name": "sdk_note", "arguments": json.dumps({"content": "SYNTHETIC-REVIEWED-OUTPUT"})},
    }
    return openai_response(message={"role": "assistant", "content": None, "tool_calls": [call]}, finish="tool_calls")


def _reply() -> dict[str, object]:
    return openai_response(message={"role": "assistant", "content": "SDK-DONE"}, finish="stop")


def _inspect_approval(terminal: TuiPty) -> None:
    terminal.until("Tool approval required")
    terminal.until(f"Policy: {_OWNER}")
    terminal.until("REVIEW-QUESTION:")
    terminal.until("PREVIEW-BEGIN")
    # Let the native gate arrival guard discard only previously buffered input.
    terminal.settle(0.6)
    terminal.send(b"\x1b[6~" * 40)
    terminal.until("PREVIEW-END")
    terminal.until("SYNTHETIC-REVIEWED-OUTPUT")
    assert "Enter confirm" in terminal.screen.visible()
    assert _CONTROL.encode() not in terminal.output


@pytest.mark.parametrize("resume_existing", [False, True])
def test_real_tui_policy_question_and_long_preview_visible_before_decision(tmp_path: Path, resume_existing: bool) -> None:
    workspace, state = tmp_path / "workspace", tmp_path / "state"
    with loopback_server([_call_response(), _reply()]) as provider:
        # Custom Ask under a default YOLO is intentional: the policy owns the
        # decision and must explain why the human is being asked.
        write_loopback_config(workspace, provider, _source(tmp_path / "source"), plugin_id=_OWNER, approval_mode="yolo")
        if resume_existing:
            parked = subprocess.run(
                [sys.executable, "-m", "voidcode", "-C", str(workspace), "--state-dir", str(state), "--text", "run", "Write reviewed note"],
                input="",
                capture_output=True,
                text=True,
                timeout=30,
            )
            assert parked.returncode == 2, (parked.stdout, parked.stderr)
            assert parked.stderr.count(_QUESTION) == 1
            assert "PREVIEW-BEGIN" in parked.stderr and "PREVIEW-END" in parked.stderr
            assert _CONTROL not in parked.stderr and "\\x1b]52;c;" in parked.stderr
        with TuiPty(workspace, state, width=40, height=18, arguments=("-c",) if resume_existing else ()) as terminal:
            if not resume_existing:
                terminal.until("exact-mode")
                terminal.send(b"Write the reviewed note\r")
            _inspect_approval(terminal)
            assert len(provider.requests) == 1 and not (workspace / "sdk-note.txt").exists()
            with SqliteStore(state / "voidcode.db") as store:
                row = store.session_rows(str(workspace), limit=1)[0]
                (approval,) = [event.payload for event in store.events(row.session_id) if event.event_type == "core.approval_requested"]
                assert approval["policy_owner"] == _OWNER and approval["policy_question"] == _QUESTION and approval["policy_preview"] == _PREVIEW
            if resume_existing:
                terminal.send(b"\x1b")
            else:
                terminal.send(b"\t")
                terminal.until("Selected 1/4: allow once")
                terminal.send(b"\r")
            terminal.until("SDK-DONE")
            if resume_existing:
                assert not (workspace / "sdk-note.txt").exists()
            else:
                assert (workspace / "sdk-note.txt").read_text() == "SYNTHETIC-REVIEWED-OUTPUT"
            terminal.quit()
        assert len(provider.requests) == 2


def test_policy_approval_json_and_jsonl_keep_existing_exact_fields(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    with loopback_server([_call_response(), _call_response()]) as provider:
        write_loopback_config(workspace, provider, _source(tmp_path / "source"), plugin_id=_OWNER, approval_mode="yolo")
        for stream in (False, True):
            extra = ["--stream-jsonl"] if stream else []
            result = subprocess.run(
                [
                    sys.executable,
                    "-m",
                    "voidcode",
                    "-C",
                    str(workspace),
                    "--state-dir",
                    str(tmp_path / f"state-{stream}"),
                    "--json",
                    "run",
                    *extra,
                    "Write reviewed note",
                ],
                input="",
                capture_output=True,
                text=True,
                timeout=30,
            )
            assert result.returncode == 2, (result.stdout, result.stderr)
            if stream:
                records = [json.loads(line) for line in result.stdout.splitlines()]
                assert records[-1]["type"] == "run_result"
                receipt = records[-1]["result"]
            else:
                receipt = json.loads(result.stdout)
            policy = receipt["pending_approval"]
            assert policy["policy_owner"] == _OWNER and policy["policy_question"] == _QUESTION and policy["policy_preview"] == _PREVIEW
            assert _CONTROL not in result.stderr
            assert not (workspace / "sdk-note.txt").exists()
        assert len(provider.requests) == 2


def test_policy_approval_context_decodes_only_the_complete_typed_tuple() -> None:
    assert PolicyApprovalContext.from_payload({"request_id": "ordinary"}) is None
    with pytest.raises(ValueError, match="owner"):
        PolicyApprovalContext.from_payload({"policy_question": "not attributed"})
    with pytest.raises(ValueError, match="question"):
        PolicyApprovalContext.from_payload({"policy_owner": "fixture"})
    with pytest.raises(ValueError, match="preview"):
        PolicyApprovalContext.from_payload({"policy_owner": "fixture", "policy_question": "Review?", "policy_preview": 1})
