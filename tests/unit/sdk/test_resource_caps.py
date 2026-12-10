"""Resource capability discovery, enumeration/search shapes, and reader slots."""

from __future__ import annotations

import pytest

from voidcode.sdk.resources import (
    MAX_RESOURCE_PAGE_BYTES,
    MAX_RESOURCE_PAGE_ITEMS,
    ResourceEnumEntry,
    ResourceEnumPage,
    ResourceEnumRequest,
    ResourceReader,
    ResourceSchemeCaps,
    ResourceSearchMatch,
    ResourceSearchPage,
    ResourceSearchRequest,
    ResourceUnsupported,
)


def test_caps_require_detail_unconditionally() -> None:
    caps = ResourceSchemeCaps(
        scheme="proc",
        enumerable=True,
        searchable=False,
        line_paging=True,
        byte_paging=True,
        inventory_uri="proc://",
        detail="root pages by line, leaves by byte",
    )
    assert caps.inventory_uri == "proc://"
    # The proc hole: line == byte still needs a detail note; no boolean mix rescues it.
    with pytest.raises(ValueError, match="detail"):
        ResourceSchemeCaps(scheme="proc", enumerable=True, searchable=False, line_paging=True, byte_paging=True)
    with pytest.raises(ValueError, match="detail"):
        ResourceSchemeCaps(scheme="proc", enumerable=True, searchable=False, line_paging=True, byte_paging=True, detail="  ")
    with pytest.raises(ValueError, match="detail"):
        ResourceSchemeCaps(scheme="tool", enumerable=False, searchable=False, line_paging=True, byte_paging=False, detail="")


def test_caps_allow_missing_inventory_for_multi_root() -> None:
    caps = ResourceSchemeCaps(scheme="tool", enumerable=False, searchable=False, line_paging=True, byte_paging=False, detail="roots in detail")
    assert caps.inventory_uri is None


def test_reader_defaults_and_slot_validation() -> None:
    def handler(request, caller, services):  # type: ignore[no-untyped-def]
        return None

    reader = ResourceReader(scheme="proc", handler=handler)
    assert reader.capabilities is None and reader.enumerate is None and reader.search is None
    caps = ResourceSchemeCaps(scheme="proc", enumerable=True, searchable=True, line_paging=True, byte_paging=True, detail="d")
    full = ResourceReader(scheme="proc", handler=handler, capabilities=caps, enumerate=handler, search=handler)  # type: ignore[arg-type]
    assert full.capabilities == caps
    with pytest.raises(ValueError, match="capabilities"):
        ResourceReader(scheme="proc", handler=handler, capabilities="nope")  # ty: ignore[invalid-argument-type]
    with pytest.raises(ValueError, match="enumerate"):
        ResourceReader(scheme="proc", handler=handler, enumerate="nope")  # ty: ignore[invalid-argument-type]
    with pytest.raises(ValueError, match="search"):
        ResourceReader(scheme="proc", handler=handler, search="nope")  # ty: ignore[invalid-argument-type]
    with pytest.raises(ValueError, match="same scheme"):
        ResourceReader(
            scheme="proc",
            handler=handler,
            capabilities=ResourceSchemeCaps(scheme="other", enumerable=False, searchable=False, line_paging=False, byte_paging=False, detail="d"),
        )
    with pytest.raises(ValueError, match="must match its handler"):
        ResourceReader(
            scheme="proc",
            handler=handler,
            capabilities=ResourceSchemeCaps(scheme="proc", enumerable=True, searchable=False, line_paging=False, byte_paging=False, detail="d"),
        )
    with pytest.raises(ValueError, match="require capabilities"):
        ResourceReader(scheme="proc", handler=handler, enumerate=handler)  # type: ignore[arg-type]


def test_enum_request_cursor_validation_and_scheme_lowering() -> None:
    assert ResourceEnumRequest(uri="PROC://").scheme == "proc"
    with pytest.raises(ValueError, match="offset"):
        ResourceEnumRequest(uri="proc://", offset=0)
    with pytest.raises(ValueError, match="limit"):
        ResourceEnumRequest(uri="proc://", limit=0)
    with pytest.raises(ValueError, match="URI"):
        ResourceEnumRequest(uri="no-scheme")
    with pytest.raises(ValueError, match="URI"):
        ResourceEnumRequest(uri="")


def test_enum_entry_and_page_validation() -> None:
    entry = ResourceEnumEntry(uri="proc://abc", label="job")
    assert entry.label == "job"
    with pytest.raises(ValueError, match="URI"):
        ResourceEnumEntry(uri="relative/path")
    page = ResourceEnumPage(entries=(entry,), next_offset=2, total_count=9)
    assert page.total_count == 9
    assert ResourceEnumPage(entries=(), next_offset=None).total_count is None
    with pytest.raises(ValueError, match="next_offset"):
        ResourceEnumPage(entries=(), next_offset=0)
    with pytest.raises(ValueError, match="total_count"):
        ResourceEnumPage(entries=(), next_offset=None, total_count=-1)
    with pytest.raises(ValueError, match="entries"):
        ResourceEnumPage(entries=("nope",), next_offset=None)  # ty: ignore[invalid-argument-type]


def test_search_request_validation_and_scheme_lowering() -> None:
    request = ResourceSearchRequest(uri="PROC://logs", pattern="err.*", regex=True, ignore_case=True, offset=2, limit=50)
    assert request.scheme == "proc"
    with pytest.raises(ValueError, match="pattern"):
        ResourceSearchRequest(uri="proc://", pattern="")
    with pytest.raises(ValueError, match="regex"):
        ResourceSearchRequest(uri="proc://", pattern="x", regex=1)  # ty: ignore[invalid-argument-type]
    with pytest.raises(ValueError, match="ignore_case"):
        ResourceSearchRequest(uri="proc://", pattern="x", ignore_case="yes")  # ty: ignore[invalid-argument-type]
    with pytest.raises(ValueError, match="offset"):
        ResourceSearchRequest(uri="proc://", pattern="x", offset=0)
    with pytest.raises(ValueError, match="URI"):
        ResourceSearchRequest(uri="bare", pattern="x")


def test_search_match_and_page_validation() -> None:
    match = ResourceSearchMatch(uri="proc://a", text="boom", line=12)
    assert match.line == 12 and match.byte_offset is None
    assert ResourceSearchMatch(uri="proc://a", text="", byte_offset=0).text == ""
    with pytest.raises(ValueError, match="line"):
        ResourceSearchMatch(uri="proc://a", text="x", line=0)
    with pytest.raises(ValueError, match="byte_offset"):
        ResourceSearchMatch(uri="proc://a", text="x", byte_offset=-1)
    with pytest.raises(ValueError, match="text"):
        ResourceSearchMatch(uri="proc://a", text=5)  # ty: ignore[invalid-argument-type]
    page = ResourceSearchPage(matches=(match,), next_offset=None, truncated=True)
    assert page.truncated is True
    with pytest.raises(ValueError, match="truncated"):
        ResourceSearchPage(matches=(), next_offset=None, truncated=1)  # ty: ignore[invalid-argument-type]
    with pytest.raises(ValueError, match="matches"):
        ResourceSearchPage(matches=("nope",), next_offset=None)  # ty: ignore[invalid-argument-type]


def test_resource_unsupported_is_plain_value() -> None:
    assert issubclass(ResourceUnsupported, ValueError)


def test_resource_requests_and_pages_have_shared_hard_bounds() -> None:
    assert ResourceEnumRequest(uri="proc://", limit=MAX_RESOURCE_PAGE_ITEMS).limit == MAX_RESOURCE_PAGE_ITEMS
    assert ResourceSearchRequest(uri="proc://", pattern="x", limit=MAX_RESOURCE_PAGE_ITEMS).limit == MAX_RESOURCE_PAGE_ITEMS
    with pytest.raises(ValueError, match="limit"):
        ResourceEnumRequest(uri="proc://", limit=MAX_RESOURCE_PAGE_ITEMS + 1)
    with pytest.raises(ValueError, match="limit"):
        ResourceSearchRequest(uri="proc://", pattern="x", limit=MAX_RESOURCE_PAGE_ITEMS + 1)
    with pytest.raises(ValueError, match="UTF-8 resource payload limit"):
        ResourceEnumRequest(uri=f"proc://{'x' * MAX_RESOURCE_PAGE_BYTES}")
    with pytest.raises(ValueError, match="UTF-8 resource payload limit"):
        ResourceSearchRequest(uri="proc://", pattern="x" * MAX_RESOURCE_PAGE_BYTES)

    entries = tuple(ResourceEnumEntry(uri="proc://entry") for _ in range(MAX_RESOURCE_PAGE_ITEMS + 1))
    with pytest.raises(ValueError, match="item resource page limit"):
        ResourceEnumPage(entries=entries, next_offset=None)
    matches = tuple(ResourceSearchMatch(uri="proc://entry", text="x") for _ in range(MAX_RESOURCE_PAGE_ITEMS + 1))
    with pytest.raises(ValueError, match="item resource page limit"):
        ResourceSearchPage(matches=matches, next_offset=None)

    utf8_payload = "é" * (MAX_RESOURCE_PAGE_BYTES // 4)
    enum_entries = (
        ResourceEnumEntry(uri="proc://one", label=utf8_payload),
        ResourceEnumEntry(uri="proc://two", label=utf8_payload),
    )
    with pytest.raises(ValueError, match="UTF-8 resource payload limit"):
        ResourceEnumPage(entries=enum_entries, next_offset=None)
    search_matches = (
        ResourceSearchMatch(uri="proc://one", text=utf8_payload),
        ResourceSearchMatch(uri="proc://two", text=utf8_payload),
    )
    with pytest.raises(ValueError, match="UTF-8 resource payload limit"):
        ResourceSearchPage(matches=search_matches, next_offset=None)
