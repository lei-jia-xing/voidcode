"""In-process CLI runner for tests that do not need an OS process boundary."""

from __future__ import annotations

from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path

from voidcode.cli import main


def run_cli(workspace: Path, state: Path, *arguments: str) -> tuple[int, str, str]:
    """Run the real CLI entrypoint and capture its status and output.

    Crash/restart tests that need a fresh interpreter or a killable process use
    subprocesses directly. Ordinary command tests use this helper so repeated
    calls do not pay Python startup and application import costs.
    """
    stdout = StringIO()
    stderr = StringIO()
    try:
        with redirect_stdout(stdout), redirect_stderr(stderr):
            status = main(["--workspace", str(workspace), "--state-dir", str(state), *arguments])
    except SystemExit as exc:
        status = exc.code
    if not isinstance(status, int):
        status = 1
    return status, stdout.getvalue(), stderr.getvalue()
