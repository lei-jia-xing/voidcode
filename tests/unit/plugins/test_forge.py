"""Forge resources over deterministic REST and CLI responses."""

from __future__ import annotations

import gzip
import json
import os
import subprocess
from concurrent.futures import CancelledError
from pathlib import Path

import httpx
import pytest

from voidcode.plugins.forge import create_plugin
from voidcode.plugins.forge.config import ForgeConfig, parse_remote_repo_slug
from voidcode.sdk import AbortSignal, ResourceEnumRequest, ResourceReadRequest, ResourceSearchRequest
from voidcode.sdk.testing import MemoryArtifactStore, make_resource_caller


def _resources(**options: object) -> MemoryArtifactStore:
    plugin = create_plugin({"repo": "acme/project", "backend": "http", **options})
    return MemoryArtifactStore(readers=plugin.resource_readers)


@pytest.fixture
def api(monkeypatch: pytest.MonkeyPatch):
    responses: dict[str, object] = {}
    requests: list[httpx.Request] = []

    def handle(_transport, request: httpx.Request):
        assert request.method == "GET"
        requests.append(request)
        value = responses[request.url.raw_path.decode()]
        if isinstance(value, httpx.Response):
            return value
        return httpx.Response(200, json=value)

    for name in ("GH_TOKEN", "GITHUB_TOKEN", "GITLAB_TOKEN", "CI_JOB_TOKEN"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", handle)
    return responses, requests


def test_github_pr_listing_is_lazy_filters_before_paging_and_ignores_link_hosts(api) -> None:
    data, requests = api
    path = "/repos/acme/project/pulls?state=open&per_page=50&page="
    first = [{"number": i, "title": f"Test {i}", "state": "open"} for i in (1, 2, 3)]
    data[path + "1"] = httpx.Response(200, json=first, headers={"Link": '<https://other.example/next>; rel="next"'})
    data[path + "2"] = [{"number": 42, "title": "Next", "state": "open"}]
    resources = _resources()
    page = resources.enumerate_resource(ResourceEnumRequest("pr://", limit=1))
    assert page.next_offset == 2 and page.total_count is None
    assert [entry.uri for entry in page.entries] == ["pr://1"]
    assert len(requests) == 1
    page = resources.enumerate_resource(ResourceEnumRequest("pr://", pattern="*2", offset=2))
    assert [entry.uri for entry in page.entries] == ["pr://42"]
    assert all(r.url.host == "api.github.com" for r in requests)
    page = resources.search_resource(ResourceSearchRequest("pr://", "next", ignore_case=True))
    assert page.matches[0].uri == "pr://42"
    assert "pr://42" in resources.read_resource(ResourceReadRequest("pr://", offset=5)).output.text


def test_github_pr_issue_comments_and_diff_are_separate_documents(api, monkeypatch: pytest.MonkeyPatch) -> None:
    data, requests = api
    monkeypatch.setenv("GH_TOKEN", "secret-credential")
    resources = _resources()
    repo = "/repos/acme/project"
    pr = {"number": 9, "title": "Fix bug", "body": "description", "state": "open", "head": {"ref": "branch"}, "base": {"ref": "main"}}
    data[repo + "/pulls/9"] = pr
    data[repo + "/issues/9/comments?per_page=50&page=1"] = [{"user": {"login": "alex"}, "body": "one\ntwo"}]
    data[repo + "/pulls/9/comments?per_page=50&page=1"] = [{"path": "main.py", "line": 12, "body": "fixed"}]
    page = resources.read_resource(ResourceReadRequest("pr://9"))
    assert "branch -> main" in page.output.text and "pr://9/diff" in page.output.text
    assert "@alex one\ntwo" in page.output.text and "main.py:12 fixed" in page.output.text
    assert all(r.headers["authorization"] == "Bearer secret-credential" for r in requests)
    assert "secret-credential" not in str(page)
    assert [e.uri for e in resources.enumerate_resource(ResourceEnumRequest("pr://9")).entries] == ["pr://9", "pr://9/diff"]
    monkeypatch.setenv("GH_TOKEN", "rotated-credential")
    data[repo + "/pulls/9"] = httpx.Response(200, text="@@\n-old\n+new\n")
    result = resources.search_resource(ResourceSearchRequest("pr://9/diff", r"^\+", regex=True))
    assert [(m.text, m.line) for m in result.matches] == [("+new", 3)]
    assert requests[-1].headers["accept"] == "application/vnd.github.diff"
    assert requests[-1].headers["authorization"] == "Bearer rotated-credential"
    data[repo + "/issues/9"] = {**pr, "pull_request": {}}
    data[repo + "/issues?state=open&per_page=50&page=1"] = [data[repo + "/issues/9"], {**pr, "number": 7}]
    assert resources.read_resource(ResourceReadRequest("issue://9")) is None
    assert [e.uri for e in resources.enumerate_resource(ResourceEnumRequest("issue://")).entries] == ["issue://7"]


def test_github_ci_follows_signed_log_location_without_credentials_and_skips_successes(api, monkeypatch: pytest.MonkeyPatch) -> None:
    data, requests = api
    monkeypatch.setenv("GITHUB_TOKEN", "sensitive-test-token")
    base = "/repos/acme/project/actions"
    run = {"id": 5, "name": "Build", "status": "completed", "conclusion": "failure"}
    data[base + "/runs?per_page=50&page=1"] = {"workflow_runs": [run]}
    data[base + "/runs/5"] = run
    data[base + "/runs/5/jobs?per_page=50&page=1"] = {"jobs": [dict(run, id=6, conclusion="success"), dict(run, id=7)]}
    data[base + "/jobs/7/logs"] = httpx.Response(302, headers={"Location": "https://storage.example/log?signature=private"})
    data["/log?signature=private"] = httpx.Response(200, text="compile\nfailed 1\nfailed 2\n")
    resources = _resources()
    assert "ci://5" in resources.read_resource(ResourceReadRequest("ci://")).output.text
    assert "ci://5/logs" in resources.read_resource(ResourceReadRequest("ci://5")).output.text
    page = resources.search_resource(ResourceSearchRequest("ci://5/logs", "failed", offset=2, limit=1))
    assert page.matches[0].text == "failed 2"
    assert requests[-1].url.host == "storage.example"
    assert "authorization" not in requests[-1].headers
    assert "private" not in str(page) and "sensitive-test-token" not in str(page)
    data[base + "/runs/5/jobs?per_page=50&page=1"] = {"jobs": [dict(run, conclusion="success")]}
    assert "No failed jobs" in resources.read_resource(ResourceReadRequest("ci://5/logs")).output.text


def test_gitlab_subgroups_notes_diffs_and_failed_job_trace(api, monkeypatch: pytest.MonkeyPatch) -> None:
    data, requests = api
    monkeypatch.setenv("CI_JOB_TOKEN", "job-token")
    base = "/api/v4/projects/org%2Fteam%2Fproject"
    merge = {"iid": 4, "title": "Patch", "state": "opened", "description": "review", "source_branch": "topic", "target_branch": "main"}
    data[base + "/merge_requests/4"] = merge
    data[base + "/merge_requests/4/notes?per_page=50&page=1"] = [{"body": "nice", "author": {"username": "sam"}}]
    data[base + "/merge_requests/4/raw_diffs"] = httpx.Response(200, text="+done")
    data[base + "/issues/2"] = dict(merge, iid=2, user_notes_count=0)
    data[base + "/pipelines/3/jobs?per_page=50&page=1"] = [{"id": 108, "status": "failed", "name": "test"}]
    data[base + "/jobs/108/trace"] = httpx.Response(200, text="test failure")
    resources = _resources(provider="gitlab", repo="org/team/project")
    text = resources.read_resource(ResourceReadRequest("pr://4")).output.text
    assert "topic -> main" in text and "@sam nice" in text
    assert "+done" in resources.read_resource(ResourceReadRequest("pr://4/diff")).output.text
    assert "review" in resources.read_resource(ResourceReadRequest("issue://2")).output.text
    assert "test failure" in resources.read_resource(ResourceReadRequest("ci://3/logs")).output.text
    assert all(request.headers["job-token"] == "job-token" and "private-token" not in request.headers for request in requests)


def test_forge_fails_visibly_and_keeps_secrets_out_of_backend_errors(api, monkeypatch: pytest.MonkeyPatch) -> None:
    data, requests = api
    monkeypatch.setenv("GH_TOKEN", "private-token")
    resources = _resources(api_base_url="https://enterprise.example/api")
    key = "/api/repos/acme/project/issues/8"
    data[key] = httpx.Response(404)
    assert resources.read_resource(ResourceReadRequest("issue://8")) is None
    assert "authorization" not in requests[-1].headers
    for status, expected in ((403, PermissionError), (429, OSError), (500, OSError)):
        data[key] = httpx.Response(status, text="private-token")
        with pytest.raises(expected, match=str(status)) as err:
            resources.read_resource(ResourceReadRequest("issue://8"))
        assert "private-token" not in str(err.value)
    data[key] = {"number": "private-token", "title": "issue"}
    with pytest.raises(OSError, match="invalid forge") as err:
        resources.read_resource(ResourceReadRequest("issue://8"))
    assert "private-token" not in str(err.value)
    data[key] = {"number": 8, "title": "title", "state": "open"}
    data[key + "/comments?per_page=50&page=1"] = httpx.Response(403)
    with pytest.raises(PermissionError):
        resources.read_resource(ResourceReadRequest("issue://8"))
    data[key] = httpx.Response(200, stream=httpx.ByteStream(gzip.compress(b"x" * (5 * 1024 * 1024))), headers={"Content-Encoding": "gzip"})
    with pytest.raises(OSError, match="exceeds"):
        resources.read_resource(ResourceReadRequest("issue://8"))


@pytest.mark.parametrize("token", ["title", 'escaped-"token'])
def test_forge_redacts_decoded_fields_without_altering_response_keys(api, monkeypatch: pytest.MonkeyPatch, token: str) -> None:
    data, _ = api
    monkeypatch.setenv("GH_TOKEN", token)
    issue = {"number": 7, "title": f"Leaked {token}", "body": token, "state": "open", "comments": 0}
    data["/repos/acme/project/issues/7"] = issue
    data["/repos/acme/project/issues?state=open&per_page=50&page=1"] = [issue]
    resources = _resources()
    assert resources.read_resource(ResourceReadRequest("issue://7")).output.text.count("[redacted]") == 2
    assert "Leaked [redacted]" in resources.enumerate_resource(ResourceEnumRequest("issue://")).entries[0].label
    assert not resources.search_resource(ResourceSearchRequest("issue://7", token)).matches


def test_forge_rejects_a_wrong_list_envelope_and_missing_required_fields(api) -> None:
    data, _ = api
    path = "/repos/acme/project/actions/runs?per_page=50&page=1"
    for response in ([], {"jobs": []}, {"workflow_runs": [{"id": 1}]}):
        data[path] = response
        with pytest.raises(OSError, match="invalid forge"):
            _resources().enumerate_resource(ResourceEnumRequest("ci://"))


def test_forge_validates_before_requests_and_honors_cancellation(api) -> None:
    _, requests = api
    for cfg in (
        {"repo": "a/.."},
        {"token_env": "X=1"},
        {"token": "unsafe"},
        {"api_base_url": "https://user:secret@example.com"},
        {"timeout_seconds": 0},
    ):
        with pytest.raises(ValueError):
            create_plugin(cfg)
    for uri in ("pr://0", "issue://1/notes", "ci://2?token=bad", "pr://-1", "pr://٣", "ci://1/../../", "pr://1/diff#other"):
        with pytest.raises(ValueError):
            _resources().read_resource(ResourceReadRequest(uri))
    caller = make_resource_caller(abort_signal=AbortSignal(cancelled=True))
    resources = MemoryArtifactStore(readers=create_plugin().resource_readers, caller=caller)
    with pytest.raises(CancelledError):
        resources.read_resource(ResourceReadRequest("ci://"))
    assert requests == []


@pytest.mark.skipif(os.name == "nt", reason="POSIX test executable")
def test_github_cli_uses_get_and_never_echoes_its_stderr(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    gh = tmp_path / "gh"
    result = json.dumps({"number": 1, "title": "CLI", "state": "open", "comments": 0, "review_comments": 0})
    gh.write_text(
        "#!/bin/sh\n"
        'test "$1" = api && test "$5" = GET || exit 1\n'
        "echo 'credential-in-stderr' >&2\n"
        'case "$9" in\n'
        f"  /repos/acme/project/pulls/1) printf 'HTTP/2.0 200 OK\\r\\n\\r\\n%s' '{result}' ;;\n"
        "  *) printf 'HTTP/2.0 403 Forbidden\\r\\n\\r\\n'; exit 1 ;;\nesac\n"
    )
    gh.chmod(0o755)
    monkeypatch.setenv("PATH", str(tmp_path))
    resources = _resources(backend="cli")
    assert "CLI" in resources.read_resource(ResourceReadRequest("pr://1")).output.text
    with pytest.raises(PermissionError) as err:
        resources.read_resource(ResourceReadRequest("pr://2"))
    assert "credential-in-stderr" not in str(err.value)


def test_forge_origin_must_match_the_selected_host(tmp_path: Path, api) -> None:
    data, requests = api
    gitlab = ForgeConfig(provider="gitlab")
    assert parse_remote_repo_slug("git@gitlab.com:team/subgroup/repo.git", gitlab) == "team/subgroup/repo"
    company = ForgeConfig(provider="gitlab", api_base_url="https://git.example/api/v4")
    assert parse_remote_repo_slug("ssh://git@git.example:2200/team/sub/repo.git", company) == "team/sub/repo"
    with pytest.raises(ValueError) as err:
        parse_remote_repo_slug("https://user:private-token@github.com/../repo.git", ForgeConfig())
    assert "private-token" not in str(err.value)
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    subprocess.run(["git", "-C", str(tmp_path), "remote", "add", "origin", "https://user:private-token@github.com/acme/project.git"], check=True)
    resources = MemoryArtifactStore(readers=create_plugin({"backend": "http"}).resource_readers, caller=make_resource_caller(workspace=tmp_path))
    data["/repos/acme/project/issues?state=open&per_page=50&page=1"] = []
    assert "private-token" not in str(resources.read_resource(ResourceReadRequest("issue://")))
    requests.clear()
    subprocess.run(["git", "-C", str(tmp_path), "remote", "set-url", "origin", "git@git.example:private/repo.git"], check=True)
    with pytest.raises(ValueError, match="API host") as err:
        resources.read_resource(ResourceReadRequest("issue://"))
    assert "private/repo" not in str(err.value)
    assert requests == []
