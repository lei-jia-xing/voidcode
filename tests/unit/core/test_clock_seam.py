"""Wall-clock reads in core logic go through ``core.clock`` — no direct ``time.time()``.

Due-time decisions (wakeup claims, ask expiry, persisted timestamps) must read
``Clock.now_ms`` so tests can pin time deterministically instead of depending
on the real clock. The one production implementation lives in ``clock.py``.
Monotonic deadline waits are exempt by design (see ``core.clock`` docstring).
"""

from __future__ import annotations

from pathlib import Path

_CORE_ROOT = Path(__file__).resolve().parents[3] / "src" / "voidcode" / "core"


def test_core_logic_never_reads_time_time_directly() -> None:
    offenders: list[str] = []
    for path in sorted(_CORE_ROOT.rglob("*.py")):
        if path.name == "clock.py":
            continue
        if "time.time()" in path.read_text(encoding="utf-8"):
            offenders.append(str(path.relative_to(_CORE_ROOT)))
    assert not offenders, f"core logic must read the injected Clock (core.clock.now_ms), not time.time(); offenders: {offenders}"
