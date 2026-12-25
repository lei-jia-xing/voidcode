"""Ordinary typing cannot settle a pending native tool approval."""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from tests.fixtures.core_factory import bundled_plugin_config, loopback_server
from tests.fixtures.tui_pty import TuiPty
from tests.provider_loopback import openai_response
from voidcode.config import dumps_toml
from voidcode.core.storage.store import SqliteStore

pytestmark = pytest.mark.skipif(os.name != "posix", reason="requires POSIX PTY support")


@pytest.mark.parametrize("decision", ["once", "scope", "session", "deny", "reason"])
def test_native_approval_requires_intent_before_a_file_or_rule_changes(tmp_path: Path, decision: str) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    state = tmp_path / "state"
    path = "src/approval-review-long-directory/second-long-directory/probe.txt"
    target = workspace / path
    target.parent.mkdir(parents=True)
    content = "\n".join(f"LOCAL-LINE-{i}" for i in range(45)) + "\nTAIL-MARKER\n"
    call = {"id": "probe-write", "type": "function", "function": {"name": "write", "arguments": json.dumps({"path": path, "content": content})}}
    replies = [
        openai_response(message={"role": "assistant", "content": None, "tool_calls": [call]}, finish="tool_calls"),
        openai_response(message={"role": "assistant", "content": "APPROVAL-DONE"}, finish="stop"),
    ]

    def decisions_and_rules() -> tuple[list[dict[str, object]], list[dict[str, object]]]:
        with SqliteStore(state / "voidcode.db") as store:
            session = store.sessions(workspace=str(workspace))[0]
            events = store.events(session.session_id)
            return (
                [dict(event.payload) for event in events if event.event_type == "core.approval_decided"],
                [dict(event.payload) for event in events if event.event_type == "core.approval_policy_granted"],
            )

    with loopback_server(replies) as server:
        config = {
            "model": {"model": "endpoint/exact-model"},
            "providers": {"endpoint": {"api_key": "local-only", "base_url": f"http://127.0.0.1:{server.server_port}/v1"}},
            "policy": {"approval_mode": "ask"},
            "plugins": bundled_plugin_config("providers", "files"),
            "tui": {"keys": {"alt+j": "followup.withdraw"}},
        }
        (workspace / "voidcode.toml").write_text(dumps_toml(config), encoding="utf-8")
        with TuiPty(workspace, state, width=40, height=18) as terminal:

            def still_parked() -> None:
                terminal.settle(0.2)
                assert "Tool approval required" in terminal.screen.visible()
                assert not target.exists() and len(server.requests) == 1
                assert decisions_and_rules() == ([], [])

            terminal.until("exact-mode")
            terminal.send(b"Write local marker\r")
            terminal.until("Tool approval required")
            terminal.settle(0.6)  # The bug was after the arrival guard, not buffered input.
            terminal.send(b"/help")  # Ordinary typing, without pressing Enter.
            still_parked()
            terminal.send(b"\r")
            still_parked()
            terminal.send(b"yes approve p s\r")
            still_parked()
            terminal.send(b"\x1b[200~/help\npsay\x1b[201~\r")
            still_parked()
            terminal.send(b"\x1bj\r")  # A remapped composer chord does not act as permission input.
            still_parked()

            # The tty may deliver several keys in one unbracketed read. None
            # can approve before the corresponding decision frame was painted.
            terminal.send(b"\t\r")
            terminal.until("Selected 1/5: allow once")
            still_parked()
            terminal.send(b"/help\r")
            terminal.until("Choose: allow once")
            terminal.send(b"\t\t\r\r")
            terminal.until("Selected 2/5: allow scope")
            still_parked()
            terminal.send(b"\r\r")
            terminal.until("Grant remembered allow for")
            still_parked()
            terminal.send(b"/help\r")
            terminal.until("Choose: allow once")
            still_parked()
            terminal.send(b"\t")
            terminal.until("Selected 1/5: allow once")
            terminal.send(b"oops\r")  # Typing disarms the already-selected allow.
            still_parked()

            # Long diff remains inspectable with identity and explicit controls.
            terminal.send(b"\x1b[6~" * 100)
            terminal.until("TAIL-MARKER")
            assert "Enter confirm" in terminal.screen.visible()
            terminal.resize(50, 20)
            terminal.await_repaint()
            terminal.send(b"\x1b[6~" * 100)
            terminal.until("TAIL-MARKER")
            still_parked()

            if decision == "once":
                terminal.send(b"\t")
                terminal.until("Selected 1/5: allow once")
                still_parked()
                terminal.send(b"\r")
            elif decision in ("scope", "session"):
                tabs = 2 if decision == "scope" else 3
                marker = "Grant remembered allow for" if decision == "scope" else "Grant session-wide allow for"
                terminal.send(b"\t" * tabs)
                terminal.until(f"Selected {tabs}/5: allow {decision}")
                terminal.send(b"\r")
                terminal.until(marker)
                still_parked()
                terminal.send(b"/help\r")  # A staged remembered grant is disarmed as well.
                terminal.until("Choose: allow once")
                still_parked()
                terminal.send(b"\t" * tabs)
                terminal.until(f"Selected {tabs}/5: allow {decision}")
                terminal.send(b"\r")
                terminal.until(marker)
                if decision == "scope":
                    # Inspect the full scope on the first confirmation page;
                    # a terminal may fold the long path at any cell boundary.
                    shown_scope = "".join(terminal.screen.visible().split())
                    assert "Grantrememberedallowforpath:src/approval-review-long-directory/second-long-directory/?" in shown_scope
                still_parked()
                terminal.send(b"\r")
            elif decision == "reason":
                terminal.send(b"\x1b[Z")
                terminal.until("Selected 5/5: deny with reason")
                terminal.send(b"\r")
                terminal.until("Denial reason:")
                terminal.send(b"LOCAL-DENIAL\r")
            else:
                terminal.send(b"\x1b")
            terminal.until("APPROVAL-DONE")
            terminal.quit()

    decisions, rules = decisions_and_rules()
    assert len(decisions) == 1
    approved = decision in ("once", "scope", "session")
    assert decisions[0]["decision"] == ("allow" if approved else "deny")
    if approved:
        assert target.read_text(encoding="utf-8") == content
    else:
        assert not target.exists()
    if decision in ("scope", "session"):
        assert len(rules) == 1 and rules[0]["tool_name"] == "write"
        assert rules[0]["pattern"] == ("path:src/approval-review-long-directory/second-long-directory/" if decision == "scope" else None)
        assert decisions[0]["policy_rule_id"] == rules[0]["rule_id"]
    else:
        assert not rules
    if decision == "reason":
        assert decisions[0]["reason"] == "LOCAL-DENIAL"
    assert len(server.requests) == 2
