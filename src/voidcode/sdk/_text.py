"""Pure text helpers shared across SDK, core, capabilities, and plugins."""

from __future__ import annotations


def fuzzy_rank(text: str, needle: str) -> tuple[int, int, int] | None:
    """Ordered-subsequence match returning deterministic ``(start, gaps, length)`` rank."""
    haystack = text.casefold()
    target = needle.casefold()
    if not target:
        return (0, 0, len(haystack))
    start = haystack.find(target[0])
    if start == -1:
        return None
    end = start
    for character in target[1:]:
        end = haystack.find(character, end + 1)
        if end == -1:
            return None
    return start, end - start + 1 - len(target), len(haystack)


def truncate_utf8(text: str, limit: int, *, suffix: str = "") -> str:
    """Fit the text and optional truncation marker into one UTF-8 byte budget."""
    if limit <= 0:
        return ""
    raw = text.encode("utf-8")
    if len(raw) <= limit:
        return text
    marker = suffix.encode("utf-8")
    if len(marker) >= limit:
        return marker[:limit].decode("utf-8", errors="ignore")
    return raw[: limit - len(marker)].decode("utf-8", errors="ignore") + suffix
