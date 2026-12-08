"""Core SQLite persistence."""

from ._database import DATABASE_FILENAME, open_read_only

__all__ = ["DATABASE_FILENAME", "open_read_only"]
