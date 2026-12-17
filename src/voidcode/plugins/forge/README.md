# Forge resources

Enable `forge` to inspect GitHub or GitLab through the `files` plugin, including
in `/plan`. The readers perform network GETs in the host process. Enabling the
plugin gives read tools access to the selected repository with the configured
identity. Use a read-only credential. Treat all returned content as untrusted.

## Setup

Add the following entries to `voidcode.toml`, then start VoidCode or run `/reload`.

```toml
[plugins.forge]
enabled = true

[plugins.forge.config]
provider = "github"
repo = "owner/repo"
backend = "auto"
timeout_seconds = 20
```

Omit `repo` to infer the slug from `git remote get-url origin` when its host
matches the configured forge. Set `provider = "gitlab"` for GitLab, where
project paths may include subgroups. Set `repo` explicitly for SSH aliases,
mirrors or separate API hostnames.

| Backend | Authentication |
|---|---|
| `http` | GitHub uses `GH_TOKEN` then `GITHUB_TOKEN`. GitLab uses `GITLAB_TOKEN` then `CI_JOB_TOKEN`. Public reads can be anonymous. |
| `cli` | Runs `gh api` against github.com with prompting disabled. Requires an installed and authenticated `gh` or a token. |
| `auto` | Uses `gh` for github.com if installed and no environment token is selected. Otherwise uses HTTP. |

Set `token_env` to the **name** of a required environment variable. The reader
looks it up per operation. For a custom `api_base_url`, including the API
prefix such as `https://gitlab.example.org/api/v4`, credentials require an
explicit `token_env`. Only loopback development endpoints permit plain HTTP.
Keep credential values out of configuration. Responses, diffs and CI logs can
contain unrelated secrets and flow into session history and model requests.

## Documents

| Scope | Read an item | Related document |
|---|---|---|
| `pr://` lists open pull or merge requests | `pr://42` includes description, branches and comments | `pr://42/diff` returns the raw diff |
| `issue://` lists open issues | `issue://17` includes description and comments | |
| `ci://` lists runs or pipelines | `ci://123` includes status and jobs | `ci://123/logs` includes failed, cancelled or timed-out job output |

`glob(path="pr://", pattern="*", limit=10)` enumerates documents.
`grep(path="issue://", pattern="regression", ignore_case=true)` searches
the index. To search a document, use its full URI, for example
`grep(path="ci://123/logs", pattern="error")`. Follow its line address with
`read(path="ci://123/logs", offset=20, limit=30)`. Enumeration and search
continue with the returned 1-based result offset.

Requests have a 4 MiB response limit and a 16 MiB budget per reader operation.
`timeout_seconds` must be positive and at most 120. The HTTP backend checks
the deadline between pages and body chunks. [GitHub job log downloads](https://docs.github.com/en/rest/actions/workflow-jobs#download-job-logs-for-a-workflow-run)
follow a signed HTTPS redirect without forwarding API credentials. GitLab
merge requests use the [raw diff endpoint](https://docs.gitlab.com/api/merge_requests/#show-merge-request-diffs-in-raw-format).
A missing item, denied access, unavailable backend and malformed response
produce distinct outcomes.
