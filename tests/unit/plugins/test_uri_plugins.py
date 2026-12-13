"""End-to-end URI plugin tests: git:// (review), archive://, and sqlite:// through files read."""

from __future__ import annotations

import io
import sqlite3
import subprocess
import tarfile
import zipfile
from contextlib import contextmanager
from pathlib import Path

from tests.fixtures.core_factory import readonly_services
from voidcode.core.plugins import PluginRuntime, PluginSource
from voidcode.core.storage.store import SqliteStore
from voidcode.sdk.invocation import ToolContext
from voidcode.sdk.resources import ResourceEnumRequest
from voidcode.sdk.tools import ToolCall, ToolFailure, ToolSuccess

FILES_ROOT = Path("src/voidcode/plugins/files").resolve()
REVIEW_ROOT = Path("src/voidcode/plugins/review").resolve()
ARCHIVE_ROOT = Path("src/voidcode/plugins/archive").resolve()
SQLITE_ROOT = Path("src/voidcode/plugins/sqlite").resolve()


def _init_git_repo(repo: Path) -> str:
    subprocess.run(["git", "init"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "Test User"], cwd=repo, check=True, capture_output=True)
    (repo / "src").mkdir()
    (repo / "src" / "hello.py").write_text("print('v1')\n", encoding="utf-8")
    subprocess.run(["git", "add", "src/hello.py"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "initial commit"], cwd=repo, check=True, capture_output=True)
    sha = subprocess.run(["git", "rev-parse", "HEAD"], cwd=repo, check=True, capture_output=True, text=True).stdout.strip()
    (repo / "src" / "hello.py").write_text("print('v2')\n", encoding="utf-8")
    (repo / ".env").write_text("SECRET_KEY=topsecret\n", encoding="utf-8")
    return sha


@contextmanager
def _open_runtime(tmp_path: Path, workspace: Path, *, plugins: tuple[PluginSource, ...], session_id: str):
    with SqliteStore(tmp_path / "store.db") as store:
        revision = store.put_revision({"uri": "test"})
        store.record_workspace_revision(str(workspace), revision)
        store.create_session(session_id, str(workspace), revision)
        with PluginRuntime(
            plugins,
            workspace=workspace,
            revision_id=revision,
            store=store,
            artifacts_dir=tmp_path / "artifacts",
        ) as runtime:
            context = ToolContext(
                workspace=workspace,
                session_id=session_id,
                run_id="run-1",
                invocation_id="inv-1",
                revision_id=revision,
                actor="model",
            )
            yield runtime, context


def _read(runtime: PluginRuntime, context: ToolContext, path: str, **kwargs: object):
    return runtime.invoke(ToolCall(tool_name="read", arguments={"path": path, **kwargs}), context=context).result


def test_review_plugin_exposes_git_uri_reader_with_secret_and_ref_guards(tmp_path: Path) -> None:
    workspace = tmp_path / "repo"
    workspace.mkdir()
    sha = _init_git_repo(workspace)

    sources = (
        PluginSource(root=FILES_ROOT, plugin_id="files", config={}),
        PluginSource(root=REVIEW_ROOT, plugin_id="review", config={}),
    )
    with _open_runtime(tmp_path, workspace, plugins=sources, session_id="sess-git") as (runtime, ctx):
        with readonly_services(runtime, ctx, owner="files") as (_, services):
            enum_page = services.enumerate_resource(ResourceEnumRequest(uri="git://status"))
        assert enum_page is not None
        assert [entry.uri for entry in enum_page.entries] == ["git://status", "git://diff", "git://log"]

        status = _read(runtime, ctx, "git://status")
        assert isinstance(status, ToolSuccess)
        assert "hello.py" in status.output.text
        assert ".env" not in status.output.text
        assert "Omitted 1 likely secret" in status.output.text

        diff = _read(runtime, ctx, "git://diff")
        assert isinstance(diff, ToolSuccess)
        assert "-print('v1')" in diff.output.text
        assert "+print('v2')" in diff.output.text
        assert "SECRET_KEY" not in diff.output.text

        log = _read(runtime, ctx, "git://log")
        assert isinstance(log, ToolSuccess)
        assert "initial commit" in log.output.text

        shown = _read(runtime, ctx, f"git://show/{sha}")
        assert isinstance(shown, ToolSuccess)
        assert "print('v1')" in shown.output.text

        blob = _read(runtime, ctx, f"git://blob/{sha}/src/hello.py")
        assert isinstance(blob, ToolSuccess)
        assert "print('v1')" in blob.output.text

        bad_flag = _read(runtime, ctx, "git://show/--output=/tmp/evil")
        assert isinstance(bad_flag, ToolFailure)
        assert bad_flag.diagnostics is not None and bad_flag.diagnostics.details["reason"] == "invalid_arguments"

        secret_blob = _read(runtime, ctx, f"git://blob/{sha}/.env")
        assert isinstance(secret_blob, ToolFailure)
        assert secret_blob.diagnostics is not None and secret_blob.diagnostics.details["reason"] == "resource_access_denied"


def test_archive_plugin_lists_and_reads_members_with_bomb_and_traversal_guards(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    zip_path = workspace / "bundle.zip"
    with zipfile.ZipFile(zip_path, "w") as zf:
        zf.writestr("src/app.py", "def main():\n    return 'ok'\n")
        zf.writestr("assets/blob.bin", b"\x00\x01\x02\x03")
        zf.writestr("huge.txt", b"a" * (600 * 1024))

    tar_path = workspace / "bundle.tar.gz"
    with tarfile.open(tar_path, "w:gz") as tf:
        payload = b"hello tar\nline 2\n"
        info = tarfile.TarInfo("notes.txt")
        info.size = len(payload)
        tf.addfile(info, io.BytesIO(payload))
        sym = tarfile.TarInfo("link.txt")
        sym.type = tarfile.SYMTYPE
        sym.linkname = "/etc/passwd"
        tf.addfile(sym)

    sources = (
        PluginSource(root=FILES_ROOT, plugin_id="files", config={}),
        PluginSource(root=ARCHIVE_ROOT, plugin_id="archive", config={}),
    )
    with _open_runtime(tmp_path, workspace, plugins=sources, session_id="sess-arc") as (runtime, ctx):
        listed = _read(runtime, ctx, "archive://bundle.zip")
        assert isinstance(listed, ToolSuccess)
        assert "src/app.py" in listed.output.text

        member = _read(runtime, ctx, "archive://bundle.zip!src/app.py")
        assert isinstance(member, ToolSuccess)
        assert "return 'ok'" in member.output.text

        tar_member = _read(runtime, ctx, "archive://bundle.tar.gz!notes.txt")
        assert isinstance(tar_member, ToolSuccess)
        assert "hello tar" in tar_member.output.text

        sym_res = _read(runtime, ctx, "archive://bundle.tar.gz!link.txt")
        assert isinstance(sym_res, ToolFailure)
        assert sym_res.diagnostics is not None and sym_res.diagnostics.details["reason"] == "resource_access_denied"

        too_big = _read(runtime, ctx, "archive://bundle.zip!huge.txt")
        assert isinstance(too_big, ToolFailure)
        assert too_big.diagnostics is not None and too_big.diagnostics.details["reason"] == "invalid_arguments"

        traversal = _read(runtime, ctx, "archive://bundle.zip!../secret.txt")
        assert isinstance(traversal, ToolFailure)

        binary = _read(runtime, ctx, "archive://bundle.zip!assets/blob.bin")
        assert isinstance(binary, ToolFailure)


def test_sqlite_plugin_reads_schema_and_table_pages_readonly(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    db_path = workspace / "app.db"
    conn = sqlite3.connect(db_path)
    try:
        conn.execute("CREATE TABLE items (id INTEGER PRIMARY KEY, name TEXT)")
        conn.executemany("INSERT INTO items (id, name) VALUES (?, ?)", [(1, "alpha"), (2, "beta"), (3, "gamma")])
        conn.commit()
    finally:
        conn.close()

    sources = (
        PluginSource(root=FILES_ROOT, plugin_id="files", config={}),
        PluginSource(root=SQLITE_ROOT, plugin_id="sqlite", config={}),
    )
    with _open_runtime(tmp_path, workspace, plugins=sources, session_id="sess-sql") as (runtime, ctx):
        schema = _read(runtime, ctx, "sqlite://app.db")
        assert isinstance(schema, ToolSuccess)
        assert "[table] items" in schema.output.text

        rows = _read(runtime, ctx, "sqlite://app.db/items", offset=2, limit=2)
        assert isinstance(rows, ToolSuccess)
        assert "id\tname" in rows.output.text
        assert "2\tbeta" in rows.output.text
        assert "3\tgamma" in rows.output.text
        assert "1\talpha" not in rows.output.text

        missing = _read(runtime, ctx, "sqlite://app.db/missing")
        assert isinstance(missing, ToolFailure)
        assert missing.diagnostics is not None and missing.diagnostics.details["reason"] == "target_not_found"


def test_disabled_uri_plugins_stay_unavailable(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    sources = (PluginSource(root=FILES_ROOT, plugin_id="files", config={}),)
    with _open_runtime(tmp_path, workspace, plugins=sources, session_id="sess-off") as (runtime, ctx):
        for uri in ("git://status", "archive://a.zip", "sqlite://a.db"):
            res = _read(runtime, ctx, uri)
            assert isinstance(res, ToolFailure)
            assert res.diagnostics is not None and res.diagnostics.details["reason"] == "unsupported_resource_uri"
