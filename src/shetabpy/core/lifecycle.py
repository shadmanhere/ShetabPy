"""Application lifecycle management and ASGI Lifespan protocol support."""

from __future__ import annotations

import inspect
from collections.abc import Awaitable, Callable, Sequence
from typing import Literal, Protocol, cast, overload

from shetabpy.core.asgi import LifespanScope, Receive, Send
from shetabpy.core.metadata import (
    LIFECYCLE_META_ATTR,
    LifecycleHookMetadata,
    get_lifecycle_hook_metadata,
)
from shetabpy.exceptions import ConfigurationError, LifecycleError

LifecycleHook = Callable[[], Awaitable[None] | None]
LifecycleState = Literal["created", "starting", "running", "stopping", "stopped", "failed"]


class LifecycleDecorator(Protocol):
    """Protocol preserving the decorated lifecycle hook function's static type."""

    def __call__[TFunc: Callable[..., object]](self, func: TFunc) -> TFunc: ...


def _make_lifecycle_decorator(
    phase: Literal["startup", "shutdown"],
    order: int,
) -> LifecycleDecorator:
    raw_order = cast("object", order)
    if isinstance(raw_order, bool) or not isinstance(raw_order, int):
        label = "@OnBoot" if phase == "startup" else "@OnShutdown"
        raise ConfigurationError(f"{label} order must be an int, got {order!r}.")
    meta = LifecycleHookMetadata(phase=phase, order=order)

    def decorator[TFunc: Callable[..., object]](func: TFunc) -> TFunc:
        existing = get_lifecycle_hook_metadata(func)
        setattr(func, LIFECYCLE_META_ATTR, (*existing, meta))
        return func

    return decorator


@overload
def OnBoot[TFunc: Callable[..., object]](func: TFunc, /) -> TFunc: ...


@overload
def OnBoot(func: None = None, /, *, order: int = 0) -> LifecycleDecorator: ...


def OnBoot(
    func: Callable[..., object] | None = None,
    /,
    *,
    order: int = 0,
) -> Callable[..., object] | LifecycleDecorator:
    """Mark a zero-arg sync or async function for automatic application startup registration."""
    decorator = _make_lifecycle_decorator("startup", order)
    if func is not None:
        return decorator(func)
    return decorator


@overload
def OnShutdown[TFunc: Callable[..., object]](func: TFunc, /) -> TFunc: ...


@overload
def OnShutdown(func: None = None, /, *, order: int = 0) -> LifecycleDecorator: ...


def OnShutdown(
    func: Callable[..., object] | None = None,
    /,
    *,
    order: int = 0,
) -> Callable[..., object] | LifecycleDecorator:
    """Mark a zero-arg sync or async function for automatic application shutdown registration."""
    decorator = _make_lifecycle_decorator("shutdown", order)
    if func is not None:
        return decorator(func)
    return decorator


def validate_lifecycle_hook_signature(hook: Callable[..., object]) -> None:
    """Validate that an @OnBoot/@OnShutdown hook can be invoked with zero arguments."""
    if not callable(hook):
        raise ConfigurationError(f"Lifecycle hook {hook!r} is not callable.")
    sig = inspect.signature(hook)
    for param in sig.parameters.values():
        if param.kind in (inspect.Parameter.VAR_POSITIONAL, inspect.Parameter.VAR_KEYWORD):
            continue
        if param.default is inspect.Parameter.empty:
            raise ConfigurationError(
                f"Lifecycle hook {hook.__qualname__!r} must accept zero required arguments "
                f"(found required parameter {param.name!r})."
            )


def sort_lifecycle_hooks(
    hooks: Sequence[Callable[..., object]],
    *,
    phase: Literal["startup", "shutdown"],
) -> tuple[LifecycleHook, ...]:
    """Deduplicate and sort @OnBoot/@OnShutdown hooks by (order, module, qualname)."""
    by_id: dict[int, tuple[int, str, str, LifecycleHook]] = {}
    for hook in hooks:
        hook_id = id(hook)
        metas = [m for m in get_lifecycle_hook_metadata(hook) if m.phase == phase]
        order = min((m.order for m in metas), default=0)
        mod = getattr(hook, "__module__", "")
        qual = getattr(hook, "__qualname__", getattr(hook, "__name__", ""))
        typed_hook = cast("LifecycleHook", hook)
        existing = by_id.get(hook_id)
        if existing is None or order < existing[0]:
            by_id[hook_id] = (order, str(mod), str(qual), typed_hook)
    ordered = sorted(by_id.values(), key=lambda item: (item[0], item[1], item[2]))
    return tuple(item[3] for item in ordered)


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
