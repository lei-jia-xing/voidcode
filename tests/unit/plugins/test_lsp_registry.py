"""Concurrent server reuse and stale lease isolation."""

from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path
from threading import Barrier

import pytest

from voidcode.plugins.lsp.contracts import ResolvedLspServerConfig
from voidcode.plugins.lsp.server_registry import LspRegistryKey, RunningLspServer, SessionScopedLspRegistry


def test_concurrent_acquire_starts_once_and_stale_leases_leave_replacement_intact(tmp_path: Path):
    registry = SessionScopedLspRegistry()
    key = LspRegistryKey("session", "echo", tmp_path)
    config = ResolvedLspServerConfig(id="echo", command=("echo-server",))
    started = []
    barrier = Barrier(2)

    def start(process_id):
        server = RunningLspServer(config=config, process_id=process_id, workspace_root=tmp_path)
        started.append(server)
        return server

    def acquire():
        barrier.wait(timeout=5)
        return registry.acquire(key=key, config=config, start=start)

    with ThreadPoolExecutor(max_workers=2) as pool:
        first, second = [future.result(timeout=5) for future in [pool.submit(acquire), pool.submit(acquire)]]
    entry, _ = first
    assert entry is second[0]
    assert len(started) == 1
    assert {first[1], second[1]} == {"started", "reused"}
    assert entry.ref_count == 2
    registry.release(entry)
    assert entry.ref_count == 1
    registry.release(entry, invalidate=True)

    replacement, outcome = registry.acquire(key=key, config=config, start=start)
    assert outcome == "started" and replacement.server is not entry.server
    registry.release(entry)
    registry.release(entry, invalidate=True)
    assert registry._entries[key] is replacement
    assert replacement.ref_count == 1
    registry.release(replacement)
    assert not registry._entries


def test_configuration_mismatch_does_not_acquire_a_reference(tmp_path: Path):
    registry = SessionScopedLspRegistry()
    key = LspRegistryKey("session", "echo", tmp_path)
    config = ResolvedLspServerConfig(id="echo", command=("echo-server",))
    server = RunningLspServer(config=config, process_id="server", workspace_root=tmp_path)
    entry, _ = registry.acquire(key=key, config=config, start=lambda _: server)
    with pytest.raises(ValueError, match="different resolved configuration"):
        registry.acquire(key=key, config=replace(config, command=("other-server",)), start=lambda _: server)
    assert entry.ref_count == 1
    registry.release(entry)
    assert not registry._entries
