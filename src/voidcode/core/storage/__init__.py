"""Core SQLite persistence."""

from ._database import DATABASE_FILENAME, inspect_database, open_read_only

__all__ = ["DATABASE_FILENAME", "inspect_database", "open_read_only"]
