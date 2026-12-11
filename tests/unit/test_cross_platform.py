"""Cross-platform compatibility tests and static regression guards."""

from __future__ import annotations

import ast
import errno
import io
import os
import signal
import subprocess
import sys
import tempfile
import threading
from pathlib import Path

import psutil
import pytest

from voidcode.bootstrap import state_directory
from voidcode.capabilities.atomic_file import replace_file
from voidcode.capabilities.exec.shell_exec import shell_argv
from voidcode.capabilities.providers.native import trace as provider_trace
from voidcode.capabilities.worktrees import (
    _process_start_token,
    default_worktree_base,
    is_owner_alive,
)
from voidcode.core import artifacts as artifacts_mod
from voidcode.core import sandbox as sandbox_mod
from voidcode.core import workspace_lock
from voidcode.core.processes import _background as bg_mod
from voidcode.core.processes import _procfs as procfs_mod
from voidcode.plugins.hooks import hook_executor
from voidcode.tui import clipboard_image, themes


def test_worktrees_use_psutil_without_procfs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    token = _process_start_token(os.getpid())
    assert token == f"{psutil.Process(os.getpid()).create_time():.6f}"
    assert _process_start_token(0) is None
    assert _process_start_token(-1) is None
    assert _process_start_token(999_999_999) is None

    assert is_owner_alive(os.getpid(), token) is True
    assert is_owner_alive(999_999_999, None) is False

    class _ZombieProc:
        def is_running(self) -> bool:
            return True

        def status(self) -> str:
            return psutil.STATUS_ZOMBIE

    monkeypatch.setattr(psutil, "Process", lambda _pid: _ZombieProc())
    assert is_owner_alive(12345, None) is False

    monkeypatch.setenv("XDG_STATE_HOME", "")
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "win-local"))
    monkeypatch.setattr(sys, "platform", "win32")
    repo = tmp_path / "repo"
    repo.mkdir()
    assert default_worktree_base(repo).is_relative_to(tmp_path / "win-local" / "voidcode" / "worktrees")
    assert state_directory(repo).parent == (tmp_path / "win-local" / "voidcode")


def test_workspace_lease_posix_and_simulated_windows_msvcrt(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    ws = tmp_path / "workspace"
    ws.mkdir()

    with pytest.raises(NotADirectoryError):
        marker = tmp_path / "not-a-dir.txt"
        marker.write_text("x", encoding="utf-8")
        workspace_lock.acquire_workspace_lock(marker)

    # Real host POSIX (or current platform) exclusive lease & clean release.
    lease = workspace_lock.acquire_workspace_lock(ws)
    try:
        assert list(ws.iterdir()) == []
        with pytest.raises(RuntimeError, match="another process owns this workspace"):
            workspace_lock.acquire_workspace_lock(ws)
    finally:
        lease.release()
    with workspace_lock.workspace_lease(ws):
        assert list(ws.iterdir()) == []

    # Simulated Windows msvcrt locking path.
    locked_paths: set[int] = set()
    ops: list[tuple[int, int]] = []

    class _FakeMsvcrt:
        LK_NBLCK = 2
        LK_UNLCK = 0

        def locking(self, fd: int, mode: int, nbytes: int) -> None:
            assert nbytes == 1
            ops.append((fd, mode))
            dev_ino = os.fstat(fd).st_ino
            if mode == self.LK_NBLCK:
                if dev_ino in locked_paths:
                    raise PermissionError(errno.EACCES, "already locked")
                locked_paths.add(dev_ino)
            elif mode == self.LK_UNLCK:
                locked_paths.discard(dev_ino)

    fake_msvcrt = _FakeMsvcrt()
    local_app = tmp_path / "win-localappdata"
    monkeypatch.setenv("LOCALAPPDATA", str(local_app))
    monkeypatch.setattr(sys, "platform", "win32")
    real_import = workspace_lock.importlib.import_module
    monkeypatch.setattr(
        workspace_lock.importlib,
        "import_module",
        lambda name: fake_msvcrt if name == "msvcrt" else real_import(name),
    )

    win_lease = workspace_lock.acquire_workspace_lock(ws)
    try:
        assert list(ws.iterdir()) == []
        assert (local_app / "voidcode" / "locks").is_dir()
        with pytest.raises(RuntimeError, match="another process owns this workspace"):
            workspace_lock.acquire_workspace_lock(ws)
    finally:
        win_lease.release()

    assert any(mode == _FakeMsvcrt.LK_UNLCK for _, mode in ops)
    with workspace_lock.workspace_lease(ws):
        assert locked_paths

    # Symlink lock file target on Windows path must be refused.
    lock_files = list((local_app / "voidcode" / "locks").glob("*.lock"))
    assert len(lock_files) == 1
    decoy = tmp_path / "decoy.txt"
    decoy.write_text("safe", encoding="utf-8")
    lock_files[0].unlink()
    lock_files[0].symlink_to(decoy)
    with pytest.raises(OSError, match="symlink"):
        workspace_lock.acquire_workspace_lock(ws)
    assert decoy.read_text(encoding="utf-8") == "safe"


def test_atomic_file_trace_sandbox_and_artifacts_fallbacks(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    target = tmp_path / "cfg.toml"
    monkeypatch.delattr(os, "fchmod", raising=False)
    monkeypatch.delattr(errno, "ESTALE", raising=False)
    replace_file(target, b"first\n", expected_content=None)
    assert target.read_bytes() == b"first\n"
    replace_file(target, b"second\n", expected_content=b"first\n")
    assert target.read_bytes() == b"second\n"
    with pytest.raises(OSError, match="File changed since edit validation"):
        replace_file(target, b"third\n", expected_content=b"stale\n")

    # Provider trace: tempdir default + no O_NOFOLLOW/fchmod + symlink safety.
    monkeypatch.setenv("VOIDCODE_PROVIDER_TRACE", "1")
    monkeypatch.delenv("VOIDCODE_PROVIDER_TRACE_LOG", raising=False)
    fake_tmp = tmp_path / "tmp-root"
    fake_tmp.mkdir()
    monkeypatch.setattr(tempfile, "gettempdir", lambda: str(fake_tmp))
    monkeypatch.delattr(os, "O_NOFOLLOW", raising=False)
    provider_trace.write_provider_trace(request={"k": "v"}, response={"ok": True}, metadata={})
    trace_file = fake_tmp / "voidcode-provider-trace.jsonl"
    assert trace_file.is_file()

    # Sandbox scratch dir falls back to tempdir instead of '/tmp'.
    monkeypatch.delenv("XDG_RUNTIME_DIR", raising=False)
    assert Path(sandbox_mod.scratch_dir(str(tmp_path))).parent == fake_tmp

    # ArtifactStore._sync_directory is a safe no-op without O_DIRECTORY.
    monkeypatch.delattr(os, "O_DIRECTORY", raising=False)
    store = artifacts_mod.ArtifactStore(tmp_path / "artifacts")
    store._sync_directory()


def test_process_helpers_and_hooks_handle_non_posix_platforms(monkeypatch: pytest.MonkeyPatch) -> None:
    actions: list[tuple[int | str, str]] = []

    class _FakeChild:
        def __init__(self, pid: int) -> None:
            self.pid = pid

        def terminate(self) -> None:
            actions.append((self.pid, "terminate"))

        def kill(self) -> None:
            actions.append((self.pid, "kill"))

    class _FakeRootProc(_FakeChild):
        def children(self, *, recursive: bool = False) -> list[_FakeChild]:
            assert recursive is True
            return [_FakeChild(201), _FakeChild(202)]

    class _FakePopen(subprocess.Popen[bytes]):
        def __init__(self) -> None:
            self.pid = 200

        def send_signal(self, sig: int) -> None:
            actions.append(("popen", f"sig:{sig}"))

        def terminate(self) -> None:
            actions.append(("popen", "terminate"))

        def kill(self) -> None:
            actions.append(("popen", "kill"))

        def wait(self, timeout: float | None = None) -> int:
            return 0

    monkeypatch.setattr(os, "name", "nt")
    monkeypatch.delattr(signal, "SIGKILL", raising=False)
    monkeypatch.delattr(os, "killpg", raising=False)
    monkeypatch.setattr(procfs_mod.psutil, "Process", lambda pid: _FakeRootProc(pid))
    monkeypatch.setattr(hook_executor.psutil, "Process", lambda pid: _FakeRootProc(pid))

    fake_popen = _FakePopen()
    procfs_mod._kill_group(fake_popen, force=False)
    procfs_mod._kill_group(fake_popen, force=True)
    assert (202, "terminate") in actions and (201, "terminate") in actions and ("popen", "terminate") in actions
    assert (202, "kill") in actions and (201, "kill") in actions and ("popen", "kill") in actions

    actions.clear()
    hook_executor._kill_process_group(fake_popen)
    assert (202, "kill") in actions and (201, "kill") in actions and ("popen", "kill") in actions

    # Chunked blocking stdin fallback for Windows handles bounded write & broken pipe cleanly.
    read_fd, write_fd = os.pipe()
    try:
        with os.fdopen(write_fd, "wb") as write_pipe:
            accepted = bg_mod._write_blocking_bounded(
                "proc-1",
                write_pipe,
                b"hello windows",
                deadline=bg_mod.time.monotonic() + 2.0,
                cancel_event=threading.Event(),
            )
            assert accepted == len(b"hello windows")
        with os.fdopen(read_fd, "rb") as read_pipe:
            assert read_pipe.read() == b"hello windows"
    finally:
        for fd in (read_fd, write_fd):
            try:
                os.close(fd)
            except OSError:
                pass

    class _DeadPipe(io.BytesIO):
        def write(self, _b: object) -> int:
            raise BrokenPipeError("pipe closed")

    with pytest.raises(ValueError, match="not reading its stdin"):
        bg_mod._write_blocking_bounded(
            "proc-dead",
            _DeadPipe(),
            b"data",
            deadline=bg_mod.time.monotonic() + 1.0,
            cancel_event=threading.Event(),
        )


def test_shell_argv_themes_and_macos_clipboard_portability(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(os, "name", "posix")
    monkeypatch.setattr(sys, "platform", "linux")
    assert shell_argv("echo hi") == ["/bin/sh", "-c", "echo hi"]

    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setenv("COMSPEC", r"C:\Windows\System32\cmd.exe")
    assert shell_argv("echo hi") == [r"C:\Windows\System32\cmd.exe", "/c", "echo hi"]
    monkeypatch.delenv("COMSPEC", raising=False)
    assert shell_argv("echo hi") == ["cmd.exe", "/c", "echo hi"]

    monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)
    monkeypatch.setenv("APPDATA", str(tmp_path / "Roaming"))
    assert themes.default_themes_dir() == tmp_path / "Roaming" / "voidcode" / "themes"

    # macOS pngpaste backend selection.
    fake_png = (
        b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01\x08\x02\x00\x00\x00\x90wS\xde"
        b"\x00\x00\x00\x0cIDATx\x9cc```\x00\x00\x00\x04\x00\x01\xf6\x178U\x00\x00\x00\x00IEND\xaeB`\x82"
    )
    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.delenv("WAYLAND_DISPLAY", raising=False)
    monkeypatch.delenv("DISPLAY", raising=False)
    monkeypatch.setattr(clipboard_image.shutil, "which", lambda name: "/opt/homebrew/bin/pngpaste" if name == "pngpaste" else None)
    calls: list[tuple[str, ...]] = []

    def fake_cmd(argv: tuple[str, ...]) -> subprocess.CompletedProcess[bytes]:
        calls.append(tuple(argv))
        return subprocess.CompletedProcess(argv, 0, stdout=fake_png, stderr=b"")

    monkeypatch.setattr(clipboard_image, "_command", fake_cmd)
    img = clipboard_image.read_clipboard_image()
    assert calls == [("pngpaste", "-")]
    assert img.attachment.media_type == "image/png"


def test_no_unguarded_posix_only_constructs_in_src() -> None:
    src_root = Path(__file__).resolve().parents[2] / "src" / "voidcode"
    forbidden_top_level_imports = {"fcntl", "termios", "tty", "pty", "pwd", "grp"}
    forbidden_bare_attrs = {
        ("signal", "SIGKILL"),
        ("os", "killpg"),
        ("os", "getpgid"),
        ("os", "getpgrp"),
        ("os", "O_DIRECTORY"),
        ("os", "O_NOFOLLOW"),
        ("os", "fchmod"),
    }
    top_level_violations: list[str] = []
    proc_violations: list[str] = []
    bare_attr_violations: list[str] = []

    for path in sorted(src_root.rglob("*.py")):
        rel = path.relative_to(src_root).as_posix()
        text = path.read_text(encoding="utf-8")
        if "/proc/" in text:
            proc_violations.append(rel)
        tree = ast.parse(text, filename=rel)
        for node in tree.body:
            if isinstance(node, ast.Import):
                for alias in node.names:
                    if alias.name.split(".")[0] in forbidden_top_level_imports:
                        top_level_violations.append(f"{rel}:{node.lineno}:{alias.name}")
            elif isinstance(node, ast.ImportFrom) and node.module is not None:
                if node.module.split(".")[0] in forbidden_top_level_imports:
                    top_level_violations.append(f"{rel}:{node.lineno}:{node.module}")
        for node in ast.walk(tree):
            if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name):
                pair = (node.value.id, node.attr)
                if pair in forbidden_bare_attrs:
                    bare_attr_violations.append(f"{rel}:{node.lineno}:{pair[0]}.{pair[1]}")

    assert top_level_violations == []
    assert proc_violations == []
    assert bare_attr_violations == []
