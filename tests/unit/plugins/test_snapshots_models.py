"""Unit tests for snapshots workspace-relative URI decoding and bounded path extraction."""

from __future__ import annotations

from pathlib import Path

from voidcode.plugins.snapshots.models import extract_candidate_paths, normalize_workspace_relative


def test_normalize_workspace_relative_decodes_local_file_uris_and_rejects_escapes(tmp_path: Path) -> None:
    workspace = (tmp_path / "ws").resolve()
    workspace.mkdir()
    outside = (tmp_path / "outside.txt").resolve()
    outside.write_text("nope", encoding="utf-8")
    target = workspace / "dir with space" / "mod.py"
    target.parent.mkdir(parents=True)
    target.write_text("x = 1\n", encoding="utf-8")

    # Local file:// URI with percent-encoded space resolves inside workspace.
    assert normalize_workspace_relative(target.as_uri(), workspace) == (target.resolve(), "dir with space/mod.py")
    assert normalize_workspace_relative(f"file://localhost{target}", workspace) == (target.resolve(), "dir with space/mod.py")

    # Remote authority, .git paths, NUL bytes, and workspace escapes are rejected.
    assert normalize_workspace_relative(f"file://remote-host{target}", workspace) is None
    assert normalize_workspace_relative(outside.as_uri(), workspace) is None
    assert normalize_workspace_relative((workspace / ".git" / "config").as_uri(), workspace) is None
    assert normalize_workspace_relative("a.py\0b.py", workspace) is None


def test_extract_candidate_paths_covers_lsp_apply_and_ast_grep_targets(tmp_path: Path) -> None:
    workspace = (tmp_path / "ws").resolve()
    (workspace / "src").mkdir(parents=True)
    a_py = (workspace / "src" / "a.py").resolve()
    b_py = (workspace / "src" / "b.py").resolve()
    old_py = (workspace / "src" / "old.py").resolve()
    new_py = (workspace / "src" / "new.py").resolve()
    created_py = (workspace / "src" / "created.py").resolve()
    ext_py = (tmp_path / "outside.py").resolve()

    lsp_args: dict[str, object] = {
        "workspace_edit": {
            "changes": {
                a_py.as_uri(): [{"range": {}, "newText": "edited"}],
                ext_py.as_uri(): [{"range": {}, "newText": "ignored"}],
            },
            "documentChanges": [
                {"textDocument": {"uri": b_py.as_uri(), "version": 1}, "edits": []},
                {"kind": "create", "uri": created_py.as_uri()},
                {"kind": "rename", "oldUri": old_py.as_uri(), "newUri": new_py.as_uri()},
            ],
        },
        "expected_hashes": {
            "src/hash_only.py": "0" * 64,
        },
    }
    extracted_lsp = {rel for _path, rel in extract_candidate_paths(lsp_args, workspace)}
    assert extracted_lsp == {
        "src/a.py",
        "src/b.py",
        "src/created.py",
        "src/old.py",
        "src/new.py",
        "src/hash_only.py",
    }

    ast_args: dict[str, object] = {
        "pattern": "foo($X)",
        "rewrite": "bar($X)",
        "apply": True,
        "targets": [
            {"path": "src/a.py", "expectedHash": "a" * 64},
            {"path": "src/b.py", "expectedHash": "b" * 64},
        ],
    }
    extracted_ast = {rel for _path, rel in extract_candidate_paths(ast_args, workspace)}
    assert extracted_ast == {"src/a.py", "src/b.py"}


def test_extract_candidate_paths_bounds_depth_and_count(tmp_path: Path) -> None:
    workspace = (tmp_path / "ws").resolve()
    workspace.mkdir()

    # Depth > 5 inside nested known collection keys is ignored.
    deep_args: dict[str, object] = {
        "edits": {
            "edits": {
                "edits": {
                    "edits": {
                        "edits": {
                            "edits": {"path": "too_deep.py"},
                        }
                    }
                }
            }
        }
    }
    assert extract_candidate_paths(deep_args, workspace) == ()

    # More than 128 paths caps cleanly at 128 without unbounded traversal.
    many_args: dict[str, object] = {"targets": [{"path": f"f_{i:03d}.py"} for i in range(150)]}
    extracted_many = extract_candidate_paths(many_args, workspace)
    assert len(extracted_many) == 128
