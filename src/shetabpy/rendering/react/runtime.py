"""Persistent stdio JSON-RPC Node.js worker pool for isolated React SSR."""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
from collections.abc import Mapping
from pathlib import Path
from typing import cast

from shetabpy.exceptions import ConfigurationError, RenderError
from shetabpy.rendering.react.types import ReactConfig


class NodeSSRWorker:
    """Long-lived Node.js subprocess executing SSR requests over stdio JSON-RPC."""

    def __init__(
        self,
        worker_script: Path,
        *,
        node_executable: str = "node",
        timeout_seconds: float = 5.0,
        env_extra: Mapping[str, str] | None = None,
    ) -> None:
        self._worker_script: Path = worker_script
        self._node_executable: str = node_executable
        self._timeout_seconds: float = timeout_seconds
        self._env_extra: dict[str, str] = dict(env_extra) if env_extra is not None else {}
        self._proc: asyncio.subprocess.Process | None = None
        self._lock: asyncio.Lock = asyncio.Lock()
        self._next_id: int = 0

    @property
    def is_running(self) -> bool:
        """Return True if the underlying Node.js subprocess is currently alive."""
        return self._proc is not None and self._proc.returncode is None

    @property
    def pid(self) -> int | None:
        """Return the OS process ID of the active Node worker, or None."""
        return self._proc.pid if self.is_running and self._proc is not None else None

    async def _spawn(self) -> None:
        if not self._worker_script.is_file():
            raise ConfigurationError(
                f"React SSR worker script {self._worker_script.as_posix()!r} was not found. "
                "Run `shetabpy build` first."
            )

        env = os.environ.copy()
        env.update(self._env_extra)
        try:
            self._proc = await asyncio.create_subprocess_exec(
                self._node_executable,
                str(self._worker_script),
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                env=env,
            )
        except OSError as exc:
            raise ConfigurationError(
                f"Failed to start Node.js SSR worker using {self._node_executable!r}: {exc}"
            ) from exc

    async def start(self) -> None:
        """Start the Node.js worker process if it is not already running."""
        async with self._lock:
            if not self.is_running:
                await self._spawn()

    async def _terminate_locked(self) -> None:
        proc = self._proc
        self._proc = None
        if proc is None:
            return
        if proc.stdin is not None and not proc.stdin.is_closing():
            with contextlib.suppress(OSError):
                proc.stdin.close()
        if proc.returncode is None:
            try:
                await asyncio.wait_for(proc.wait(), timeout=1.0)
            except TimeoutError:
                proc.terminate()
                try:
                    await asyncio.wait_for(proc.wait(), timeout=2.0)
                except TimeoutError:
                    proc.kill()
                    await proc.wait()

    async def stop(self) -> None:
        """Gracefully shut down the Node.js worker process."""
        async with self._lock:
            await self._terminate_locked()

    async def _send_rpc(self, payload: dict[str, object]) -> dict[str, object]:
        async with self._lock:
            if not self.is_running:
                await self._spawn()
            proc = self._proc
            if proc is None or proc.stdin is None or proc.stdout is None:
                raise RenderError("Node.js SSR worker pipes are unavailable.")

            self._next_id += 1
            req_id = self._next_id
            payload["id"] = req_id
            encoded = (json.dumps(payload, separators=(",", ":")) + "\n").encode("utf-8")

            try:
                proc.stdin.write(encoded)
                await proc.stdin.drain()
                raw_line = await asyncio.wait_for(
                    proc.stdout.readline(),
                    timeout=self._timeout_seconds,
                )
            except TimeoutError as exc:
                await self._terminate_locked()
                raise RenderError(
                    f"React SSR worker timed out after {self._timeout_seconds}s."
                ) from exc
            except OSError as exc:
                await self._terminate_locked()
                raise RenderError(f"React SSR worker IPC failed: {exc}") from exc

            if not raw_line:
                stderr_msg = ""
                if proc.stderr is not None:
                    try:
                        stderr_bytes = await asyncio.wait_for(proc.stderr.read(4096), timeout=0.5)
                        stderr_msg = stderr_bytes.decode("utf-8", errors="replace").strip()
                    except TimeoutError:
                        stderr_msg = ""
                await self._terminate_locked()
                detail = f": {stderr_msg}" if stderr_msg else ""
                raise RenderError(f"React SSR worker exited unexpectedly{detail}")

            try:
                parsed = json.loads(raw_line.decode("utf-8"))
            except json.JSONDecodeError as exc:
                await self._terminate_locked()
                raise RenderError(f"Invalid JSON from React SSR worker: {exc}") from exc

            if not isinstance(parsed, dict):
                raise RenderError("React SSR worker returned non-object JSON payload.")
            resp = cast("dict[str, object]", parsed)
            if resp.get("id") != req_id:
                await self._terminate_locked()
                raise RenderError("React SSR worker response ID mismatch.")
            if resp.get("error") is not None:
                raise RenderError(f"React SSR error: {resp['error']}")
            return resp

    async def ping(self) -> int | None:
        """Ping the worker and return its PID to verify liveness."""
        resp = await self._send_rpc({"type": "ping"})
        raw_pid = resp.get("pid")
        return raw_pid if isinstance(raw_pid, int) else self.pid

    async def render(
        self,
        component: str,
        props: Mapping[str, object],
        *,
        location: str = "/",
    ) -> str:
        """Render *component* with *props* on the persistent Node.js worker."""
        resp = await self._send_rpc(
            {
                "type": "render",
                "component": component,
                "props": dict(props),
                "location": location,
            }
        )
        html_out = resp.get("html")
        if not isinstance(html_out, str):
            raise RenderError(f"React SSR worker did not return HTML for {component!r}.")
        return html_out


class NodeSSRPool:
    """Pool of persistent Node.js SSR workers bound to application lifecycle."""

    def __init__(
        self,
        config: ReactConfig,
        *,
        worker_script: Path | None = None,
    ) -> None:
        self._config: ReactConfig = config
        self._worker_script: Path = (
            worker_script if worker_script is not None else Path(config.ssr_dir) / "worker.mjs"
        )
        node_paths: list[str] = []
        root_nm = Path("node_modules")
        frontend_nm = Path(config.frontend_dir) / "node_modules"
        if root_nm.is_dir():
            node_paths.append(str(root_nm.resolve()))
        if frontend_nm.is_dir():
            resolved_fe = str(frontend_nm.resolve())
            if resolved_fe not in node_paths:
                node_paths.append(resolved_fe)
        env_extra = {"NODE_PATH": os.pathsep.join(node_paths)} if node_paths else {}

        self._workers: tuple[NodeSSRWorker, ...] = tuple(
            NodeSSRWorker(
                self._worker_script,
                node_executable=config.node_executable,
                timeout_seconds=config.ssr_timeout_seconds,
                env_extra=env_extra,
            )
            for _ in range(config.ssr_workers)
        )
        self._cursor: int = 0

    @property
    def workers(self) -> tuple[NodeSSRWorker, ...]:
        """Return the worker instances in this pool."""
        return self._workers

    async def startup(self) -> None:
        """Start all persistent Node.js SSR workers."""
        for worker in self._workers:
            await worker.start()

    async def shutdown(self) -> None:
        """Stop all persistent Node.js SSR workers."""
        for worker in self._workers:
            await worker.stop()

    def _next_worker(self) -> NodeSSRWorker:
        idx = self._cursor % len(self._workers)
        self._cursor += 1
        return self._workers[idx]

    async def render(
        self,
        component: str,
        props: Mapping[str, object],
        *,
        location: str = "/",
    ) -> str:
        """Render *component* with *props* using the next worker in the pool."""
        return await self._next_worker().render(component, props, location=location)


__all__ = ["NodeSSRPool", "NodeSSRWorker"]
