"""Model-visible detail text and typed result bodies for ``find``."""

from __future__ import annotations

from voidcode.sdk.tools import clip_utf8_bytes

from .models import (
    FindArgs,
    FindCoverage,
    FindLocation,
    FindResultBody,
    FindStatus,
    PrescreenNote,
    RejectedVerdict,
    SkippedMatch,
    SnippetCut,
    UnjudgedCandidate,
)

_MAX_EXCERPT_LINES_PER_LOCATION = 12
_MAX_EXCERPT_BYTES_PER_LOCATION = 1024
_MAX_TOTAL_EXCERPT_BYTES = 12 * 1024


def _format_location_excerpt(excerpt: str, *, remaining_bytes: int) -> str | None:
    if remaining_bytes <= 0 or not excerpt.strip():
        return None
    excerpt_lines = excerpt.splitlines()
    truncated_lines = len(excerpt_lines) > _MAX_EXCERPT_LINES_PER_LOCATION
    if truncated_lines:
        excerpt_lines = excerpt_lines[:_MAX_EXCERPT_LINES_PER_LOCATION]
    body = "\n".join(excerpt_lines)
    if truncated_lines:
        body += "\n..."
    clipped, was_clipped = clip_utf8_bytes(body, min(_MAX_EXCERPT_BYTES_PER_LOCATION, remaining_bytes))
    if was_clipped:
        clipped += "\n..."
    return "\n".join(f"  {line}" for line in clipped.splitlines())


def _append_location_lines(lines: list[str], locations: list[FindLocation], *, span: bool) -> None:
    remaining_bytes = _MAX_TOTAL_EXCERPT_BYTES
    for location in locations:
        header = (
            f"{location.path}:{location.start_line}-{location.end_line}: {location.rationale}"
            if span
            else f"{location.path}:{location.start_line}: {location.rationale}"
        )
        lines.append(header)
        rendered_excerpt = _format_location_excerpt(location.excerpt, remaining_bytes=remaining_bytes)
        if rendered_excerpt is not None:
            lines.append(rendered_excerpt)
            remaining_bytes -= len(rendered_excerpt.encode("utf-8"))


def _literal_detail(
    args: FindArgs,
    status: FindStatus,
    locations: list[FindLocation],
    *,
    skipped: tuple[SkippedMatch, ...],
    truncated: bool,
) -> str:
    lines = [f"find [{status}]: {len(locations)} literal location(s) for {args.query!r}"]
    _append_location_lines(lines, locations, span=False)
    if skipped:
        lines.append(f"{len(skipped)} match(es) skipped as unreadable")
    if truncated:
        lines.append("screening truncated; narrow path or pattern")
    lines.append("model calls: 0 (grep only)")
    return "\n".join(lines)


def _auto_detail(
    status: FindStatus,
    locations: list[FindLocation],
    *,
    dropped_results: int,
    rejected: list[RejectedVerdict],
    declined: int,
    unjudged: list[UnjudgedCandidate],
    snippet_cuts: tuple[SnippetCut, ...],
    dropped_terms: list[str],
    prescreen_notes: list[PrescreenNote],
    truncated: bool,
    reasons: list[str],
) -> str:
    lines = [f"find [{status}]: {len(locations)} verified location(s)"]
    _append_location_lines(lines, locations, span=True)
    if dropped_results:
        lines.append(f"showing {len(locations)} of {len(locations) + dropped_results} verified location(s); raise limit to include more")
    if declined:
        lines.append(f"{declined} candidate(s) declined by the judge")
    if unjudged:
        suffix = ". This is not evidence of absence; use grep." if not locations else ""
        lines.append(f"{len(unjudged)} candidate(s) received no verdict; judge coverage is incomplete{suffix}")
    for rejection in rejected:
        lines.append(f"rejected {rejection.get('path')}:{rejection.get('line')} ({rejection.get('reason')})")
    if snippet_cuts:
        lines.append(f"judge snippet caps applied to {len(snippet_cuts)} file(s)")
    if dropped_terms:
        lines.append(f"{len(dropped_terms)} query term(s) dropped by the keyword cap: {', '.join(dropped_terms)}")
    failed_terms = [str(note["keyword"]) for note in prescreen_notes if "error" in note and "keyword" in note]
    if failed_terms:
        lines.append(f"prescreen failed for {len(failed_terms)} term(s): {', '.join(failed_terms)}")
    if truncated:
        lines.extend(f"screening truncated: {reason}" for reason in reasons)
    lines.append("model calls: 1")
    return "\n".join(lines)


def _build_body(
    *,
    status: FindStatus,
    detail: str,
    locations: list[FindLocation],
    keywords: tuple[str, ...],
    dropped: tuple[str, ...],
    prescreen: tuple[PrescreenNote, ...],
    screened: tuple[str, ...],
    judged: tuple[str, ...],
    skipped: tuple[SkippedMatch, ...],
    unjudged: tuple[UnjudgedCandidate, ...],
    snippet_cuts: tuple[SnippetCut, ...],
    rejected: tuple[RejectedVerdict, ...],
    declined: int,
    dropped_results: int,
    truncated: bool,
    reasons: tuple[str, ...],
    model_calls: int,
) -> FindResultBody:
    return FindResultBody(
        status=status,
        detail=detail,
        locations=tuple(locations),
        coverage=FindCoverage(
            keywords=keywords,
            dropped_terms=dropped,
            prescreen=prescreen,
            screened_files=screened,
            judged_files=judged,
            skipped=skipped,
            unjudged=unjudged,
            snippet_cuts=snippet_cuts,
            rejected=rejected,
            declined=declined,
            dropped_results=dropped_results,
            truncated=truncated,
            truncation_reasons=reasons,
            model_calls=model_calls,
        ),
        cost={"model_calls": model_calls, "candidates_judged": len(judged)},
    )
