"""Common exceptions for tool suspension.

Plugins suspend through a ``PluginServices`` method. The method stages the
typed draft on the invocation lease and raises the corresponding exception
to unwind the callback.
"""


class SuspendPark(BaseException):
    """Signal that a suspension service staged a draft and unwound the callback."""


class ParkError(ValueError):
    """A park is unknown, not pending, or already terminal."""


class ParkRevisionError(ValueError):
    """An expected revision did not match the park's active revision."""


__all__ = [
    "ParkError",
    "ParkRevisionError",
    "SuspendPark",
]
