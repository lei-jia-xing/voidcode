"""The wall-clock seam for core time logic.

Persisted timestamps and due-time decisions (wakeup claims, ask expiry,
parked-at stamps, elapsed reporting) read ``now_ms`` through a ``Clock``
instead of calling ``time.time()`` directly, so tests can pin or advance
time deterministically instead of relying on the real clock. Production
wiring uses :data:`SYSTEM_CLOCK` unchanged.

Deliberately wall-clock only: monotonic deadline waits (process timeouts,
drain budgets, poll sleeps) stay real-time — their semantics *are* the
passage of real time, and a fake monotonic source without a matching fake
sleep would corrupt them rather than determinize them.
"""

from __future__ import annotations

import time
from typing import Protocol


class Clock(Protocol):
    """Wall-clock read in the core's due-time unit (epoch milliseconds)."""

    def now_ms(self) -> int: ...


class SystemClock:
    """The production clock: the real wall clock."""

    def now_ms(self) -> int:
        return int(time.time() * 1000)


SYSTEM_CLOCK: SystemClock = SystemClock()
