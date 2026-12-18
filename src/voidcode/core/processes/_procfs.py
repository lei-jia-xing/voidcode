"""Cross-platform process inspection and process-group signaling via ``psutil``."""

from __future__ import annotations

import os
import signal
import subprocess
import time
from contextlib import suppress

import psutil

from ._timing import _POLL_SECONDS, _STOP_GRACE_SECONDS


def process_start_identity(pid: int) -> str:
    """The core's own start stamp for a pid, so a reused pid can never impersonate a process.

    Uses ``psutil.Process(pid).create_time()`` so process identity validation works across
    Linux, macOS, and Windows without OS-specific ``/proc`` parsing.
    """
    if pid <= 0:
        return ""
    try:
        return f"{psutil.Process(pid).create_time():.6f}"
    except psutil.Error, OSError:
        return ""


def descendants(pid: int) -> tuple[psutil.Process, ...]:
    """Keep process identities across polls so a recycled pid cannot be signalled."""
    try:
        return tuple(reversed(psutil.Process(pid).children(recursive=True)))
    except psutil.Error, OSError:
        return ()


def _alive(child: psutil.Process) -> bool:
    try:
        return child.is_running() and child.status() != psutil.STATUS_ZOMBIE
    except psutil.Error, OSError:
        return False


def remaining_group(leader_pid: int) -> tuple[psutil.Process, ...]:
    """Living members of a session we started, after its leader was reaped."""
    killpg = getattr(os, "killpg", None)
    getpgid = getattr(os, "getpgid", None)
    if leader_pid <= 0 or killpg is None or getpgid is None:
        return ()
    try:
        killpg(leader_pid, 0)
    except OSError:
        return ()
    members: list[psutil.Process] = []
    for child in psutil.process_iter(attrs=("pid",)):
        with suppress(psutil.Error, OSError):
            if getpgid(child.pid) == leader_pid and _alive(child):
                if child.pid == leader_pid:
                    return ()  # A new leader has reused this pid.
                members.append(child)
    return tuple(members)


def _kill_group(process: subprocess.Popen[bytes], *, force: bool = False) -> None:
    """Only signal groups started in their own session."""
    if os.name == "posix":
        sig = getattr(signal, "SIGKILL", signal.SIGTERM) if force else signal.SIGTERM
        killpg = getattr(os, "killpg", None)
        if killpg is not None:
            with suppress(OSError):
                killpg(process.pid, sig)
                return
        with suppress(OSError):
            process.send_signal(sig)
        return
    for child in descendants(process.pid):
        with suppress(psutil.Error, OSError):
            child.kill() if force else child.terminate()
    with suppress(OSError):
        process.kill() if force else process.terminate()


def stop_process(process: subprocess.Popen[bytes], *, drain_until: float, tracked: tuple[psutil.Process, ...] = ()) -> bool:
    """Stop the owned tree and reserve time to reap after a forced kill."""
    children = set(tracked)
    if process.poll() is None:
        children.update(descendants(process.pid))
    else:
        children.update(remaining_group(process.pid))
    now = time.monotonic()
    grace = min(now + _STOP_GRACE_SECONDS, (now + drain_until) / 2)
    for force, until in ((False, grace), (True, drain_until)):
        if process.poll() is None:
            _kill_group(process, force=force)
        for child in children:
            with suppress(psutil.Error, OSError):
                child.kill() if force else child.terminate()
        while True:
            if process.poll() is not None and not any(_alive(child) for child in children):
                survivors = remaining_group(process.pid)
                if not survivors:
                    return True
                children.update(survivors)
            if time.monotonic() >= until:
                break
            time.sleep(_POLL_SECONDS)
    return False
