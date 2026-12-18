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
    enumeration_page,
    search_page,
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
    with pytest.raises(ValueError, match="detail"):
        ResourceSchemeCaps(scheme="proc", enumerable=True, searchable=False, line_paging=True, byte_paging=True, detail="  ")
    with pytest.raises(ValueError, match="detail"):
        ResourceSchemeCaps(scheme="tool", enumerable=False, searchable=False, line_paging=True, byte_paging=False, detail="")


def test_caps_allow_missing_inventory_for_multi_root() -> None:
    caps = ResourceSchemeCaps(scheme="tool", enumerable=False, searchable=False, line_paging=True, byte_paging=False, detail="roots in detail")
    assert caps.inventory_uri is None


def test_reader_derives_capabilities_from_handlers() -> None:
    def handler(*_args: object) -> None:
        return None

    plain = ResourceReader("memo", handler, detail="Read a memo.")
    assert plain.capabilities == ResourceSchemeCaps(
        scheme="memo", detail="Read a memo.", enumerable=False, searchable=False, line_paging=False, byte_paging=False
    )
    reader = ResourceReader("proc", handler, detail="Jobs", enumerate=handler, inventory_uri="proc://", line_paging=True, byte_paging=True)
    assert reader.capabilities == ResourceSchemeCaps(
        scheme="proc", detail="Jobs", inventory_uri="proc://", enumerable=True, searchable=False, line_paging=True, byte_paging=True
    )
    assert ResourceReader("memo", handler, detail="Memos", search=handler).capabilities.searchable
    with pytest.raises(ValueError, match="search_path_filter requires searchable=True"):
        ResourceReader("memo", handler, detail="Memos", search_path_filter=True)
    plain_search = ResourceReader("memo", handler, detail="Memos", search=handler)
    with pytest.raises(ResourceUnsupported, match="path filters"):
        plain_search.require_search(ResourceSearchRequest("memo://", "x", include=("*.py",)))
    with pytest.raises(ValueError, match="detail"):
        ResourceReader("memo", handler, detail=" ")
    with pytest.raises(ValueError, match="inventory_uri"):
        ResourceReader("memo", handler, detail="Memos", inventory_uri="other://")
    with pytest.raises(ValueError, match="enumerate"):
        ResourceReader("memo", handler, detail="Memos", enumerate="nope")  # ty: ignore[invalid-argument-type]
    with pytest.raises(ValueError, match="search"):
        ResourceReader("memo", handler, detail="Memos", search="nope")  # ty: ignore[invalid-argument-type]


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


def test_search_path_filters_are_immutable_and_share_the_request_byte_limit() -> None:
    request = ResourceSearchRequest("sym://", "x", include=("*.py",), exclude=("test*",))
    assert request.include == ("*.py",) and request.exclude == ("test*",)
    with pytest.raises(ValueError, match="include"):
        ResourceSearchRequest("sym://", "x", include=("  ",))
    with pytest.raises(ValueError, match="exclude"):
        ResourceSearchRequest("sym://", "x", exclude="*.py")  # ty: ignore[invalid-argument-type]
    with pytest.raises(ValueError, match="payload limit"):
        ResourceSearchRequest("sym://", "x", include=("a" * (MAX_RESOURCE_PAGE_BYTES // 2),), exclude=("é" * (MAX_RESOURCE_PAGE_BYTES // 4),))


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


def test_partial_scope_is_distinct_from_page_continuation() -> None:
    reason = "Some files could not be indexed."
    partial = search_page(ResourceSearchRequest("sym://", "x"), (), partial_reason=reason)
    assert partial.truncated and partial.next_offset is None and partial.partial_reason == reason
    files = (ResourceEnumEntry("sym://a"), ResourceEnumEntry("sym://b"))
    listing = enumeration_page(ResourceEnumRequest("sym://", limit=1), files, partial_reason=reason)
    assert listing.next_offset == 2 and listing.total_count is None and listing.partial_reason == reason
    with pytest.raises(ValueError, match="truncated"):
        ResourceSearchPage((), None, partial_reason=reason)
    for invalid in ("", " ", "字" * 171):
        with pytest.raises(ValueError, match="partial_reason"):
            ResourceEnumPage((), None, partial_reason=invalid)
