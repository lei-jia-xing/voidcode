"""Tests for SQLite FTS5 cross-session search and /rewind optional abandoned-branch summary carry-over."""

from __future__ import annotations

import json
import subprocess
import sys
import threading
from pathlib import Path

import pytest
import uvicorn

from tests.fixtures.core_factory import bundled_plugin_config
from tests.fixtures.network import free_port
from tests.fixtures.polling import wait_for
from voidcode.bootstrap import open_core
from voidcode.cli import main as cli_main
from voidcode.config import dumps_toml
from voidcode.core.events import EventType
from voidcode.core.storage import DATABASE_FILENAME
from voidcode.core.storage.session_queries import inspect_session_search
from voidcode.core.storage.store import EventDraft, SessionStatus
from voidcode.core.transcript import transcript_entry
from voidcode.maintenance.pruning import prune_state_branch
from voidcode.projections.rewind import prepare_branch_summary
from voidcode.sdk import ProviderMessage
from voidcode.transport.http import create_core_app
from voidcode.tui.client import CoreRpcClient
from voidcode.tui.local_client import CoreLocalClient


def _write_scripted_plugin(root: Path) -> Path:
    pkg = root / "search_rewind_provider"
    pkg.mkdir(parents=True, exist_ok=True)
    (pkg / "__init__.py").write_text(
        """from voidcode.sdk import Plugin, ProviderTurnRequest, ProviderTurnResult, ToolCall

REQUESTS: list[ProviderTurnRequest] = []
SCRIPT: list[ProviderTurnResult] = []


class _Provider:
    configuration_mode = "workspace"
    name = "srp"

    def propose_turn(self, request: ProviderTurnRequest) -> ProviderTurnResult:
        REQUESTS.append(request)
        if SCRIPT:
            return SCRIPT.pop(0)
        return ProviderTurnResult(output="default reply")


def create_plugin(config=None) -> Plugin:
    del config
    return Plugin(providers=(_Provider(),))
""",
        encoding="utf-8",
    )
    return pkg


def _configure(ws: Path, plugin_dir: Path) -> None:
    ws.mkdir(parents=True, exist_ok=True)
    (ws / "voidcode.toml").write_text(
        dumps_toml(
            {
                "schema_version": 1,
                "model": {"model": "srp/test"},
                "policy": {"approval_mode": "yolo"},
                "providers": {"srp": {"api_key": "k", "base_url": "http://127.0.0.1:1"}},
                "plugins": {"search_rewind_provider": {"enabled": True, "path": str(plugin_dir)}},
            }
        ),
        encoding="utf-8",
    )


def test_fts5_cross_session_search_ranking_punctuation_archiving_pruning_and_cli(tmp_path: Path, capsys) -> None:
    plugin_dir = _write_scripted_plugin(tmp_path / "ext")
    ws = tmp_path / "ws"
    state = tmp_path / "state"
    _configure(ws, plugin_dir)

    with open_core(ws, state_dir=state) as core:
        prov, _owner = core.plugin_runtime._providers["srp"]
        mod = sys.modules[type(prov).__module__]
        from voidcode.sdk import ProviderTurnResult

        s1 = core.create_session("sess-webhook")
        mod.SCRIPT[:] = [ProviderTurnResult(output="Fixed ERR_SIG_CLOCK_SKEW_4192 in src/payments/webhook.py on port 9443.")]
        assert core.run("Investigate webhook signature failure", session_id=s1.session_id).status == "completed"

        s2 = core.create_session("sess-cjk")
        mod.SCRIPT[:] = [ProviderTurnResult(output="已完成数据库连接池优化与索引补齐。")]
        assert core.run("排查 SQLite 连接池锁冲突", session_id=s2.session_id).status == "completed"

        s3 = core.create_session("sess-archived")
        mod.SCRIPT[:] = [ProviderTurnResult(output="Archived webhook notes for ERR_SIG_CLOCK_SKEW_4192.")]
        assert core.run("Old webhook draft", session_id=s3.session_id).status == "completed"
        core.set_session_archived(s3.session_id, archived=True)

        # Punctuation / identifier query matches s1 cleanly without FTS5 syntax error; excludes archived by default.
        hits = core.search_sessions("ERR_SIG_CLOCK_SKEW_4192 src/payments/webhook.py")
        assert [h.session.session_id for h in hits] == ["sess-webhook"]
        assert "ERR_SIG_CLOCK_SKEW_4192" in hits[0].snippet

        # Including archived returns both webhook sessions.
        hits_all = core.search_sessions("ERR_SIG_CLOCK_SKEW_4192", include_archived=True)
        assert {h.session.session_id for h in hits_all} == {"sess-webhook", "sess-archived"}

        # CJK / unicode61 query works cleanly.
        cjk_hits = core.search_sessions("SQLite")
        assert [h.session.session_id for h in cjk_hits] == ["sess-cjk"]

        # LocalClient surfaces identical search results.
        client = CoreLocalClient(core, workspace=str(ws))
        client_hits = client.search_sessions("webhook")
        assert [h.session.session_id for h in client_hits] == ["sess-webhook"]

    # Offline CLI `voidcode session search` works without booting Core.
    code = cli_main(["--workspace", str(ws), "--state-dir", str(state), "session", "search", "ERR_SIG_CLOCK_SKEW_4192"])
    assert code == 0
    out = json.loads(capsys.readouterr().out)
    assert [item["session"]["session_id"] for item in out["hits"]] == ["sess-webhook"]

    # Pruning archived branch removes its FTS5 index rows too!
    prune_state_branch(state, workspace=str(ws.resolve()), session_id="sess-archived")
    after_prune = inspect_session_search(state / DATABASE_FILENAME, str(ws.resolve()), "ERR_SIG_CLOCK_SKEW_4192", include_archived=True)
    assert [h.session.session_id for h in after_prune] == ["sess-webhook"]


@pytest.mark.parametrize("scenario", ["archived", "foreign", "duplicate"])
def test_search_limit_counts_eligible_distinct_sessions(tmp_path: Path, scenario: str) -> None:
    workspace = tmp_path / "workspace"
    foreign = tmp_path / "foreign"
    workspace.mkdir()
    foreign.mkdir()
    state = tmp_path / "state"
    (workspace / "voidcode.toml").write_text(dumps_toml({"plugins": bundled_plugin_config()}))
    with open_core(workspace, state_dir=state) as core:
        revision = core.revision_id
        core.store.record_workspace_revision(str(foreign), revision)
        for sid, owner, messages in (
            ("active-one", workspace, 1),
            ("noisy", foreign if scenario == "foreign" else workspace, 250),
        ):
            core.store.create_session(sid, str(owner), revision)
            core.store.commit_staged(
                sid,
                run_id=f"run-{sid}",
                revision_id=revision,
                events=tuple(
                    EventDraft(EventType.USER_MESSAGE, "client", "user", {"content": "needlemarker", "eligible_owners": []}) for _ in range(messages)
                ),
                status=SessionStatus.IDLE,
            )
        if scenario == "archived":
            core.set_session_archived("noisy", archived=True)
        limit = 2 if scenario == "duplicate" else 1
        wanted = [("noisy", 250), ("active-one", 1)] if scenario == "duplicate" else [("active-one", 1)]
        local = CoreLocalClient(core, workspace=workspace)
        hits = local.search_sessions("needlemarker", limit=limit)
        assert [(hit.session.session_id, hit.match_sequence) for hit in hits] == wanted
        assert all(hit.snippet == "[needlemarker]" and hit.match_role == "user" for hit in hits)
        if scenario == "archived":
            assert [hit.session.session_id for hit in local.search_sessions("needlemarker", limit=2, include_archived=True)] == [
                "noisy",
                "active-one",
            ]
        if scenario == "foreign":
            assert [hit.session.session_id for hit in local.search_sessions("needlemarker", limit=2, include_archived=True)] == ["active-one"]

    # Same offline CLI used by a developer, from a separate cwd.
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "voidcode",
            "-C",
            str(workspace),
            "--state-dir",
            str(state),
            "session",
            "search",
            "needlemarker",
            "--limit",
            str(limit),
        ],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        timeout=20,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert [(hit["session"]["session_id"], hit["match_sequence"]) for hit in json.loads(result.stdout)["hits"]] == wanted

    if scenario == "duplicate":
        token = "search-fixture"
        app = create_core_app(workspace=workspace, state_dir=state, bearer_token=token)
        port = free_port()
        server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error"))
        worker = threading.Thread(target=server.run, daemon=True)
        worker.start()
        try:
            wait_for(lambda: server.started, what="isolated search RPC server")
            with CoreRpcClient(f"http://127.0.0.1:{port}", token=token) as client:
                assert client.search_sessions("needlemarker", limit=limit) == list(hits)
        finally:
            server.should_exit = True
            worker.join(timeout=10)
            assert not worker.is_alive()


def test_search_preserves_bm25_best_event_and_snippet(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / "voidcode.toml").write_text(dumps_toml({"plugins": bundled_plugin_config()}))
    with open_core(workspace, state_dir=tmp_path / "state") as core:
        revision = core.revision_id
        for sid, texts in (
            ("ranked-first", ("needlemarker needlemarker needlemarker best", "needlemarker " + "filler " * 100)),
            ("ranked-second", ("needlemarker " + "filler " * 5,)),
        ):
            core.store.create_session(sid, str(workspace), revision)
            core.store.commit_staged(
                sid,
                run_id=f"run-{sid}",
                revision_id=revision,
                events=tuple(EventDraft(EventType.USER_MESSAGE, "client", "user", {"content": text, "eligible_owners": []}) for text in texts),
                status=SessionStatus.IDLE,
            )
        hits = core.search_sessions("needlemarker", limit=2)
        assert [(hit.session.session_id, hit.match_sequence) for hit in hits] == [("ranked-first", 1), ("ranked-second", 1)]
        assert "best" in hits[0].snippet and "[needlemarker]" in hits[0].snippet


def test_rewind_carry_summary_projects_dynamic_system_note_without_perturbing_static_prefix(tmp_path: Path) -> None:
    plugin_dir = _write_scripted_plugin(tmp_path / "ext")
    ws = tmp_path / "ws"
    state = tmp_path / "state"
    _configure(ws, plugin_dir)

    with open_core(ws, state_dir=state) as core:
        prov, _owner = core.plugin_runtime._providers["srp"]
        mod = sys.modules[type(prov).__module__]
        from voidcode.sdk import ProviderTurnResult, ToolCall

        sess = core.create_session("branch-root")
        mod.REQUESTS.clear()
        mod.SCRIPT[:] = [ProviderTurnResult(output="Turn 1 done.")]
        assert core.run("Initial setup task", session_id=sess.session_id).status == "completed"

        # Turn 2 hits a dead end (failed read of missing config) before concluding.
        mod.SCRIPT[:] = [
            ProviderTurnResult(
                output="Trying legacy path",
                tool_calls=(ToolCall(tool_name="read", arguments={"path": "nonexistent_legacy.yaml"}, tool_call_id="bad-1"),),
            ),
            ProviderTurnResult(output="Dead end: nonexistent_legacy.yaml does not exist; use voidcode.toml instead."),
        ]
        assert core.run("Try loading nonexistent_legacy.yaml", session_id=sess.session_id).status == "completed"
        static_before = [m.content for m in mod.REQUESTS[-1].messages if m.role == "system" and m.cache_scope == "static"]

        # Rewind before turn 2 WITHOUT carry_summary -> zero branch_summary key, zero extra system message.
        plain_receipt = core.rewind_session(sess.session_id, new_session_id="fork-plain")
        assert plain_receipt.branch_summary is None
        plain_rewound = core.store.events(plain_receipt.session.session_id)[-1]
        assert "branch_summary" not in plain_rewound.payload
        assert transcript_entry(plain_rewound) is None

        # Rewind before turn 2 WITH carry_summary=True via outer projection -> deterministic summary carried into forked branch!
        branch_summary = prepare_branch_summary(core, sess.session_id, carry_summary=True)
        summary_receipt = core.rewind_session(sess.session_id, branch_summary=branch_summary, new_session_id="fork-summary")
        assert summary_receipt.branch_summary is not None
        assert "nonexistent_legacy.yaml" in summary_receipt.branch_summary
        assert "Dead ends / tool failures:" in summary_receipt.branch_summary

        rewound_ev = core.store.events(summary_receipt.session.session_id)[-1]
        assert rewound_ev.event_type == EventType.SESSION_REWOUND
        entry = transcript_entry(rewound_ev)
        assert entry is not None and isinstance(entry.content, ProviderMessage)
        assert entry.content.role == "system" and entry.content.cache_scope == "dynamic"

        # Running the forked session feeds the dynamic summary to the model while keeping static prefix byte-identical!
        mod.REQUESTS.clear()
        mod.SCRIPT[:] = [ProviderTurnResult(output="Skipped dead end and used voidcode.toml.")]
        res = core.run("Now load the real config", session_id=summary_receipt.session.session_id)
        assert res.status == "completed", res.error
        fork_req = mod.REQUESTS[-1]
        static_after = [m.content for m in fork_req.messages if m.role == "system" and m.cache_scope == "static"]
        assert static_after == static_before
        dynamic_system = [m.content or "" for m in fork_req.messages if m.role == "system" and m.cache_scope == "dynamic"]
        assert any("nonexistent_legacy.yaml" in msg and "abandoned branch" in msg for msg in dynamic_system)


def test_tool_completed_text_is_indexed_for_session_search(tmp_path: Path) -> None:
    plugin_dir = _write_scripted_plugin(tmp_path / "ext")
    ws = tmp_path / "ws"
    state = tmp_path / "state"
    _configure(ws, plugin_dir)
    (ws / "notes.txt").write_text("UNIQUE_TOOL_SYMBOL_987654\n", encoding="utf-8")

    with open_core(ws, state_dir=state) as core:
        prov, _owner = core.plugin_runtime._providers["srp"]
        mod = sys.modules[type(prov).__module__]
        from voidcode.sdk import ProviderTurnResult, ToolCall

        sess = core.create_session("sess-tool-search")
        mod.SCRIPT[:] = [
            ProviderTurnResult(
                output="Checking file.",
                tool_calls=(ToolCall(tool_name="read", arguments={"path": "notes.txt"}, tool_call_id="r-1"),),
            ),
            ProviderTurnResult(output="Done reading."),
        ]
        assert core.run("Inspect notes", session_id=sess.session_id).status == "completed"
        hits = core.search_sessions("UNIQUE_TOOL_SYMBOL_987654")
        assert [h.session.session_id for h in hits] == ["sess-tool-search"]
        assert hits[0].match_role == "tool"
