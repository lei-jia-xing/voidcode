"""OpenSSH subprocess execution with BatchMode, ControlMaster multiplexing, and cancellation."""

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

from voidcode.sdk.provider import ProviderAbortSignal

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


def build_ssh_argv(
    plugin_cfg: SshPluginConfig,
    host_cfg: SshHostConfig,
    remote_command: str,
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
        control_dir = _ensure_control_dir()
        if control_dir is not None:
            argv.extend(
                [
                    "-o",
                    "ControlMaster=auto",
                    "-o",
                    f"ControlPersist={plugin_cfg.control_persist}",
                    "-o",
                    f"ControlPath={control_dir / 'cm-%C'}",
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
    """Prefix a remote shell command with a safely quoted directory change."""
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
    try:
        os.killpg(proc.pid, signal.SIGKILL)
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
) -> SshRunResult:
    """Execute one remote command over OpenSSH with bounded capture and abort handling."""
    if abort_signal is not None and abort_signal.cancelled:
        raise CancelledError("SSH command cancelled before start")

    argv = build_ssh_argv(plugin_cfg, host_cfg, remote_command)
    started = time.monotonic()
    deadline = started + timeout
    try:
        proc = subprocess.Popen(
            argv,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            start_new_session=True,
        )
    except FileNotFoundError as exc:
        raise FileNotFoundError(f"OpenSSH binary {plugin_cfg.ssh_binary!r} was not found on PATH") from exc

    stdout_buf = bytearray()
    stderr_buf = bytearray()
    stdout_trunc = [False]
    stderr_trunc = [False]
    t_out = threading.Thread(target=_drain_stream, args=(proc.stdout, max_output_bytes, stdout_buf, stdout_trunc), daemon=True)
    t_err = threading.Thread(target=_drain_stream, args=(proc.stderr, max_output_bytes, stderr_buf, stderr_trunc), daemon=True)
    t_out.start()
    t_err.start()

    try:
        while proc.poll() is None:
            if abort_signal is not None and abort_signal.cancelled:
                _terminate_process(proc)
                raise CancelledError("SSH command cancelled")
            if time.monotonic() >= deadline:
                _terminate_process(proc)
                raise TimeoutError(f"SSH command timed out after {timeout}s")
            time.sleep(0.05)
    finally:
        if proc.poll() is None:
            _terminate_process(proc)
        t_out.join(timeout=1.0)
        t_err.join(timeout=1.0)

    duration_ms = max(0, int((time.monotonic() - started) * 1000))
    return SshRunResult(
        exit_code=int(proc.returncode or 0),
        stdout=bytes(stdout_buf),
        stderr=bytes(stderr_buf),
        duration_ms=duration_ms,
        stdout_truncated=stdout_trunc[0],
        stderr_truncated=stderr_trunc[0],
    )
