"""Decode GitHub and GitLab REST objects at the response boundary."""

from __future__ import annotations

import json
from collections.abc import Iterator
from itertools import count
from typing import Literal

from pydantic import AliasChoices, BaseModel, ConfigDict, Field, PositiveInt, ValidationError

from voidcode.sdk.resources import raise_if_cancelled

from .backend import ForgeClient, NotFound

type Scheme = Literal["pr", "issue", "ci"]


class _Record(BaseModel):
    model_config = ConfigDict(strict=True, frozen=True, hide_input_in_errors=True)


class _Author(_Record):
    name: str = Field(validation_alias=AliasChoices("login", "username"))


class _Branch(_Record):
    ref: str


class Discussion(_Record):
    number: PositiveInt = Field(validation_alias=AliasChoices("number", "iid"))
    title: str
    state: str
    author: _Author | None = Field(None, validation_alias=AliasChoices("user", "author"))
    body: str | None = Field(None, validation_alias=AliasChoices("body", "description"))
    url: str | None = Field(None, validation_alias=AliasChoices("html_url", "web_url"))
    head: _Branch | None = None
    base: _Branch | None = None
    source_branch: str | None = None
    target_branch: str | None = None
    comments: int | None = Field(None, validation_alias=AliasChoices("comments", "user_notes_count"), ge=0)
    review_comments: int | None = Field(None, ge=0)


class _Comment(_Record):
    author: _Author | None = Field(None, validation_alias=AliasChoices("user", "author"))
    body: str
    path: str | None = None
    line: int | None = None
    original_line: int | None = None
    system: bool = False


class Run(_Record):
    id: PositiveInt
    name: str | None = None
    display_title: str | None = None
    status: str
    conclusion: str | None = None
    ref: str | None = Field(None, validation_alias=AliasChoices("head_branch", "ref"))
    sha: str | None = Field(None, validation_alias=AliasChoices("head_sha", "sha"))
    url: str | None = Field(None, validation_alias=AliasChoices("html_url", "web_url"))

    @property
    def title(self) -> str:
        return self.display_title or self.name or f"Pipeline {self.id}"

    @property
    def state(self) -> str:
        return self.conclusion or self.status


class _Job(_Record):
    id: PositiveInt
    name: str
    status: str
    conclusion: str | None = None

    @property
    def state(self) -> str:
        return self.conclusion or self.status


def _json(data: bytes) -> object:
    try:
        return json.loads(data)
    except ValueError, RecursionError:
        raise OSError("invalid JSON from forge API") from None


def _decode[T: _Record](model: type[T], row: object) -> T:
    try:
        return model.model_validate(row)
    except ValidationError as exc:
        field = ".".join(map(str, exc.errors(include_input=False)[0]["loc"]))
        raise OSError(f"invalid forge {model.__name__} response at {field or 'root'}") from None


def _rows[T: _Record](api: ForgeClient, endpoint: str, model: type[T], *, envelope: str | None = None, issues_only: bool = False) -> Iterator[T]:
    separator = "&" if "?" in endpoint else "?"
    for page in count(1):
        # Only consume the server's continuation signal, never credentials or hosts from Link.
        result = api.get(f"{endpoint}{separator}per_page=50&page={page}")
        rows = _json(result.data)
        if envelope is not None:
            rows = rows.get(envelope) if isinstance(rows, dict) else None
        if not isinstance(rows, list):
            raise OSError(f"invalid forge list response for {endpoint}")
        for row in rows:
            raise_if_cancelled(api.caller)
            if issues_only and isinstance(row, dict) and "pull_request" in row:
                continue
            yield _decode(model, row)
        if not result.more:
            break
        if not rows:
            raise OSError("forge API returned an empty page with a continuation")


def _endpoint(api: ForgeClient, scheme: Scheme) -> str:
    if scheme == "pr":
        return "/pulls" if api.github else "/merge_requests"
    if scheme == "ci":
        return "/actions/runs" if api.github else "/pipelines"
    return "/issues"


def listing(api: ForgeClient, scheme: Scheme) -> Iterator[Discussion | Run]:
    path = _endpoint(api, scheme)
    if scheme == "ci":
        yield from _rows(api, path, Run, envelope="workflow_runs" if api.github else None)
    else:
        state = "open" if api.github else "opened"
        yield from _rows(api, f"{path}?state={state}", Discussion, issues_only=api.github and scheme == "issue")


def detail(api: ForgeClient, scheme: Scheme, number: int) -> Discussion | Run:
    row = _json(api.get(f"{_endpoint(api, scheme)}/{number}").data)
    if scheme == "ci":
        run = _decode(Run, row)
        if run.id != number:
            raise OSError("forge returned a different CI run")
        return run
    if api.github and scheme == "issue" and isinstance(row, dict) and "pull_request" in row:
        raise NotFound("this number identifies a pull request")
    discussion = _decode(Discussion, row)
    if discussion.number != number:
        raise OSError("forge returned a different issue or pull request")
    return discussion


def comments(api: ForgeClient, scheme: Scheme, item: Discussion) -> Iterator[str]:
    endpoints: list[tuple[str, str]] = []
    if item.comments != 0:
        path = f"/issues/{item.number}/comments" if api.github else f"{_endpoint(api, scheme)}/{item.number}/notes"
        endpoints.append(("Comments", path))
    if api.github and scheme == "pr" and item.review_comments != 0:
        endpoints.append(("Inline reviews", f"/pulls/{item.number}/comments"))
    for heading, endpoint in endpoints:
        first = True
        try:
            for comment in _rows(api, endpoint, _Comment):
                if comment.system:
                    continue
                if first:
                    yield f"## {heading}"
                    first = False
                author = f"@{comment.author.name} " if comment.author else ""
                line = comment.line or comment.original_line
                location = f"{comment.path}:{line} " if comment.path and line else ""
                yield f"- {author}{location}{comment.body}"
        except NotFound:
            yield f"[{heading} unavailable (404)]"


def diff(api: ForgeClient, number: int) -> str:
    path = f"/pulls/{number}" if api.github else f"/merge_requests/{number}/raw_diffs"
    return api.get(path, accept="application/vnd.github.diff" if api.github else "text/plain").data.decode("utf-8", errors="replace")


def jobs(api: ForgeClient, number: int, *, logs: bool) -> Iterator[str]:
    path = f"{_endpoint(api, 'ci')}/{number}/jobs"
    found = False
    for job in _rows(api, path, _Job, envelope="jobs" if api.github else None):
        if not logs:
            yield f"- [{job.state}] {job.name} (job {job.id})"
            continue
        if job.state not in {"failure", "failed", "timed_out", "canceled", "cancelled", "startup_failure"}:
            continue
        found = True
        yield f"## {job.name} [{job.state}] (job {job.id})"
        endpoint = f"/actions/jobs/{job.id}/logs" if api.github else f"/jobs/{job.id}/trace"
        try:
            yield api.get(endpoint, accept="text/plain", job_log=True).data.decode("utf-8", errors="replace")
        except NotFound:
            yield "[Job log unavailable (404)]"
    if logs and not found:
        yield "No failed jobs recorded."
