"""Phase 3 dependency injection example: Inject[T], @Service, @Provider, and @Controller.

Run directly:
    uv run uvicorn examples.di_app:app --reload

Or validate & compile AOT artifacts:
    uv run shetabpy check --scan examples.di_app
    uv run shetabpy build --scan examples.di_app
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from typing import Protocol

from pydantic import BaseModel

from shetabpy import GET, Controller, Inject, Provider, Scope, Service, Shetab, ShetabConfig


class UserOut(BaseModel):
    id: int
    name: str


class RequestSession:
    """Simulated per-request resource closed automatically at request end."""

    def __init__(self) -> None:
        self.closed = False

    def close(self) -> None:
        self.closed = True


class UserRepository(Protocol):
    async def list_users(self) -> list[UserOut]: ...


@Provider(scope=Scope.REQUEST)
async def provide_request_session() -> AsyncIterator[RequestSession]:
    session = RequestSession()
    try:
        yield session
    finally:
        session.close()


@Service(scope=Scope.REQUEST, provides=UserRepository)
class InMemoryUserRepository:
    def __init__(self, session: Inject[RequestSession]) -> None:
        self.session = session

    async def list_users(self) -> list[UserOut]:
        return [UserOut(id=1, name="Ada")]


@Service(scope=Scope.APPLICATION)
class AppBannerService:
    def __init__(self, config: Inject[ShetabConfig]) -> None:
        self.app_name = config.app_name


@Controller("/users", tags=("users",))
class UserController:
    def __init__(self, repo: Inject[UserRepository]) -> None:
        self.repo = repo

    @GET("/")
    async def list_users(self) -> list[UserOut]:
        return await self.repo.list_users()


@GET("/info")
async def info(banner: Inject[AppBannerService]) -> dict[str, str]:
    return {"app": banner.app_name}


app = Shetab()
