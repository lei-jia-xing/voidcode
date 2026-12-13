"""OpenSSH subprocess execution with BatchMode, ControlMaster lifecycle, and cancellation."""

from __future__ import annotations

import os
import shlex
import signal
import stat
import subprocess
import tempfile
import threading
import time
from concurrent.futures import CancelledError
from dataclasses import dataclass
from pathlib import Path
from typing import IO
from uuid import uuid4

from voidcode.sdk.provider import ProviderAbortSignal, subscribe_abort

from .config import SshHostConfig, SshPluginConfig


@dataclass(frozen=True, slots=True)
class SshRunResult:
    """Bounded outcome of one OpenSSH invocation."""

    exit_code: int
    stdout: bytes
    stderr: bytes
    duration_ms: int
    stdout_truncated: bool = False
    stderr_truncated: bool = False


def _ensure_control_dir() -> Path | None:
    """Return a private 0700 directory for ControlMaster sockets, or None if unavailable."""
    uid = os.getuid() if hasattr(os, "getuid") else 0
    candidate = Path(tempfile.gettempdir()) / f"voidcode-ssh-{uid}"
    try:
        candidate.mkdir(mode=0o700, exist_ok=True)
        info = candidate.lstat()
        if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
            return None
        if hasattr(os, "getuid") and info.st_uid != uid:
            return None
        os.chmod(candidate, 0o700)
        return candidate
    except OSError:
        return None


class SshSessionPool:
    """Per-plugin-instance ControlMaster scope with clean shutdown teardown."""

    def __init__(self, plugin_cfg: SshPluginConfig) -> None:
        self._plugin_cfg = plugin_cfg
        self._instance_id = uuid4().hex[:8]
        self._lock = threading.Lock()
        self._touched: set[SshHostConfig] = set()

    def control_path_pattern(self) -> Path | None:
        if self._plugin_cfg.control_persist <= 0:
            return None
        control_dir = _ensure_control_dir()
        if control_dir is None:
            return None
        return control_dir / f"cm-{self._instance_id}-%C"

    def record_host(self, host_cfg: SshHostConfig) -> None:
        if self._plugin_cfg.control_persist <= 0:
            return
        with self._lock:
            self._touched.add(host_cfg)

    def close(self) -> None:
        """Ask every ControlMaster opened by this plugin instance to exit cleanly."""
        control_path = self.control_path_pattern()
        with self._lock:
            hosts = tuple(self._touched)
            self._touched.clear()
        if control_path is None or not hosts:
            return
        for host_cfg in hosts:
            argv = [
                self._plugin_cfg.ssh_binary,
                "-O",
                "exit",
                "-o",
                "BatchMode=yes",
                "-o",
                f"ControlPath={control_path}",
            ]
            if host_cfg.port is not None:
                argv.extend(["-p", str(host_cfg.port)])
            argv.extend(["--", host_cfg.destination])
            try:
                subprocess.run(argv, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=3, check=False)
            except OSError, subprocess.SubprocessError:
                continue


def build_ssh_argv(
    plugin_cfg: SshPluginConfig,
    host_cfg: SshHostConfig,
    remote_command: str,
    *,
    control_path: Path | None = None,
) -> tuple[str, ...]:
    """Build deterministic non-interactive OpenSSH command arguments."""
    argv: list[str] = [
        plugin_cfg.ssh_binary,
        "-T",
        "-o",
        "BatchMode=yes",
        "-o",
        f"ConnectTimeout={host_cfg.connect_timeout}",
    ]
    if plugin_cfg.control_persist > 0:
        resolved_control = control_path
        if resolved_control is None:
            control_dir = _ensure_control_dir()
            if control_dir is not None:
                resolved_control = control_dir / "cm-%C"
        if resolved_control is not None:
            argv.extend(
                [
                    "-o",
                    "ControlMaster=auto",
                    "-o",
                    f"ControlPersist={plugin_cfg.control_persist}",
                    "-o",
                    f"ControlPath={resolved_control}",
                ]
            )
    if host_cfg.port is not None:
        argv.extend(["-p", str(host_cfg.port)])
    if host_cfg.identity_file is not None:
        argv.extend(["-i", host_cfg.identity_file, "-o", "IdentitiesOnly=yes"])
    if host_cfg.known_hosts_file is not None:
        argv.extend(["-o", f"UserKnownHostsFile={host_cfg.known_hosts_file}"])
    argv.extend(["--", host_cfg.destination, remote_command])
    return tuple(argv)


def wrap_remote_cwd(command: str, cwd: str | None) -> str:
    """Prefix a remote shell command with a safely quoted literal directory change."""
    if not cwd:
        return command
    return f"cd -- {shlex.quote(cwd)} && ({command})"


def _drain_stream(stream: IO[bytes] | None, limit: int, out: bytearray, truncated_flag: list[bool]) -> None:
    if stream is None:
        return
    try:
        while True:
            chunk = stream.read(16384)
            if not chunk:
                break
            remaining = limit - len(out)
            if remaining > 0:
                out.extend(chunk[:remaining])
            if len(chunk) > remaining:
                truncated_flag[0] = True
    except OSError:
        pass


def _terminate_process(proc: subprocess.Popen[bytes]) -> None:
    killpg = getattr(os, "killpg", None)
    sigkill = getattr(signal, "SIGKILL", None)
    try:
        if callable(killpg) and isinstance(sigkill, int):
            killpg(proc.pid, sigkill)
        else:
            proc.kill()
    except OSError:
        try:
            proc.kill()
        except OSError:
            pass
    try:
        proc.wait(timeout=2)
    except OSError, subprocess.TimeoutExpired:
        pass


def run_ssh_command(
    plugin_cfg: SshPluginConfig,
    host_cfg: SshHostConfig,
    remote_command: str,
    *,
    timeout: int,
    max_output_bytes: int,
    abort_signal: ProviderAbortSignal | None = None,
    pool: SshSessionPool | None = None,
) -> SshRunResult:
    """Execute one remote command over OpenSSH with bounded capture and abort handling."""
    if abort_signal is not None and abort_signal.cancelled:
        raise CancelledError("SSH command cancelled before start")

    control_path = pool.control_path_pattern() if pool is not None else None
    argv = build_ssh_argv(plugin_cfg, host_cfg, remote_command, control_path=control_path)
    started = time.monotonic()
    deadline = started + timeout
    try:
        proc = subprocess.Popen(
            argv,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            start_new_session=os.name != "nt",
        )
    except FileNotFoundError as exc:
        raise FileNotFoundError(f"OpenSSH binary {plugin_cfg.ssh_binary!r} was not found on PATH") from exc

    if pool is not None:
        pool.record_host(host_cfg)

    stdout_buf = bytearray()
    stderr_buf = bytearray()
    stdout_trunc = [False]
    stderr_trunc = [False]
    t_out = threading.Thread(target=_drain_stream, args=(proc.stdout, max_output_bytes, stdout_buf, stdout_trunc), daemon=True)
    t_err = threading.Thread(target=_drain_stream, args=(proc.stderr, max_output_bytes, stderr_buf, stderr_trunc), daemon=True)
    t_out.start()
    t_err.start()

    unsub = subscribe_abort(abort_signal, lambda: _terminate_process(proc))
    try:
        while proc.poll() is None:
            if abort_signal is not None and abort_signal.cancelled:
                _terminate_process(proc)
                raise CancelledError("SSH command cancelled")
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                _terminate_process(proc)
                raise TimeoutError(f"SSH command timed out after {timeout}s")
            try:
                proc.wait(timeout=min(0.05, remaining))
            except subprocess.TimeoutExpired:
                continue
        if abort_signal is not None and abort_signal.cancelled:
            raise CancelledError("SSH command cancelled")
    finally:
        unsub()
        if proc.poll() is None:
            _terminate_process(proc)
        t_out.join(timeout=1.0)
        t_err.join(timeout=1.0)
        for pipe in (proc.stdout, proc.stderr):
            if pipe is not None:
                try:
                    pipe.close()
                except OSError:
                    pass

    duration_ms = max(0, int((time.monotonic() - started) * 1000))
    return SshRunResult(
        exit_code=0 if proc.returncode is None else int(proc.returncode),
        stdout=bytes(stdout_buf),
        stderr=bytes(stderr_buf),
        duration_ms=duration_ms,
        stdout_truncated=stdout_trunc[0],
        stderr_truncated=stderr_trunc[0],
    )
