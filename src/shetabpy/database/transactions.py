"""Async SQLAlchemy transaction context manager and typed Pydantic DTO mappers."""

from __future__ import annotations

from collections.abc import AsyncGenerator, Iterable
from contextlib import asynccontextmanager

from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession


@asynccontextmanager
async def transaction(session: AsyncSession) -> AsyncGenerator[AsyncSession]:
    """Run a database transaction (or savepoint if already inside a transaction)."""
    if session.in_transaction():
        async with session.begin_nested():
            yield session
    else:
        async with session.begin():
            yield session


def map_model[TModel: BaseModel](model_cls: type[TModel], orm_obj: object) -> TModel:
    """Validate and project a single ORM entity into an explicit Pydantic response DTO."""
    return model_cls.model_validate(orm_obj, from_attributes=True)


def map_models[TModel: BaseModel](
    model_cls: type[TModel], orm_objs: Iterable[object]
) -> list[TModel]:
    """Validate and project an iterable of ORM entities into explicit Pydantic DTOs."""
    return [model_cls.model_validate(item, from_attributes=True) for item in orm_objs]
