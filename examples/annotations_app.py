"""End-to-end declarative annotations example with zero-code env scaling.

Demonstrates:
- API versioning (@Version("v1") / version=), Query(alias=...), include_in_schema, responses
- @Authorize / @Public + auth_middleware, @UseMiddleware, @RateLimit, Request.client_ip
- Env-switchable @Cache (SHETAB_CACHE_BACKEND=filesystem -> redis) + @CacheControl + @ResponseHeader
- @Csrf / @CsrfExempt with CSRFConfig
- Streaming UploadedFile + File(...) + Inject[StorageBackend] (SHETAB_STORAGE_BACKEND)
- Optional [db] @Transactional with Inject[AsyncSession]
- Auto-discovered @OnBoot and @OnShutdown lifecycle hooks

Run directly:
    uv run uvicorn examples.annotations_app:app --reload

Compile AOT artifacts:
    uv run shetabpy build --scan examples.annotations_app
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Iterable
from typing import Annotated, cast

from pydantic import BaseModel
from sqlalchemy import String, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

from shetabpy import (
    GET,
    POST,
    AuthIdentity,
    Authorize,
    Cache,
    CacheControl,
    Controller,
    CSRFConfig,
    CsrfExempt,
    ErrorResponse,
    File,
    HTTPHandler,
    HTTPScope,
    Inject,
    OnBoot,
    OnShutdown,
    Provider,
    Public,
    Query,
    RateLimit,
    Request,
    ResponseHeader,
    Scope,
    Shetab,
    ShetabConfig,
    StorageBackend,
    UploadedFile,
    UseMiddleware,
    Version,
    auth_middleware,
    get_auth_identity,
    get_csrf_token,
)
from shetabpy.core import ASGIHeader, Receive, Send
from shetabpy.database import (
    DatabaseConfig,
    SQLAlchemyDatabase,
    Transactional,
    map_model,
    map_models,
)


class Base(DeclarativeBase):
    pass


class NoteRecord(Base):
    __tablename__ = "notes"

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    title: Mapped[str] = mapped_column(String(120))
    attachment_key: Mapped[str | None] = mapped_column(String(255), nullable=True)


class NoteCreate(BaseModel):
    title: str


class NoteOut(BaseModel):
    id: int
    title: str
    attachment_key: str | None = None


class DemoBearerAuth:
    """Minimal AuthBackend recognizing `Authorization: Bearer demo-admin`."""

    async def authenticate(self, request: Request) -> AuthIdentity | None:
        auth = request.headers.get("authorization", "")
        if auth == "Bearer demo-admin":
            return AuthIdentity(subject="admin", scopes=frozenset({"notes:write"}))
        if auth == "Bearer demo-reader":
            return AuthIdentity(subject="reader", scopes=frozenset())
        return None


def timing_header_middleware(next_handler: HTTPHandler) -> HTTPHandler:
    """Route-scoped middleware adding an X-Annotations-Demo header."""

    async def _wrapped(scope: HTTPScope, receive: Receive, send: Send) -> None:
        async def _send_with_header(message: dict[str, object]) -> None:
            if message.get("type") == "http.response.start":
                raw_headers = message.get("headers")
                existing: list[ASGIHeader] = (
                    list(cast("Iterable[ASGIHeader]", raw_headers))
                    if raw_headers is not None
                    else []
                )
                existing.append((b"x-annotations-demo", b"1"))
                updated = dict(message)
                updated["headers"] = existing
                await send(updated)
                return
            await send(message)

        await next_handler(scope, receive, _send_with_header)

    return _wrapped


db = SQLAlchemyDatabase(DatabaseConfig())
BOOT_EVENTS: list[str] = []


@OnBoot(order=-10)
async def init_database_schema() -> None:
    BOOT_EVENTS.append("boot:db")
    await db.startup()
    await db.create_all(Base.metadata)


@OnShutdown(order=10)
async def close_database_pool() -> None:
    BOOT_EVENTS.append("shutdown:db")
    await db.shutdown()


@Provider(scope=Scope.REQUEST)
async def provide_session() -> AsyncIterator[AsyncSession]:
    async with db.session() as session:
        yield session


@Version("v1")
@Authorize()
@UseMiddleware(timing_header_middleware)
@Controller("/notes", tags=("notes",))
class NotesController:
    def __init__(self, session: Inject[AsyncSession]) -> None:
        self.session = session

    @Public
    @GET("/")
    @Cache(ttl=30)
    @CacheControl(public=True, max_age=30, stale_while_revalidate=60)
    @ResponseHeader("X-Content-Source", "notes-catalog")
    async def list_notes(
        self,
        page_size: Annotated[int, Query(alias="page-size")] = 20,
    ) -> list[NoteOut]:
        stmt = select(NoteRecord).order_by(NoteRecord.id).limit(page_size)
        rows = (await self.session.execute(stmt)).scalars().all()
        return map_models(NoteOut, rows)

    @POST(
        "/",
        status_code=201,
        responses={401: ErrorResponse, 403: ErrorResponse},
    )
    @Authorize(scopes=("notes:write",))
    @RateLimit(30, 60, key="user")
    @CsrfExempt
    @Transactional
    async def create_note(self, payload: NoteCreate) -> NoteOut:
        record = NoteRecord(title=payload.title)
        self.session.add(record)
        await self.session.flush()
        await self.session.refresh(record)
        return map_model(NoteOut, record)

    @POST("/{note_id}/attachment")
    @Authorize(scopes=("notes:write",))
    @CsrfExempt
    @Transactional
    async def attach_file(
        self,
        note_id: int,
        file: Annotated[
            UploadedFile,
            File(max_bytes=1_048_576, allowed_types=("text/plain", "image/*")),
        ],
        storage: Inject[StorageBackend],
    ) -> NoteOut:
        row = await self.session.get(NoteRecord, note_id)
        if row is None:
            from shetabpy import HTTPException

            raise HTTPException(404, f"Note {note_id} not found.", error_code="not_found")
        stored = await file.save(storage, prefix=f"notes/{note_id}")
        row.attachment_key = stored.key
        await self.session.flush()
        await self.session.refresh(row)
        return map_model(NoteOut, row)


@GET("/whoami", version="v1", tags=("auth",))
@Public
@RateLimit(60, 60, key="ip")
async def whoami(request: Request) -> dict[str, object]:
    identity = get_auth_identity()
    return {
        "client_ip": request.client_ip,
        "subject": identity.subject if identity is not None else None,
        "csrf_token": get_csrf_token(),
    }


@GET("/internal/metrics", include_in_schema=False)
@Public
async def internal_metrics() -> dict[str, object]:
    return {"boot_events": list(BOOT_EVENTS)}


app = Shetab(
    config=ShetabConfig(app_name="AnnotationsDemo", trusted_proxies=("127.0.0.1",)),
    middlewares=[auth_middleware(DemoBearerAuth())],
    csrf=CSRFConfig(),
)
