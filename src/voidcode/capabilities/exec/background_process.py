"""Stable facade for the background process tool modules.

The implementation lives in cohesive sibling modules. This module re-exports the
surface used by plugin registration, the `proc` resource reader, and tests.
The shared bounds themselves live in ``background_limits``; tests patch that
module directly (consumers resolve limits through it at call time).
"""

from __future__ import annotations

from .background_models import (
    BackgroundProcessExternalBody,
    BackgroundProcessListBody,
    BackgroundProcessLogsBody,
    BackgroundProcessRow,
    BackgroundProcessSendBody,
    BackgroundProcessStartBody,
    BackgroundProcessStopBody,
    BackgroundProcessWaitBody,
)
from .background_models import (
    ProcessLiveness as ProcessLiveness,
)
from .background_state import (
    _ProcessRecord as _ProcessRecord,
)
from .background_state import (
    _read_records as _read_records,
)
from .background_state import (
    _write_records as _write_records,
)
from .background_state import (
    prepare_exec_deactivation as prepare_exec_deactivation,
)
from .background_tool import create_background_process_tool as create_background_process_tool

__all__ = [
    "BackgroundProcessExternalBody",
    "BackgroundProcessListBody",
    "BackgroundProcessLogsBody",
    "BackgroundProcessRow",
    "BackgroundProcessSendBody",
    "BackgroundProcessStartBody",
    "BackgroundProcessStopBody",
    "BackgroundProcessWaitBody",
    "create_background_process_tool",
]
