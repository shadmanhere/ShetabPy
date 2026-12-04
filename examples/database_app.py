"""Phase 5 SQLAlchemy 2.x async CRUD example with request-scoped sessions and DTO mapping.

Run directly:
    uv run uvicorn examples.database_app:app --reload

Or validate & compile AOT artifacts:
    uv run shetabpy check --scan examples.database_app
    uv run shetabpy build --scan examples.database_app
"""

from __future__ import annotations

from collections.abc import AsyncIterator

from pydantic import BaseModel
from sqlalchemy import String, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

from shetabpy import GET, POST, Inject, Provider, Scope, Shetab
from shetabpy.database import (
    DatabaseConfig,
    SQLAlchemyDatabase,
    map_model,
    map_models,
    transaction,
)


class Base(DeclarativeBase):
    pass


class UserRecord(Base):
    __tablename__ = "users"

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    name: Mapped[str] = mapped_column(String(100))
    email: Mapped[str] = mapped_column(String(255), unique=True)
    password_hash: Mapped[str] = mapped_column(String(255))


class UserCreate(BaseModel):
    name: str
    email: str
    password: str


class UserOut(BaseModel):
    id: int
    name: str
    email: str


db = SQLAlchemyDatabase(DatabaseConfig())


@Provider(scope=Scope.APPLICATION)
async def provide_database() -> AsyncIterator[SQLAlchemyDatabase]:
    await db.startup()
    await db.create_all(Base.metadata)
    try:
        yield db
    finally:
        await db.shutdown()


@Provider(scope=Scope.REQUEST)
async def provide_session(database: Inject[SQLAlchemyDatabase]) -> AsyncIterator[AsyncSession]:
    async with database.session() as session:
        yield session


@POST("/users", status_code=201)
async def create_user(data: UserCreate, session: Inject[AsyncSession]) -> UserOut:
    record = UserRecord(
        name=data.name,
        email=data.email,
        password_hash=f"hashed:{data.password}",
    )
    async with transaction(session):
        session.add(record)
    await session.refresh(record)
    return map_model(UserOut, record)


@GET("/users")
async def list_users(session: Inject[AsyncSession]) -> list[UserOut]:
    result = await session.execute(select(UserRecord).order_by(UserRecord.id))
    return map_models(UserOut, result.scalars().all())


app = Shetab()
