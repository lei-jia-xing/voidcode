"""MCP shutdown and the frozen passive snapshot that survives close."""

from __future__ import annotations

import asyncio
from contextlib import suppress
from dataclasses import dataclass

from ._runtime import _ManagerState, _ServerKey, logger
from .types import McpCachedServerSurface, McpCachedSurface, McpManagerState, McpToolDescriptor


@dataclass(frozen=True, slots=True)
class _ShutdownSnapshot:
    """The passive surfaces frozen at shutdown; reads keep working afterwards."""

    state: McpManagerState
    surfaces: dict[_ServerKey, McpCachedServerSurface]

    def surface_for(self, session_id: str) -> McpCachedSurface:
        return McpCachedSurface(
            servers={server: surface for (candidate_session, server), surface in self.surfaces.items() if candidate_session == session_id}
        )

    def descriptor_for(self, *, session_id: str, server_name: str, tool_name: str) -> McpToolDescriptor | None:
        surface = self.surfaces.get((session_id, server_name))
        if surface is None or surface.tools is None:
            return None
        return next((tool for tool in surface.tools if tool.tool_name == tool_name), None)


class _ShutdownMixin(_ManagerState):
    """Own manager shutdown and the post-close passive snapshot."""

    def shutdown(self) -> None:
        with self._loop_lock:
            if self._shutdown_called:
                return
            self._shutdown_called = True
            loop = self._loop
            thread = self._loop_thread
        with self._bridge_lock:
            active_bridges = list(self._elicitation_bridges_by_id.values())
            self._elicitation_bridges_by_id.clear()
            self._claimed_elicitation_ids.clear()
        for bridge in active_bridges:
            bridge.cancel_active("cancel")
        if loop is None or thread is None:
            if not self._running_servers and not self._tool_descriptors_by_server and not self._prompt_descriptors_by_server:
                self._shutdown_snapshot = self._snapshot_owned({})
                return
            try:
                self._shutdown_snapshot = asyncio.run(self._shutdown_owned())
            except Exception as exc:
                logger.warning("MCP shutdown did not complete: %s: %s", type(exc).__name__, exc)
                self._shutdown_snapshot = self._fallback_shutdown_snapshot()
            return
        try:
            snapshot = asyncio.run_coroutine_threadsafe(self._shutdown_owned(), loop).result(timeout=30.0)
        except Exception as exc:
            logger.warning("MCP shutdown did not complete: %s: %s", type(exc).__name__, exc)
        else:
            self._shutdown_snapshot = snapshot
        finally:
            if self._shutdown_snapshot is None:
                self._shutdown_snapshot = self._fallback_shutdown_snapshot()
            with suppress(RuntimeError):
                loop.call_soon_threadsafe(loop.stop)
            thread.join(timeout=30.0)
            if not thread.is_alive() and not loop.is_closed():
                loop.close()

    async def _shutdown_owned(self) -> _ShutdownSnapshot:
        surfaces = self._capture_surfaces_owned()
        keys = tuple(self._running_servers)
        results = await asyncio.gather(
            *(self._stop_running_server_owned(key, timeout=self._teardown_timeout_seconds()) for key in keys),
            return_exceptions=True,
        )
        for key, result in zip(keys, results, strict=True):
            if isinstance(result, BaseException):
                message = f"MCP[{key[1]}]: teardown failed: {type(result).__name__}: {result}"
                logger.warning("%s", message)
                self._set_server_state_owned(key=key, status="failed", error=message)
        return self._snapshot_owned(surfaces)

    def _capture_surfaces_owned(self) -> dict[_ServerKey, McpCachedServerSurface]:
        keys = (
            set(self._tool_descriptors_by_server)
            | set(self._prompt_descriptors_by_server)
            | self._invalidated_tool_surfaces
            | self._invalidated_prompt_surfaces
        )
        surfaces: dict[_ServerKey, McpCachedServerSurface] = {}
        for key in keys:
            tools = self._tool_descriptors_by_server.get(key)
            prompts = self._prompt_descriptors_by_server.get(key)
            if key in self._invalidated_tool_surfaces:
                tools = None
            if key in self._invalidated_prompt_surfaces:
                prompts = None
            surfaces[key] = McpCachedServerSurface(
                tools=None if tools is None else tuple(tools.values()),
                prompts=None if prompts is None else tuple(prompts.values()),
            )
        return surfaces

    def _snapshot_owned(self, surfaces: dict[_ServerKey, McpCachedServerSurface]) -> _ShutdownSnapshot:
        return _ShutdownSnapshot(
            state=McpManagerState(mode="managed", configuration=self._configuration, servers=dict(self._server_states)),
            surfaces=surfaces,
        )

    def _fallback_shutdown_snapshot(self) -> _ShutdownSnapshot:
        for key in tuple(self._running_servers):
            self._set_server_state_owned(
                key=key,
                status="failed",
                error="MCP shutdown did not complete; server teardown state is unknown",
            )
        return self._snapshot_owned(self._capture_surfaces_owned())
