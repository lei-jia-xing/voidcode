"""Verification tests for Milestone 4 contract closures, Windows compatibility, optional bundling, and CLI adopt."""

from __future__ import annotations

import gzip
import json
import sqlite3
import zipfile
from pathlib import Path

import httpx
import pytest

from tests.fixtures.core_factory import bundled_plugin_config, discard_core, open_core_for_test, register_core
from voidcode.bootstrap import BUNDLED_PLUGIN_IDS, OPTIONAL_BUNDLED_PLUGIN_IDS, bundled_sources, merged_entries, open_core
from voidcode.cli import main as cli_main
from voidcode.config import Config, SandboxConfig, dumps_toml, parse_config
from voidcode.core.sandbox import ENV_BASELINE_KEYS
from voidcode.plugins.eval import create_plugin as create_eval_plugin
from voidcode.plugins.eval import prepare_eval_deactivation
from voidcode.plugins.mcp import create_plugin as create_mcp_plugin
from voidcode.plugins.mcp import prepare_mcp_deactivation
from voidcode.plugins.web.web_search import MAX_SEARCH_RESPONSE_BYTES, _decode_json


def test_eval_and_mcp_declare_prepare_deactivate_and_validate_cleanly() -> None:
    eval_plugin = create_eval_plugin({"providers": {}})
    mcp_plugin = create_mcp_plugin({"providers": {}})
    assert eval_plugin.prepare_deactivate is prepare_eval_deactivation
    assert mcp_plugin.prepare_deactivate is prepare_mcp_deactivation

    assert prepare_eval_deactivation({}, "session", "s", None) == {"namespaces": {}}
    assert prepare_eval_deactivation({"namespaces": {"default": {"x": 42}}}, "session", "s", None) == {"namespaces": {"default": {"x": 42}}}
    with pytest.raises(ValueError, match="malformed namespaces"):
        prepare_eval_deactivation({"namespaces": "bad"}, "session", "s", None)

    assert (
        prepare_mcp_deactivation(
            {
                "schema_version": 1,
                "configuration_digest": "abc",
                "surface_artifact": {"sha256": "deadbeef", "bytes": 10, "media_type": "application/json"},
            },
            "session",
            "s",
            None,
        )
        == {}
    )


def test_optional_bundled_archive_and_sqlite_plugins_default_disabled_and_opt_in(tmp_path: Path) -> None:
    assert OPTIONAL_BUNDLED_PLUGIN_IDS == ("archive", "sqlite", "ssh")
    sources = bundled_sources()
    assert set(sources) == set(BUNDLED_PLUGIN_IDS) | set(OPTIONAL_BUNDLED_PLUGIN_IDS)

    defaults = merged_entries(Config(), sources)
    assert defaults["archive"].enabled is False
    assert defaults["sqlite"].enabled is False
    assert defaults["ssh"].enabled is False
    assert defaults["files"].enabled is True

    # Default open_core does NOT admit archive:// or sqlite:// readers.
    ws_default = tmp_path / "ws-default"
    ws_default.mkdir()
    core_default = open_core_for_test(ws_default)
    default_schemes = {cap.scheme for cap in core_default.plugin_runtime.resource_capabilities()}
    assert "archive" not in default_schemes
    assert "sqlite" not in default_schemes

    # Enabling archive & sqlite in voidcode.toml works without explicit path overrides.
    ws_opt = tmp_path / "ws-opt"
    ws_opt.mkdir()
    with zipfile.ZipFile(ws_opt / "demo.zip", "w") as zf:
        zf.writestr("hello.txt", "hello-from-zip\n")
    with sqlite3.connect(ws_opt / "demo.db") as conn:
        conn.execute("CREATE TABLE items (name TEXT)")
        conn.execute("INSERT INTO items VALUES ('ok')")
        conn.commit()
    cfg = {
        "schema_version": 1,
        "plugins": {
            "archive": {"enabled": True},
            "sqlite": {"enabled": True},
        },
    }
    (ws_opt / "voidcode.toml").write_text(dumps_toml(cfg), encoding="utf-8")
    core_opt = register_core(open_core(ws_opt, state_dir=tmp_path / "state-opt"))
    try:
        opt_schemes = {cap.scheme for cap in core_opt.plugin_runtime.resource_capabilities()}
        assert "archive" in opt_schemes
        assert "sqlite" in opt_schemes
    finally:
        core_opt.close()
        discard_core(core_opt)


def test_web_search_decode_json_caps_incremental_gzip_bomb() -> None:
    # A small compressed payload inflating cleanly past MAX_SEARCH_RESPONSE_BYTES must fail bounded.
    oversized = json.dumps({"results": [{"url": "https://example.com", "content": "A" * (MAX_SEARCH_RESPONSE_BYTES + 2048)}]}).encode("utf-8")
    gz_bomb = gzip.compress(oversized)
    assert len(gz_bomb) < MAX_SEARCH_RESPONSE_BYTES

    class _StreamingGzipResponse(httpx.BaseTransport):
        def handle_request(self, request: httpx.Request) -> httpx.Response:
            _ = request
            return httpx.Response(
                200,
                headers={"content-encoding": "gzip"},
                stream=httpx.ByteStream(gz_bomb),
            )

    with httpx.Client(transport=_StreamingGzipResponse()) as client:
        with client.stream("GET", "https://search.example/api") as resp:
            decoded, error = _decode_json(resp, "tavily", lambda: False)
    assert decoded is None
    assert error is not None and f"{MAX_SEARCH_RESPONSE_BYTES}-byte limit" in error

    valid_gz = gzip.compress(b'{"results": [{"url": "https://example.com"}]}')

    class _StreamingValidGzip(httpx.BaseTransport):
        def handle_request(self, request: httpx.Request) -> httpx.Response:
            _ = request
            return httpx.Response(200, headers={"content-encoding": "gzip"}, stream=httpx.ByteStream(valid_gz))

    with httpx.Client(transport=_StreamingValidGzip()) as client:
        with client.stream("GET", "https://search.example/api") as resp:
            ok_data, ok_err = _decode_json(resp, "tavily", lambda: False)
    assert ok_err is None and ok_data == {"results": [{"url": "https://example.com"}]}


def test_windows_sandbox_paths_and_env_baseline_validation() -> None:
    cfg_win = parse_config(
        {
            "schema_version": 1,
            "sandbox": {
                "mode": "workspace-write",
                "writable_roots": ["C:\\Users\\dev\\cache", "D:/tmp/work", "/var/tmp/posix"],
            },
        }
    )
    sandbox = cfg_win.sandbox
    assert sandbox is not None
    assert sandbox.writable_roots == ("C:\\Users\\dev\\cache", "D:/tmp/work", "/var/tmp/posix")

    for bad_root in ("relative/path", "C:drive_relative", "\\\\server\\share", "//weird/unc", "", "/bad\0path"):
        with pytest.raises(ValueError, match="absolute paths"):
            SandboxConfig(mode="workspace-write", writable_roots=(bad_root,))  # type: ignore[arg-type]

    for win_key in ("SYSTEMROOT", "COMSPEC", "USERPROFILE", "LOCALAPPDATA", "APPDATA", "TEMP", "TMP", "PATHEXT", "WINDIR"):
        assert win_key in ENV_BASELINE_KEYS


def test_cli_adopt_exposes_adopt_generation_cleanly(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    workspace = tmp_path / "ws-adopt"
    workspace.mkdir()
    state_dir = tmp_path / "state-adopt"
    (workspace / "voidcode.toml").write_text(
        dumps_toml({"schema_version": 1, "plugins": bundled_plugin_config()}),
        encoding="utf-8",
    )
    with open_core(workspace, state_dir=state_dir) as core:
        sess = core.create_session("adopt-sess")
        initial_rev = core.revision_id

    capsys.readouterr()
    rc = cli_main(["--workspace", str(workspace), "--state-dir", str(state_dir), "state", "adopt", "--session", sess.session_id])
    captured = capsys.readouterr()
    assert rc == 0
    report = json.loads(captured.out)
    assert report["from_revision_id"] == initial_rev
    assert isinstance(report["to_revision_id"], str) and report["to_revision_id"] != initial_rev
