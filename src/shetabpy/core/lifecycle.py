"""Application lifecycle management and ASGI Lifespan protocol support."""

from __future__ import annotations

import inspect
from collections.abc import Awaitable, Callable
from typing import Literal

from shetabpy.core.asgi import LifespanScope, Receive, Send
from shetabpy.exceptions import LifecycleError

LifecycleHook = Callable[[], Awaitable[None] | None]
LifecycleState = Literal["created", "starting", "running", "stopping", "stopped", "failed"]


async def _invoke_hook(hook: LifecycleHook) -> None:
    result = hook()
    if inspect.isawaitable(result):
        await result


class LifecycleManager:
    """Manages ordered startup (FIFO) and shutdown (LIFO) application hooks."""

    def __init__(self) -> None:
        self._startup_hooks: list[LifecycleHook] = []
        self._shutdown_hooks: list[LifecycleHook] = []
        self._state: LifecycleState = "created"

    @property
    def state(self) -> LifecycleState:
        """Return the current lifecycle state."""
        return self._state

    def on_startup(self, hook: LifecycleHook) -> LifecycleHook:
        """Register a startup hook (executed in FIFO order) and return it."""
        self._startup_hooks.append(hook)
        return hook

    def on_shutdown(self, hook: LifecycleHook) -> LifecycleHook:
        """Register a shutdown hook (executed in LIFO order) and return it."""
        self._shutdown_hooks.append(hook)
        return hook

    async def startup(self) -> None:
        """Execute startup hooks in FIFO order; roll back via shutdown hooks on failure."""
        if self._state == "running":
            return
        self._state = "starting"
        try:
            for hook in self._startup_hooks:
                await _invoke_hook(hook)
        except Exception as exc:
            self._state = "failed"
            rollback_errors = await self._run_shutdown_hooks()
            if rollback_errors:
                raise LifecycleError(
                    f"Startup failed ({exc}); rollback shutdown also encountered errors: "
                    f"{rollback_errors!r}",
                    errors=[exc, *rollback_errors],
                ) from exc
            raise LifecycleError(f"Startup failed: {exc}", errors=[exc]) from exc
        except BaseException:
            self._state = "failed"
            await self._run_shutdown_hooks()
            raise
        self._state = "running"

    async def shutdown(self) -> None:
        """Execute all shutdown hooks in LIFO order, collecting any errors."""
        if self._state in {"created", "stopped"}:
            self._state = "stopped"
            return
        self._state = "stopping"
        errors = await self._run_shutdown_hooks()
        if errors:
            self._state = "failed"
            cause: BaseException = (
                errors[0] if len(errors) == 1 else ExceptionGroup("Shutdown hooks failed", errors)
            )
            raise LifecycleError(
                f"Shutdown encountered {len(errors)} error(s): "
                + "; ".join(str(err) for err in errors),
                errors=errors,
            ) from cause
        self._state = "stopped"

    async def _run_shutdown_hooks(self) -> list[Exception]:
        errors: list[Exception] = []
        for hook in reversed(self._shutdown_hooks):
            try:
                await _invoke_hook(hook)
            except Exception as exc:
                errors.append(exc)
        return errors

    async def handle_lifespan(
        self,
        scope: LifespanScope,
        receive: Receive,
        send: Send,
    ) -> None:
        """Handle the ASGI 2.0 lifespan protocol."""
        del scope
        while True:
            event = await receive()
            event_type = event.get("type")
            if event_type == "lifespan.startup":
                try:
                    await self.startup()
                except Exception as exc:
                    await send({"type": "lifespan.startup.failed", "message": str(exc)})
                    return
                await send({"type": "lifespan.startup.complete"})
            elif event_type == "lifespan.shutdown":
                try:
                    await self.shutdown()
                except Exception as exc:
                    await send({"type": "lifespan.shutdown.failed", "message": str(exc)})
                    return
                await send({"type": "lifespan.shutdown.complete"})
                return
            else:
                return
