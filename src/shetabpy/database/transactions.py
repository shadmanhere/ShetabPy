"""Async SQLAlchemy transaction context manager, @Transactional, and DTO mappers."""

from __future__ import annotations

from collections.abc import AsyncGenerator, Awaitable, Callable, Iterable
from contextlib import asynccontextmanager
from functools import wraps
from typing import Protocol, cast, overload

from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession

from shetabpy.core.metadata import (
    TX_META_ATTR,
    TransactionalMetadata,
    get_transactional_metadata,
)


class TransactionalDecorator(Protocol):
    """Protocol preserving the decorated async route or service method's static type."""

    def __call__[TFunc: Callable[..., object]](self, func: TFunc) -> TFunc: ...


@overload
def Transactional[TFunc: Callable[..., object]](func: TFunc, /) -> TFunc: ...


@overload
def Transactional(func: None = None, /) -> TransactionalDecorator: ...


def Transactional(
    func: Callable[..., object] | None = None,
    /,
) -> Callable[..., object] | TransactionalDecorator:
    """Wrap an async route handler or @Service method in a SQLAlchemy `transaction(session)`."""
    meta = TransactionalMetadata()

    def decorator[TFunc: Callable[..., object]](target: TFunc) -> TFunc:
        setattr(target, TX_META_ATTR, meta)
        return target

    if func is not None:
        return decorator(func)
    return decorator


@asynccontextmanager
async def transaction(session: AsyncSession) -> AsyncGenerator[AsyncSession]:
    """Run a database transaction (or savepoint if already inside a transaction)."""
    if session.in_transaction():
        async with session.begin_nested():
            yield session
    else:
        async with session.begin():
            yield session


def wrap_service_transactional_methods(instance: object, session: AsyncSession) -> None:
    """Bind `transaction(session)` wrappers onto @Service async methods marked @Transactional."""
    cls = type(instance)
    for attr_name, raw_attr in cls.__dict__.items():
        if not callable(raw_attr):
            continue
        if get_transactional_metadata(raw_attr) is None:
            continue
        bound_fn = cast("Callable[..., Awaitable[object]]", getattr(instance, attr_name))

        @wraps(raw_attr)
        async def _tx_method(
            *args: object,
            _bound_fn: Callable[..., Awaitable[object]] = bound_fn,
            _session: AsyncSession = session,
            **kwargs: object,
        ) -> object:
            async with transaction(_session):
                return await _bound_fn(*args, **kwargs)

        setattr(instance, attr_name, _tx_method)


def map_model[TModel: BaseModel](model_cls: type[TModel], orm_obj: object) -> TModel:
    """Validate and project a single ORM entity into an explicit Pydantic response DTO."""
    return model_cls.model_validate(orm_obj, from_attributes=True)


def map_models[TModel: BaseModel](
    model_cls: type[TModel], orm_objs: Iterable[object]
) -> list[TModel]:
    """Validate and project an iterable of ORM entities into explicit Pydantic DTOs."""
    return [model_cls.model_validate(item, from_attributes=True) for item in orm_objs]
