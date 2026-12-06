"""Cross-platform process inspection and process-group signaling via ``psutil``."""

from __future__ import annotations

import os
import signal
import subprocess

import psutil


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


def _kill_group(process: subprocess.Popen[bytes], *, force: bool = False) -> None:
    """Signal the whole group the child opened for itself, then the child itself."""
    if os.name == "posix":
        sig = getattr(signal, "SIGKILL", signal.SIGTERM) if force else signal.SIGTERM
        killpg = getattr(os, "killpg", None)
        getpgid = getattr(os, "getpgid", None)
        if killpg is not None and getpgid is not None:
            try:
                killpg(getpgid(process.pid), sig)
            except ProcessLookupError, PermissionError, OSError:
                pass
        try:
            process.send_signal(sig)
        except ProcessLookupError, PermissionError, OSError:
            pass
        return
    for child_pid in _descendant_pids(process.pid):
        _signal_pid(child_pid, force=force)
    try:
        if force:
            process.kill()
        else:
            process.terminate()
    except ProcessLookupError, PermissionError, OSError:
        pass


def _pid_alive(pid: int) -> bool:
    """Whether one pid still names a live non-zombie process this registry may signal."""
    if pid <= 0:
        return False
    try:
        proc = psutil.Process(pid)
        return proc.is_running() and proc.status() != psutil.STATUS_ZOMBIE
    except psutil.Error, OSError:
        return False


def _group_pids(leader_pid: int) -> tuple[int, ...]:
    """Live members of one leader's process group (POSIX) or tree (non-POSIX).

    Used only for owned groups this registry itself created, never for the shared core group.
    """
    if leader_pid <= 0:
        return ()
    if os.name != "posix":
        root = (leader_pid,) if _pid_alive(leader_pid) else ()
        return (*root, *_descendant_pids(leader_pid))
    getpgrp = getattr(os, "getpgrp", None)
    getpgid = getattr(os, "getpgid", None)
    if getpgid is None:
        return ()
    try:
        own_pgid = getpgrp() if getpgrp is not None else -1
    except OSError:
        own_pgid = -1
    members: list[int] = []
    for proc in psutil.process_iter(attrs=("pid",)):
        pid = proc.pid
        try:
            pgrp = getpgid(pid)
        except ProcessLookupError, PermissionError, OSError:
            continue
        if pgrp != leader_pid:
            continue
        # Every group this helper serves was opened with the leader as its pgid, so that id still
        # names live members after the leader was reaped. Refuse the core's own group outright.
        if pgrp == own_pgid:
            return ()
        members.append(pid)
    return tuple(members)


def _descendant_pids(pid: int) -> tuple[int, ...]:
    """Every live descendant of one pid, deepest last, cross-platform via ``psutil``."""
    if pid <= 0:
        return ()
    try:
        children = psutil.Process(pid).children(recursive=True)
    except psutil.Error, OSError:
        return ()
    return tuple(child.pid for child in reversed(children))


def _signal_pid(pid: int, *, force: bool = False) -> None:
    if pid <= 0:
        return
    if os.name == "posix":
        sig = getattr(signal, "SIGKILL", signal.SIGTERM) if force else signal.SIGTERM
        try:
            os.kill(pid, sig)
        except ProcessLookupError, PermissionError, OSError:
            pass
        return
    try:
        proc = psutil.Process(pid)
        if force:
            proc.kill()
        else:
            proc.terminate()
    except psutil.Error, OSError:
        pass
