"""Multi-mode rendering example combining Python HTML, Jinja2, SSG, React SSR, and JSON."""

from __future__ import annotations

from collections.abc import AsyncIterator

from pydantic import BaseModel
from sqlalchemy import String, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

from shetabpy import (
    GET,
    HTML,
    POST,
    AuthBackend,
    AuthIdentity,
    Controller,
    ImageConfig,
    Inject,
    Provider,
    React,
    ReactConfig,
    Request,
    SafeHTML,
    Scope,
    SecurityHeadersConfig,
    Service,
    Shetab,
    ShetabConfig,
    Template,
    TemplateConfig,
    auth_middleware,
    get_auth_identity,
    html_format,
    require_auth,
    safe_html,
)
from shetabpy.database import DatabaseConfig, SQLAlchemyDatabase, map_model, map_models, transaction


class Base(DeclarativeBase):
    pass


class ItemRecord(Base):
    __tablename__ = "items"

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    name: Mapped[str] = mapped_column(String(120))


class ItemIn(BaseModel):
    name: str


class ItemOut(BaseModel):
    id: int
    name: str


class BlogPost(BaseModel):
    slug: str
    title: str
    summary: str


class DemoAuthBackend(AuthBackend):
    """Bearer token auth hook shared across HTML, Template, React, and JSON routes."""

    async def authenticate(self, request: Request) -> AuthIdentity | None:
        if request.headers.get("authorization") == "Bearer demo-admin":
            return AuthIdentity(subject="Admin", scopes=frozenset({"items:write"}))
        return None


db = SQLAlchemyDatabase(DatabaseConfig())


@Provider(scope=Scope.APPLICATION)
async def provide_database() -> AsyncIterator[SQLAlchemyDatabase]:
    await db.startup()
    await db.create_all(Base.metadata)
    async with db.session() as seed_session:
        existing = (await seed_session.scalars(select(ItemRecord))).all()
        if not existing:
            async with transaction(seed_session):
                seed_session.add_all(
                    [
                        ItemRecord(name="AOT Compiler"),
                        ItemRecord(name="Render Registry"),
                    ]
                )
    try:
        yield db
    finally:
        await db.shutdown()


@Provider(scope=Scope.REQUEST)
async def provide_session(database: Inject[SQLAlchemyDatabase]) -> AsyncIterator[AsyncSession]:
    async with database.session() as session:
        yield session


@Service(scope=Scope.APPLICATION)
class BlogCatalog:
    """In-memory catalog backing SSG static_paths generation."""

    def __init__(self) -> None:
        self._posts: dict[str, BlogPost] = {
            "aot-rendering": BlogPost(
                slug="aot-rendering",
                title="AOT Multi-Mode Rendering in ShetabPy",
                summary="Combine Native Python HTML, Jinja2, SSG, and React SSR in one app.",
            ),
            "vite-ssr-architecture": BlogPost(
                slug="vite-ssr-architecture",
                title="Isolated Vite + Node SSR Architecture",
                summary="Keep Python routes free of Node.js while reusing persistent SSR workers.",
            ),
        }

    def slugs(self) -> list[str]:
        return list(self._posts.keys())

    def get(self, slug: str) -> BlogPost | None:
        return self._posts.get(slug)


async def get_blog_slugs(catalog: Inject[BlogCatalog]) -> list[str]:
    return catalog.slugs()


@Controller("/")
class SiteController:
    def __init__(self, config: Inject[ShetabConfig], catalog: Inject[BlogCatalog]) -> None:
        self.config = config
        self.catalog = catalog

    @GET("/", render="python")
    async def home(self, visitor: str = "Developer") -> SafeHTML:
        nav = safe_html(
            '<nav><a href="/">Home</a> | <a href="/about">About</a> | '
            '<a href="/blog/aot-rendering">Blog (SSG)</a> | '
            '<a href="/dashboard">Dashboard (React)</a> | '
            '<a href="/api/items">Items (JSON)</a></nav>'
        )
        return html_format(
            "<!DOCTYPE html><html><head><title>{app}</title></head>"
            "<body>{nav}<h1>Welcome to {app}, {visitor}</h1>"
            "<p>Rendered directly with Native Python HTML.</p></body></html>",
            app=self.config.app_name,
            nav=nav,
            visitor=visitor,
        )

    @GET("/about", render="template")
    async def about(self) -> Template:
        return Template(
            "pages/about.html",
            {
                "app_name": self.config.app_name,
                "description": "Compiled Jinja2 template rendering in ShetabPy.",
                "highlights": [
                    "Build-time template discovery and validation",
                    "Precompiled Jinja2 ModuleLoader in production",
                    "Auto-escaped HTML by default",
                ],
            },
        )

    @GET("/blog/{slug}", render="ssg", static_paths=get_blog_slugs)
    async def blog_post(self, slug: str) -> HTML:
        post = self.catalog.get(slug)
        if post is None:
            return HTML("<h1>Post Not Found</h1>", status_code=404)
        body = html_format(
            "<!DOCTYPE html><html><head><title>{title}</title></head>"
            "<body><article><h1>{title}</h1><p>{summary}</p></article></body></html>",
            title=post.title,
            summary=post.summary,
        )
        return HTML(body)

    @GET("/dashboard", render="react")
    async def dashboard(self, session: Inject[AsyncSession]) -> React:
        rows = (await session.scalars(select(ItemRecord).order_by(ItemRecord.id))).all()
        items = [{"id": row.id, "name": row.name} for row in rows]
        identity = get_auth_identity()
        user_label = identity.subject if identity is not None else "Guest"
        return React(
            "Dashboard",
            props={"brand": self.config.app_name, "user": user_label, "items": items},
            title=f"Dashboard — {self.config.app_name}",
        )


@Controller("/api/items")
class ItemApiController:
    @GET("/")
    async def list_items(self, session: Inject[AsyncSession]) -> list[ItemOut]:
        rows = (await session.scalars(select(ItemRecord).order_by(ItemRecord.id))).all()
        return map_models(ItemOut, rows)

    @POST("/", status_code=201)
    async def create_item(self, data: ItemIn, session: Inject[AsyncSession]) -> ItemOut:
        require_auth(("items:write",))
        record = ItemRecord(name=data.name)
        async with transaction(session):
            session.add(record)
        return map_model(ItemOut, record)


app = Shetab(
    config=ShetabConfig(app_name="ShetabPy Multi-Mode App"),
    middlewares=[auth_middleware(DemoAuthBackend())],
    security_headers=SecurityHeadersConfig(),
    templates=TemplateConfig(directories=("templates",)),
    react=ReactConfig(frontend_dir="frontend", pages_dir="frontend/pages", router=True),
    images=ImageConfig(source_dirs=("public",)),
)
