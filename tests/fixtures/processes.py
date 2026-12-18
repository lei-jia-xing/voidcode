"""Independent liveness checks for child process tests."""

import psutil

from tests.fixtures.polling import wait_for


def process_alive(pid: int, *, marker: str | None = None) -> bool:
    """A zombie or a recycled PID with a different command is no longer our child."""
    try:
        process = psutil.Process(pid)
        if process.status() == psutil.STATUS_ZOMBIE:
            return False
        return marker is None or any(marker in part for part in process.cmdline())
    except psutil.NoSuchProcess:
        return False
    except psutil.AccessDenied:
        return True


def wait_for_exit(pid: int, *, marker: str | None = None, timeout: float = 10) -> None:
    wait_for(lambda: not process_alive(pid, marker=marker), what=f"process {pid} exit", timeout=timeout)
