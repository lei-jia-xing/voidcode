"""Zero-LLM pre-pruning and mechanical shake helpers for compaction."""

from __future__ import annotations

import posixpath
import re
from collections.abc import Sequence
from dataclasses import dataclass, field

from voidcode.sdk.provider import ProviderMessage, ProviderTurnResult
from voidcode.sdk.tools import (
    CompositeOutput,
    TextOutput,
    ToolCall,
    ToolFailure,
    ToolOutput,
    ToolSuccess,
    composite_ordered_text,
)
from voidcode.sdk.transcript import ContextRecord, TranscriptTool

DEFAULT_CACHE_WARM_SUFFIX_TOKENS = 8_000
DEFAULT_SHAKE_PROTECT_TOKENS = 16_000
DEFAULT_SHAKE_MIN_TOKENS = 400
DEFAULT_SHAKE_FENCE_MIN_TOKENS = 400
DEFAULT_SHAKE_MIN_SAVINGS = 400
_PLACEHOLDER_TOKENS = 16

SUPERSEDED_READ_NOTICE = "[Superseded by a newer read of this file]"
ELIDED_EMPTY_SEARCH_NOTICE = "[No matches]"
ELIDED_NOOP_WAIT_NOTICE = "[No-op wait]"

_OPENING_XML = re.compile(r"^<([a-z_-]+)(?:\s+[^>]*)?>$")
_CLOSING_XML = re.compile(r"^</([a-z_-]+)>$")
_PROTECTED_ARTIFACT_TOOLS = frozenset({"read", "read_resource", "search_resource", "grep"})
_PROTECTED_URI_SCHEMES = ("artifact://", "skill://", "local://")
_EMPTY_GREP_RE = re.compile(r"^Found 0 match\(es\) for .+ in .+$")
_EMPTY_AST_GREP_RE = re.compile(r"^(?:Found 0 AST match\(es\)|Previewed 0 AST replacement\(s\)) in .+$")
_EMPTY_FIND_LITERAL_RE = re.compile(r"^find \[no_hit\]: 0 literal location\(s\) for .+\nmodel calls: 0 \(grep only\)$")
_EMPTY_FIND_FALLBACK_RE = re.compile(r"^find: no match for .+ \(keyword prescreen and literal grep both empty\)$")
_EMPTY_FIND_AUTO_TEXT = "find [no_hit]: 0 verified location(s)\nmodel calls: 1"
_NOOP_WAIT_TEXTS = frozenset(
    {
        "Nothing to wait for.",
        "Delivered 0 child result(s); 0 current child run(s) remain pending.",
    }
)


@dataclass(slots=True)
class _NewerKeyStatus:
    success: bool = False
    complete: bool = False


@dataclass(frozen=True, slots=True)
class PruneReport:
    """Result of superseded-read pruning across a context record window."""

    replacements: dict[int, str] = field(default_factory=dict)
    superseded_count: int = 0
    cache_protected_count: int = 0
    tokens_saved: int = 0


@dataclass(frozen=True, slots=True)
class ShakeReport:
    """Result of mechanical large-block and large-output shaking."""

    replacements: dict[int, str] = field(default_factory=dict)
    shaken_results: int = 0
    shaken_blocks: int = 0
    tokens_saved: int = 0


@dataclass(frozen=True, slots=True)
class ElisionReport:
    """Result of deterministic zero-LLM elision of empty search and no-op wait outputs."""

    replacements: dict[int, str] = field(default_factory=dict)
    elided_results: int = 0
    tokens_saved: int = 0


@dataclass(frozen=True, slots=True)
class PrePruneSummary:
    """Combined zero-LLM pre-compaction pruning, elision, and shaking statistics."""

    superseded_reads_pruned: int = 0
    cache_protected_skips: int = 0
    shaken_results: int = 0
    shaken_blocks: int = 0
    estimated_tokens_saved: int = 0
    pruned_tokens_saved: int = 0
    shaken_tokens_saved: int = 0
    elided_results: int = 0
    elided_tokens_saved: int = 0


def estimate_text_tokens(text: str) -> int:
    """Conservative ~4 UTF-8 bytes-per-token estimate for pruning/shake thresholds."""
    if not text:
        return 0
    return max(1, (len(text.encode("utf-8")) + 3) // 4)


def output_visible_text(output: ToolOutput) -> str:
    """Extract ordered provider-visible text from one committed tool output."""
    if isinstance(output, CompositeOutput):
        ordered = composite_ordered_text(output)
        return ordered if ordered else (output.presentation or "")
    return output.text if isinstance(output, TextOutput) else (output.presentation or "")


def tool_record_visible_text(record: ContextRecord) -> str:
    """Extract provider-visible text plus optional error text for a tool record."""
    content = record.content
    if not isinstance(content, TranscriptTool):
        return ""
    body = output_visible_text(content.result.output)
    if isinstance(content.result, ToolFailure):
        err = content.result.error.strip()
        if err:
            return f"{body}\n{err}" if body else err
    return body


def estimate_record_tokens(record: ContextRecord) -> int:
    """Estimate tokens of provider-visible content in a single context record."""
    content = record.content
    if isinstance(content, ProviderMessage):
        return estimate_text_tokens(content.content or "")
    if isinstance(content, ProviderTurnResult):
        return estimate_text_tokens(content.output or "") + estimate_text_tokens(content.reasoning or "")
    if isinstance(content, TranscriptTool):
        return estimate_text_tokens(tool_record_visible_text(record))
    return 0


def _first_artifact_scheme_arg(call: ToolCall) -> bool:
    for key in ("path", "uri"):
        val = call.arguments.get(key)
        if isinstance(val, str) and val.strip().startswith("artifact://"):
            return True
    return False


def is_artifact_recovery_read(record: ContextRecord) -> bool:
    """Whether ``record`` recovers an ``artifact://`` spill URI (protected against prune/shake loops)."""
    content = record.content
    if not isinstance(content, TranscriptTool):
        return False
    if content.call.tool_name not in _PROTECTED_ARTIFACT_TOOLS:
        return False
    return _first_artifact_scheme_arg(content.call)


def is_protected_tool_record(record: ContextRecord) -> bool:
    """Whether a tool record is exempt from automatic stale pruning and mechanical shaking."""
    content = record.content
    if not isinstance(content, TranscriptTool):
        return False
    name = content.call.tool_name
    if name == "skill":
        return True
    if name == "read":
        raw_path = content.call.arguments.get("path")
        if isinstance(raw_path, str) and raw_path.strip().startswith("skill://"):
            return True
    return is_artifact_recovery_read(record)


def _opt_nonbool_int(value: object) -> int | None:
    return value if type(value) is int else None


def read_supersede_key(call: ToolCall) -> tuple[str, str | None] | None:
    """Build ``(base_path, selector)`` supersede key for local workspace ``read`` calls."""
    if call.tool_name != "read":
        return None
    raw_path = call.arguments.get("path")
    if not isinstance(raw_path, str):
        return None
    cleaned = raw_path.strip()
    if not cleaned or "://" in cleaned:
        return None
    base = posixpath.normpath(cleaned)
    offset = _opt_nonbool_int(call.arguments.get("offset"))
    limit = _opt_nonbool_int(call.arguments.get("limit"))
    tail = _opt_nonbool_int(call.arguments.get("tail"))
    if offset is None and limit is None and tail is None:
        return base, None
    return base, f"{base}\x00{offset}:{limit}:{tail}"


def is_complete_read_record(record: ContextRecord) -> bool:
    """Whether a ``read`` result represents the complete unclipped target."""
    content = record.content
    if not isinstance(content, TranscriptTool):
        return False
    if content.interrupted or isinstance(content.result, ToolFailure):
        return False
    bounds = content.result.output.bounds
    return not bounds.truncated and not bounds.partial


def prune_superseded_reads(
    records: Sequence[ContextRecord],
    *,
    all_records: Sequence[ContextRecord] | None = None,
    cache_warm_suffix_tokens: int | None = DEFAULT_CACHE_WARM_SUFFIX_TOKENS,
    protected_sequences: frozenset[int] = frozenset(),
) -> PruneReport:
    """Identify older workspace ``read`` results superseded by newer reads, honoring cache-warm suffix protection."""
    target_records = tuple(records)
    if not target_records:
        return PruneReport()
    source = tuple(all_records) if all_records is not None else target_records
    target_sequences = {record.sequence for record in target_records}

    replacements: dict[int, str] = {}
    superseded_count = 0
    cache_protected_count = 0
    tokens_saved = 0
    notice_tokens = estimate_text_tokens(SUPERSEDED_READ_NOTICE)

    newer_by_key: dict[str, _NewerKeyStatus] = {}
    suffix_tokens_after = 0

    for record in reversed(source):
        rec_tokens = estimate_record_tokens(record)
        content = record.content
        if isinstance(content, TranscriptTool):
            key_pair = None if is_protected_tool_record(record) else read_supersede_key(content.call)
            if key_pair is not None:
                base_key, full_key = key_pair
                effective_key = base_key if full_key is None else full_key
                same = newer_by_key.get(effective_key)
                parent = newer_by_key.get(base_key) if full_key is not None else None
                failed = content.interrupted or isinstance(content.result, ToolFailure)
                is_superseded = (
                    (same is not None or (parent is not None and parent.success))
                    if failed
                    else ((same is not None and same.success) or (parent is not None and parent.complete))
                )
                status = same if same is not None else _NewerKeyStatus()
                if not failed and not status.success:
                    status.success = True
                    status.complete = is_complete_read_record(record) if full_key is None else True
                newer_by_key[effective_key] = status

                if is_superseded and record.sequence in target_sequences and record.sequence not in protected_sequences:
                    if cache_warm_suffix_tokens is not None and suffix_tokens_after > cache_warm_suffix_tokens:
                        cache_protected_count += 1
                    else:
                        replacements[record.sequence] = SUPERSEDED_READ_NOTICE
                        superseded_count += 1
                        tokens_saved += max(0, rec_tokens - notice_tokens)

        suffix_tokens_after += rec_tokens

    return PruneReport(
        replacements=replacements,
        superseded_count=superseded_count,
        cache_protected_count=cache_protected_count,
        tokens_saved=tokens_saved,
    )


def scan_fence_and_xml_blocks(text: str) -> tuple[tuple[int, int], ...]:
    """Locate outermost balanced Markdown fence and top-level lowercase XML block spans."""
    if not text:
        return ()
    ranges: list[tuple[int, int]] = []
    in_fence = False
    fence_marker = ""
    fence_start = -1
    tag_stack: list[str] = []
    xml_start = -1

    line_start = 0
    length = len(text)
    for idx in range(length + 1):
        if idx != length and text[idx] != "\n":
            continue
        line = text[line_start:idx]
        trimmed = line.lstrip()
        fence = "```" if trimmed.startswith("```") else ("~~~" if trimmed.startswith("~~~") else "")
        if fence:
            if not in_fence:
                in_fence = True
                fence_marker = fence
                fence_start = line_start
            elif fence == fence_marker:
                in_fence = False
                fence_marker = ""
                ranges.append((fence_start, idx))
                fence_start = -1
            line_start = idx + 1
            continue

        if not in_fence:
            if len(line) == len(trimmed):
                open_match = _OPENING_XML.match(trimmed)
                if open_match is not None:
                    if not tag_stack:
                        xml_start = line_start
                    tag_stack.append(open_match.group(1))
                    line_start = idx + 1
                    continue
            close_match = _CLOSING_XML.match(trimmed)
            if close_match is not None and tag_stack and tag_stack[-1] == close_match.group(1):
                tag_stack.pop()
                if not tag_stack and xml_start >= 0:
                    ranges.append((xml_start, idx))
                    xml_start = -1

        line_start = idx + 1

    if len(ranges) <= 1:
        return tuple(ranges)
    ranges.sort(key=lambda pair: pair[0])
    merged: list[tuple[int, int]] = []
    last_end = -1
    for start, end in ranges:
        if start < last_end:
            continue
        merged.append((start, end))
        last_end = end
    return tuple(merged)


def shake_text_blocks(
    text: str,
    *,
    min_block_tokens: int = DEFAULT_SHAKE_FENCE_MIN_TOKENS,
) -> tuple[str, int, int]:
    """Replace oversized balanced fenced/XML blocks in ``text`` with short stubs."""
    spans = scan_fence_and_xml_blocks(text)
    if not spans:
        return text, 0, 0
    eligible: list[tuple[int, int, str, int]] = []
    for start, end in spans:
        snippet = text[start:end]
        tokens = estimate_text_tokens(snippet)
        if tokens < min_block_tokens or tokens <= _PLACEHOLDER_TOKENS:
            continue
        stub = f"[Shaken block (~{tokens} tokens)]"
        saved = max(0, tokens - estimate_text_tokens(stub))
        if saved > 0:
            eligible.append((start, end, stub, saved))
    if not eligible:
        return text, 0, 0
    rewritten = text
    total_saved = 0
    for start, end, stub, saved in reversed(eligible):
        rewritten = rewritten[:start] + stub + rewritten[end:]
        total_saved += saved
    return rewritten, len(eligible), total_saved


def shake_records(
    records: Sequence[ContextRecord],
    *,
    skip_sequences: frozenset[int] = frozenset(),
    min_result_tokens: int = DEFAULT_SHAKE_MIN_TOKENS,
    fence_min_tokens: int = DEFAULT_SHAKE_FENCE_MIN_TOKENS,
    min_savings: int = DEFAULT_SHAKE_MIN_SAVINGS,
    protect_tokens: int = 0,
) -> ShakeReport:
    """Mechanically collapse large unprotected tool results and fenced/XML blocks."""
    seq_records = tuple(records)
    n = len(seq_records)
    if n == 0:
        return ShakeReport()

    acc_after = [0] * n
    running = 0
    for idx in range(n - 1, -1, -1):
        acc_after[idx] = running
        running += estimate_record_tokens(seq_records[idx])

    replacements: dict[int, str] = {}
    shaken_results = 0
    shaken_blocks = 0
    tokens_saved = 0

    for idx, record in enumerate(seq_records):
        if record.sequence in skip_sequences:
            continue
        if protect_tokens > 0 and acc_after[idx] < protect_tokens:
            continue
        content = record.content
        if isinstance(content, TranscriptTool):
            if is_protected_tool_record(record):
                continue
            body = tool_record_visible_text(record)
            if not body:
                continue
            body_tokens = estimate_text_tokens(body)
            if body_tokens >= min_result_tokens and body_tokens > _PLACEHOLDER_TOKENS:
                stub = f"[Shaken {content.call.tool_name} output (~{body_tokens} tokens)]"
                replacements[record.sequence] = stub
                shaken_results += 1
                tokens_saved += max(0, body_tokens - estimate_text_tokens(stub))
            else:
                rewritten, block_count, saved = shake_text_blocks(body, min_block_tokens=fence_min_tokens)
                if block_count > 0:
                    replacements[record.sequence] = rewritten
                    shaken_blocks += block_count
                    tokens_saved += saved
        elif isinstance(content, ProviderMessage):
            if content.content:
                rewritten, block_count, saved = shake_text_blocks(content.content, min_block_tokens=fence_min_tokens)
                if block_count > 0:
                    replacements[record.sequence] = rewritten
                    shaken_blocks += block_count
                    tokens_saved += saved
        elif isinstance(content, ProviderTurnResult):
            if content.output:
                rewritten, block_count, saved = shake_text_blocks(content.output, min_block_tokens=fence_min_tokens)
                if block_count > 0:
                    replacements[record.sequence] = rewritten
                    shaken_blocks += block_count
                    tokens_saved += saved

    if tokens_saved < min_savings:
        return ShakeReport()

    return ShakeReport(
        replacements=replacements,
        shaken_results=shaken_results,
        shaken_blocks=shaken_blocks,
        tokens_saved=tokens_saved,
    )


def _has_protected_uri_arg(call: ToolCall) -> bool:
    for key in ("path", "uri"):
        val = call.arguments.get(key)
        if isinstance(val, str) and val.strip().startswith(_PROTECTED_URI_SCHEMES):
            return True
    return False


def _useless_result_notice(record: ContextRecord) -> str | None:
    """Return a short elision stub for clearly empty search or no-op wait successes."""
    content = record.content
    if not isinstance(content, TranscriptTool) or content.interrupted:
        return None
    result = content.result
    if not isinstance(result, ToolSuccess):
        return None
    if is_protected_tool_record(record) or _has_protected_uri_arg(content.call):
        return None
    if result.coverage or result.changes or result.result_reference is not None:
        return None
    bounds = result.output.bounds
    if bounds.truncated or bounds.partial or bounds.reference is not None:
        return None
    text = output_visible_text(result.output).strip()
    if not text or any(scheme in text for scheme in _PROTECTED_URI_SCHEMES):
        return None
    tool_name = content.call.tool_name
    if tool_name == "glob":
        if text in ("No files found.", "No matching URIs on this page."):
            return ELIDED_EMPTY_SEARCH_NOTICE
    elif tool_name == "grep":
        if "\n" not in text and _EMPTY_GREP_RE.fullmatch(text) is not None:
            return ELIDED_EMPTY_SEARCH_NOTICE
    elif tool_name == "ast_grep":
        if "\n" not in text and _EMPTY_AST_GREP_RE.fullmatch(text) is not None:
            return ELIDED_EMPTY_SEARCH_NOTICE
    elif tool_name == "find":
        if text == _EMPTY_FIND_AUTO_TEXT:
            return ELIDED_EMPTY_SEARCH_NOTICE
        if _EMPTY_FIND_LITERAL_RE.fullmatch(text) is not None:
            return ELIDED_EMPTY_SEARCH_NOTICE
        if "\n" not in text and _EMPTY_FIND_FALLBACK_RE.fullmatch(text) is not None:
            return ELIDED_EMPTY_SEARCH_NOTICE
    elif tool_name == "wait":
        if text in _NOOP_WAIT_TEXTS:
            return ELIDED_NOOP_WAIT_NOTICE
    return None


def elide_useless_tool_results(
    records: Sequence[ContextRecord],
    *,
    all_records: Sequence[ContextRecord] | None = None,
    skip_sequences: frozenset[int] = frozenset(),
    protect_tokens: int = 0,
) -> ElisionReport:
    """Deterministically elide empty search and no-op wait ``ToolSuccess`` outputs outside the warm tail."""
    target_records = tuple(records)
    if not target_records:
        return ElisionReport()
    source = tuple(all_records) if all_records is not None else target_records
    target_sequences = {record.sequence for record in target_records}

    replacements: dict[int, str] = {}
    elided_results = 0
    tokens_saved = 0
    suffix_tokens_after = 0

    for record in reversed(source):
        rec_tokens = estimate_record_tokens(record)
        if record.sequence in target_sequences and record.sequence not in skip_sequences:
            if protect_tokens <= 0 or suffix_tokens_after >= protect_tokens:
                notice = _useless_result_notice(record)
                if notice is not None:
                    notice_tokens = estimate_text_tokens(notice)
                    if rec_tokens > notice_tokens:
                        replacements[record.sequence] = notice
                        elided_results += 1
                        tokens_saved += rec_tokens - notice_tokens
        suffix_tokens_after += rec_tokens

    return ElisionReport(
        replacements=replacements,
        elided_results=elided_results,
        tokens_saved=tokens_saved,
    )


def prepare_summary_inputs(
    covered_records: Sequence[ContextRecord],
    *,
    all_records: Sequence[ContextRecord] | None = None,
    cache_warm_suffix_tokens: int | None = None,
) -> tuple[dict[int, str], PrePruneSummary]:
    """Prune superseded reads, elide empty search/wait results, and shake large blocks before ``model_query``."""
    prune_report = prune_superseded_reads(
        covered_records,
        all_records=all_records,
        cache_warm_suffix_tokens=cache_warm_suffix_tokens,
    )
    elision_report = elide_useless_tool_results(
        covered_records,
        all_records=all_records,
        skip_sequences=frozenset(prune_report.replacements),
        protect_tokens=0,
    )
    shake_report = shake_records(
        covered_records,
        skip_sequences=frozenset(prune_report.replacements) | frozenset(elision_report.replacements),
        protect_tokens=0,
    )
    merged = {**shake_report.replacements, **elision_report.replacements, **prune_report.replacements}
    summary = PrePruneSummary(
        superseded_reads_pruned=prune_report.superseded_count,
        cache_protected_skips=prune_report.cache_protected_count,
        shaken_results=shake_report.shaken_results,
        shaken_blocks=shake_report.shaken_blocks,
        estimated_tokens_saved=prune_report.tokens_saved + elision_report.tokens_saved + shake_report.tokens_saved,
        pruned_tokens_saved=prune_report.tokens_saved,
        shaken_tokens_saved=shake_report.tokens_saved,
        elided_results=elision_report.elided_results,
        elided_tokens_saved=elision_report.tokens_saved,
    )
    return merged, summary


__all__ = [
    "DEFAULT_CACHE_WARM_SUFFIX_TOKENS",
    "DEFAULT_SHAKE_FENCE_MIN_TOKENS",
    "DEFAULT_SHAKE_MIN_SAVINGS",
    "DEFAULT_SHAKE_MIN_TOKENS",
    "DEFAULT_SHAKE_PROTECT_TOKENS",
    "ELIDED_EMPTY_SEARCH_NOTICE",
    "ELIDED_NOOP_WAIT_NOTICE",
    "SUPERSEDED_READ_NOTICE",
    "ElisionReport",
    "PrePruneSummary",
    "PruneReport",
    "ShakeReport",
    "elide_useless_tool_results",
    "estimate_record_tokens",
    "estimate_text_tokens",
    "is_artifact_recovery_read",
    "is_complete_read_record",
    "is_protected_tool_record",
    "output_visible_text",
    "prepare_summary_inputs",
    "prune_superseded_reads",
    "read_supersede_key",
    "scan_fence_and_xml_blocks",
    "shake_records",
    "shake_text_blocks",
    "tool_record_visible_text",
]
