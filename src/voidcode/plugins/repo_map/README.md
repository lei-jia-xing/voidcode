# Workspace symbol maps

`repo_map` is an optional read-only `sym://` reader. It uses locally cached
tree-sitter grammars to outline files on demand. It needs no language server,
background indexing or persistent index.

## Setup

Install the `syntax` extra and download the grammars you plan to use in
the same environment as VoidCode. Keep your other extras in the sync command.

```sh
uv sync --extra syntax
uv run python -c 'import tree_sitter_language_pack as pack; pack.download(["python", "typescript"])'
```

Add these entries to `voidcode.toml` and start VoidCode or run `/reload`.

```toml
[plugins.repo_map]
enabled = true

[plugins.repo_map.config]
respect_gitignore = true
max_files = 200
```

An absent package or required grammar produces a dependency diagnostic.
Readers never install grammars. Mixed directories report uncached languages
in the outline and flag incomplete searches. Ordinary file edits do not load
a parser or emit post-edit syntax warnings.

## Navigation with the files plugin

- `read(path="sym://src")` shows definitions grouped by file and nested scope.
  `sym://` starts at the workspace root.
- `glob(path="sym://", pattern="*.py", limit=20)` lists files with a known,
  cached parser. Enumeration skips parsing and pages beyond `max_files`.
- `grep(path="sym://src", pattern="class Parser")` returns an outline URI
  and offset. Reopen that definition with `read(path="sym://src/parser.py", offset=2)`
  using the reported offset. A label like `[L15-L22]` addresses the original
  source, so `read(path="src/parser.py", offset=15, limit=8)` reads its body.
- `grep(path="sym://src", pattern="Parser", include=["*.py"], exclude=["test_*.py"])`
  filters paths before grammar checks and the file limit. Patterns without
  slashes match filenames at any depth. Use workspace-relative globs such
  as `src/api/**/*.py` for a subtree. Exclusions win.

Paths are workspace-relative. Percent-encode literal `#`, `?` and `%` in file
names. Directory discovery skips hidden entries, symlinks, default ignored
paths and, by default, nested Git ignore rules. Read and search inspect up to
`max_files` files per scope (1–2000). When the search reports a file limit,
narrow the directory or filters. Match pagination covers only the files inspected.
Files must be UTF-8 text of at most 512 KiB. A directory outline reports
skipped files. A direct request for an unsupported file fails explicitly.
