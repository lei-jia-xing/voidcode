from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path

import pytest

from voidcode.cli import main
from voidcode.core.artifacts import ArtifactStore
from voidcode.core.processes import ProcessHost, ProcessRegistry
from voidcode.core.state_lock import StateDirectoryBusy, state_directory_lease
from voidcode.core.storage.store import DATABASE_FILENAME, EventDraft, SessionStatus, SqliteStore, StagedStateUpdate
from voidcode.maintenance.pruning import prune_state_branch
from voidcode.maintenance.state_gc import collect_state_garbage


def _artifact(store: ArtifactStore, data: bytes) -> str:
    spill_id, spill = store.start_spill("text/plain", owner="probe")
    spill.append(data)
    digest, _, _ = store.finish(spill_id)
    return digest


def test_state_gc_traces_retained_roots_and_cas_edges_before_sweeping(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    state = tmp_path / "state"
    artifacts = ArtifactStore(state / "artifacts")
    leaf = _artifact(artifacts, b"leaf")
    inside = _artifact(artifacts, b"x" * (1024 * 1024 - 34) + f"artifact://{leaf}".encode())
    root = _artifact(artifacts, f"artifact://{inside}".encode())
    private = _artifact(artifacts, b"private root")
    unused = _artifact(artifacts, b"unused")
    stale = _artifact(artifacts, b"stale media")
    (artifacts.root / stale).unlink()
    snapshots = state / "private"
    snapshots.mkdir()
    (snapshots / "snapshot.json").write_text(json.dumps({"reference": private.upper()}))

    with SqliteStore(state / DATABASE_FILENAME) as store:
        revision = store.put_revision({})
        other = str(tmp_path / "other-workspace")
        store.record_workspace_revision(other, revision)
        store.create_session("retained", other, revision)
        for version, payload in enumerate(({"reference": root}, {})):
            store.commit_staged(
                "retained",
                revision_id=revision,
                run_id="run",
                events=(),
                status=SessionStatus.COMPLETED,
                staged_state=(StagedStateUpdate("probe", "session", "retained", payload, version, 1),),
            )

    args = ["--workspace", str(workspace), "--state-dir", str(state), "state", "gc"]
    assert main(args) == 0
    plan = json.loads(capsys.readouterr().out)
    assert not plan["applied"]
    assert {entry["sha256"]: entry["files"] for entry in plan["artifacts"]} == {unused: 2, stale: 1}
    assert (artifacts.root / unused).is_file()
    with state_directory_lease(state), pytest.raises(StateDirectoryBusy, match="in use"):
        collect_state_garbage(state, apply=True)
    assert main([*args, "--confirm"]) == 0
    result = json.loads(capsys.readouterr().out)
    assert result == {**plan, "applied": True}
    assert {path.name for path in artifacts.root.iterdir()} == {
        name for digest in (root, inside, leaf, private) for name in (digest, f"{digest}.media")
    }
    assert collect_state_garbage(state, apply=True).artifacts == ()


def test_state_gc_reclaims_a_reference_after_its_branch_is_pruned(tmp_path: Path) -> None:
    artifacts = ArtifactStore(tmp_path / "artifacts")
    digest = _artifact(artifacts, b"archived output")
    workspace = str(tmp_path / "workspace")
    with SqliteStore(tmp_path / DATABASE_FILENAME) as store:
        revision = store.put_revision({})
        store.record_workspace_revision(workspace, revision)
        store.create_session("branch", workspace, revision)
        store.commit_staged(
            "branch",
            run_id="run",
            revision_id=revision,
            events=(EventDraft("probe.output", "test", "probe", {"uri": f"artifact://{digest}"}),),
            status=SessionStatus.COMPLETED,
        )
        store.set_session_archived("branch", workspace=workspace, archived=True)
    assert collect_state_garbage(tmp_path, apply=True).artifacts == ()
    prune_state_branch(tmp_path, workspace=workspace, session_id="branch")
    result = collect_state_garbage(tmp_path, apply=True)
    assert [entry.sha256 for entry in result.artifacts] == [digest]
    assert not (artifacts.root / digest).exists()


def test_state_gc_requires_evidence_for_a_nonempty_artifact_store(tmp_path: Path) -> None:
    artifacts = ArtifactStore(tmp_path / "artifacts")
    digest = _artifact(artifacts, b"data without a database")
    with pytest.raises(FileNotFoundError, match="database does not exist"):
        collect_state_garbage(tmp_path, apply=True)
    assert (artifacts.root / digest).is_file()


def test_state_gc_only_reclaims_expired_unreferenced_spools_without_live_writers(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    state = tmp_path / "state"
    workspace = str(tmp_path / "workspace")
    Path(workspace).mkdir()
    spool = state / "process-spool"
    host = ProcessHost(spool_dir=spool)
    processes = ProcessRegistry(host)
    artifacts = ArtifactStore(state / "artifacts")
    digest = _artifact(artifacts, b"reachable only from expired output")

    def spawn(process_id: str, script: str):
        handle = processes.spawn(
            [sys.executable, "-c", script],
            owner="probe",
            session_id="session",
            cwd=None,
            env=None,
            stdin=False,
            stdout_path=spool / f"{process_id}.stdout.log",
            stderr_path=spool / f"{process_id}.stderr.log",
            process_id=process_id,
        )
        return host.background(handle.process_id, owner="probe", session_id="session").process

    try:
        for identifier in ("expired", "referenced", "fresh"):
            output = f"artifact://{digest}" if identifier == "expired" else "output"
            spawn(identifier, f"print({output!r})").wait(timeout=15)
        busy = spawn("busy", "import time; time.sleep(50)")
        (spool / "unmanaged.stdout.log").write_bytes(b"old unmanaged output")
        cutoff = time.time() - 10 * 86_400
        for path in spool.iterdir():
            if not path.name.startswith("fresh."):
                os.utime(path, (cutoff, cutoff))
        with SqliteStore(state / DATABASE_FILENAME) as store:
            revision = store.put_revision({})
            store.record_workspace_revision(workspace, revision)
            store.create_session("session", workspace, revision)
            store.commit_staged(
                "session",
                run_id="run",
                revision_id=revision,
                events=(EventDraft("probe.output", "test", "probe", {"log_path": str(spool / "referenced.stdout.log")}),),
                status=SessionStatus.COMPLETED,
            )
        preview = collect_state_garbage(state, spool_age_days=7)
        assert preview.artifacts == ()
        assert [(item.process_id, item.files) for item in preview.process_spool] == [("busy", 3), ("expired", 3)]
        assert (spool / "expired.spool").exists()
        assert main(["--workspace", workspace, "--state-dir", str(state), "state", "gc", "--spool-age-days", "7", "--confirm"]) == 0
        applied = json.loads(capsys.readouterr().out)
        assert applied["applied"] is True
        assert [item["sha256"] for item in applied["artifacts"]] == [digest]
        assert [(item["process_id"], item["files"]) for item in applied["process_spool"]] == [("expired", 3)]
        assert not tuple(spool.glob("expired.*"))
        assert (spool / "referenced.stdout.log").is_file()
        assert (spool / "fresh.stdout.log").is_file()
        assert (spool / "unmanaged.stdout.log").is_file()
        assert (spool / "busy.stderr.log").is_file()
        assert busy.poll() is None
    finally:
        host.stop_background()
    assert [item.process_id for item in collect_state_garbage(state, spool_age_days=7, apply=True).process_spool] == ["busy"]


@pytest.mark.parametrize("linked", [False, True])
def test_state_gc_refuses_unowned_local_root_before_any_deletion(tmp_path: Path, capsys: pytest.CaptureFixture[str], linked: bool) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    state = tmp_path / "state"
    artifacts = ArtifactStore(state / "artifacts")
    digest = _artifact(artifacts, b"unused fixture")
    with SqliteStore(state / DATABASE_FILENAME):
        pass
    outside = tmp_path / "outside-state"
    (outside / "unmanaged").mkdir(parents=True)
    sentinel = outside / "unmanaged" / "keep.txt"
    sentinel.write_text("KEEP")
    root = state / "local"
    if linked:
        try:
            root.symlink_to(outside, target_is_directory=True)
        except OSError as exc:
            pytest.skip(f"directory symlinks unavailable: {exc}")
    else:
        root.write_text("NOT A DIRECTORY")
    args = ["--workspace", str(workspace), "--state-dir", str(state), "--text", "state", "gc"]
    for flags in ((), ("--confirm",)):
        assert main([*args, *flags]) != 0
        assert "local scratch root must be a regular directory" in capsys.readouterr().err
        assert sentinel.read_text() == "KEEP"
        assert (artifacts.root / digest).is_file()
        assert root.exists()
