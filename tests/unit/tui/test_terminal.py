import os
import signal
import sys

import pytest
from rich.color import ColorSystem

from voidcode.tui.region import diff_rows
from voidcode.tui.term import _detect_color_system

if os.name != "posix":
    pytest.skip("PTY termios restoration requires POSIX", allow_module_level=True)

import fcntl
import pty
import struct
import termios

from voidcode.tui.term import Terminal


def test_terminal_restores_real_pty_termios(monkeypatch) -> None:
    original_winch = signal.getsignal(signal.SIGWINCH)
    master, slave = pty.openpty()
    input_stream = os.fdopen(os.dup(slave), "rb", buffering=0)
    output_stream = os.fdopen(os.dup(slave), "w", encoding="utf-8", buffering=1)
    monkeypatch.setattr(sys, "stdin", input_stream)
    monkeypatch.setattr(sys, "stdout", output_stream)
    fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", 24, 80, 0, 0))
    original = termios.tcgetattr(slave)
    terminal = None
    try:
        terminal = Terminal.open()
        assert termios.tcgetattr(slave) != original
    finally:
        if terminal is not None:
            terminal.close()
        restored = termios.tcgetattr(slave)
        input_stream.close()
        output_stream.close()
        os.close(slave)
        os.close(master)

    assert restored == original
    assert signal.getsignal(signal.SIGWINCH) == original_winch


def test_winch_marks_dirty_until_the_ui_thread_samples_geometry(monkeypatch: pytest.MonkeyPatch) -> None:
    terminal = Terminal(size=(80, 24))
    monkeypatch.setattr("voidcode.tui.term_session._detect_size", lambda _fd: (120, 30))

    terminal._on_winch(signal.SIGWINCH, None)

    assert terminal._resize is True
    assert terminal.width == 80
    assert terminal.height == 24

    # A paint may consume the dirty flag after the handler arrived. The next UI
    # poll must still sample the new size and schedule a corrective frame.
    terminal._is_tty = True
    assert terminal._geometry_stale() is True
    assert terminal.resize_pending() is True
    assert terminal.width == 120
    assert terminal.height == 30


@pytest.mark.parametrize(("no_color", "expected"), [(None, ColorSystem.EIGHT_BIT), ("", None), ("1", None)])
def test_any_present_no_color_disables_color(monkeypatch: pytest.MonkeyPatch, no_color: str | None, expected: ColorSystem | None) -> None:
    monkeypatch.setenv("TERM", "xterm-256color")
    monkeypatch.delenv("COLORTERM", raising=False)
    if no_color is None:
        monkeypatch.delenv("NO_COLOR", raising=False)
    else:
        monkeypatch.setenv("NO_COLOR", no_color)
    assert _detect_color_system(is_tty=True) == expected


def test_non_tty_stays_uncolored_without_no_color(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("NO_COLOR", raising=False)
    assert _detect_color_system(is_tty=False) is None


def test_diff_rows_finds_changes_and_additions() -> None:
    prev = ["one", "two", "three"]
    curr = ["one", "MODIFIED", "three", "four"]
    assert diff_rows(prev, curr) == ((1, "MODIFIED"), (3, "four"))
    assert diff_rows(curr, curr) == ()
