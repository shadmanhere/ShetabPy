"""Phase 3 tests: env-switchable cache backends, @Cache, @CacheControl, @ResponseHeader, AOT."""

from __future__ import annotations

import asyncio
import importlib
import importlib.util
import json
import sys
import time
from pathlib import Path

import httpx
import pytest

from shetabpy import (
    GET,
    HTML,
    Authorize,
    Cache,
    CacheBackend,
    CacheConfig,
    CacheControl,
    ConfigurationError,
    Controller,
    FilesystemCacheBackend,
    HTTPException,
    Inject,
    InMemoryCacheBackend,
    NoopCacheBackend,
    RedisCacheBackend,
    Request,
    Response,
    ResponseHeader,
    RouteValidationError,
    Scope,
    Service,
    Shetab,
    Template,
    TemplateConfig,
    auth_middleware,
    create_cache_backend,
)
from shetabpy.core.compiler import (
    build_compiled_artifacts,
    build_di_graph,
    build_registry,
    render_compiled_app_source,
)
from shetabpy.http.security import AuthIdentity
from shetabpy.rendering.react.ssg import SSGPageRecord


class _FakeAsyncRedisClient:
    """In-memory fake async Redis client matching the protocol expected by RedisCacheBackend."""

    def __init__(self) -> None:
        self.store: dict[str, tuple[bytes, float | None]] = {}
        self.closed = False

    def _purge_if_expired(self, name: str) -> None:
        entry = self.store.get(name)
        if entry is not None and entry[1] is not None and time.monotonic() >= entry[1]:
            del self.store[name]

    async def get(self, name: str) -> bytes | str | None:
        self._purge_if_expired(name)
        entry = self.store.get(name)
        return entry[0] if entry is not None else None

    async def set(self, name: str, value: bytes, ex: int | None = None) -> bool:
        expires_at = time.monotonic() + ex if ex is not None else None
        self.store[name] = (value, expires_at)
        return True

    async def delete(self, *names: str) -> int:
        removed = 0
        for name in names:
            if name in self.store:
                del self.store[name]
                removed += 1
        return removed

    async def eval(self, script: str, numkeys: int, *keys_and_args: object) -> int:
        del script
        assert numkeys == 1
        key = str(keys_and_args[0])
        amount = int(str(keys_and_args[1]))
        ttl = int(str(keys_and_args[2]))
        self._purge_if_expired(key)
        entry = self.store.get(key)
        if entry is None:
            new_val = amount
            expires_at = time.monotonic() + ttl
        else:
            new_val = int(entry[0].decode("ascii")) + amount
            expires_at = entry[1] if entry[1] is not None else time.monotonic() + ttl
        self.store[key] = (str(new_val).encode("ascii"), expires_at)
        return new_val

    async def scan(
        self,
        cursor: int = 0,
        match: str | None = None,
        count: int | None = None,
    ) -> tuple[int, list[bytes | str]]:
        del cursor, count
        prefix = match[:-1] if match and match.endswith("*") else (match or "")
        keys: list[bytes | str] = [k for k in self.store if k.startswith(prefix)]
        return (0, keys)

    async def ping(self) -> bool:
        return True

    async def aclose(self) -> None:
        self.closed = True


class _FailingCacheBackend:
    """CacheBackend double that always raises RuntimeError on read/write."""

    async def get(self, key: str) -> bytes | None:
        del key
        raise RuntimeError("cache read failure")

    async def set(self, key: str, value: bytes, *, ttl: int | None = None) -> None:
        del key, value, ttl
        raise RuntimeError("cache write failure")

    async def delete(self, key: str) -> bool:
        del key
        return False

    async def incr(self, key: str, amount: int = 1, *, ttl: int | None = None) -> int:
        del key, amount, ttl
        raise RuntimeError("cache incr failure")

    async def clear(self) -> None:
        return None

    async def startup(self) -> None:
        return None

    async def shutdown(self) -> None:
        return None

    async def ping(self) -> bool:
        return False


def _header_map(response: httpx.Response) -> dict[str, str]:
    return {k.lower(): v for k, v in response.headers.items()}


# ---------------------------------------------------------------------------
# 1. FilesystemCacheBackend, InMemoryCacheBackend, NoopCacheBackend, Redis
# ---------------------------------------------------------------------------


async def test_filesystem_cache_backend_crud_ttl_sharding_and_eviction(tmp_path: Path) -> None:
    cache_dir = tmp_path / "fs-cache"
    cfg = CacheConfig(backend="filesystem", dir=str(cache_dir), max_entries=3, max_bytes=1024)
    backend = FilesystemCacheBackend(cfg)

    # Lazy directory creation: constructing the backend must not touch disk.
    assert not cache_dir.exists()
    assert await backend.ping() is True
    assert cache_dir.exists()

    await backend.set("user/../escape?a=1&b=2", b"hello\x00world", ttl=60)
    assert await backend.get("user/../escape?a=1&b=2") == b"hello\x00world"
    assert await backend.get("missing") is None

    # Second instance pointing at the same directory shares state (multi-worker VPS).
    worker2 = FilesystemCacheBackend(cfg)
    assert await worker2.get("user/../escape?a=1&b=2") == b"hello\x00world"

    # Expired TTL entry returns None and is purged.
    await backend.set("short", b"temp", ttl=1)
    # Wait past expiry via direct mtime/expiry? Or short sleep on 1s TTL?
    # Better: verify delete & overwrite & max_entries eviction cleanly without slow sleep.
    assert await backend.delete("short") is True
    assert await backend.delete("short") is False

    # Concurrent atomic writes + incr
    async def _bump() -> int:
        return await backend.incr("counter:visits", 1, ttl=60)

    results = await asyncio.gather(*(_bump() for _ in range(10)))
    assert sorted(results) == list(range(1, 11))

    # Max entries eviction keeps total entries <= max_entries
    for i in range(5):
        await backend.set(f"item:{i}", f"payload-{i}".encode(), ttl=60)
    data_files = list(cache_dir.rglob("*.cache"))
    assert len(data_files) <= 3

    await backend.clear()
    assert await backend.get("item:4") is None


async def test_filesystem_cache_ttl_expiry_monkeypatched(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import shetabpy.cache.filesystem as fs_mod

    now = 1_700_000_000.0
    monkeypatch.setattr(fs_mod.time, "time", lambda: now)

    backend = FilesystemCacheBackend(CacheConfig(backend="filesystem", dir=str(tmp_path / "ttl")))
    await backend.set("ephemeral", b"value", ttl=5)
    assert await backend.get("ephemeral") == b"value"

    now += 6.0
    assert await backend.get("ephemeral") is None

    # Expired incr resets counter from 0 -> amount
    assert await backend.incr("rl:key", 3, ttl=5) == 3
    now += 6.0
    assert await backend.incr("rl:key", 2, ttl=5) == 2


async def test_inmemory_and_noop_cache_backends(monkeypatch: pytest.MonkeyPatch) -> None:
    import shetabpy.cache.memory as mem_mod

    now = 100.0
    monkeypatch.setattr(mem_mod.time, "monotonic", lambda: now)

    mem = InMemoryCacheBackend(CacheConfig(backend="memory", max_entries=2, default_ttl=10))
    assert await mem.ping() is True
    await mem.set("a", b"1")
    await mem.set("b", b"2")
    assert await mem.get("a") == b"1"
    # "b" is now LRU; inserting "c" evicts "b"
    await mem.set("c", b"3")
    assert await mem.get("b") is None
    assert await mem.get("a") == b"1"
    assert await mem.get("c") == b"3"

    now += 15.0
    assert await mem.get("a") is None
    assert await mem.incr("cnt", 4, ttl=5) == 4
    assert await mem.incr("cnt", 3, ttl=5) == 7
    assert await mem.delete("cnt") is True
    await mem.clear()

    noop = NoopCacheBackend()
    assert await noop.ping() is True
    await noop.set("x", b"123", ttl=10)
    assert await noop.get("x") is None
    assert await noop.delete("x") is False
    assert await noop.incr("k", 5, ttl=10) == 5
    await noop.clear()
    await noop.startup()
    await noop.shutdown()


async def test_redis_cache_backend_with_fake_client_and_errors(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = _FakeAsyncRedisClient()
    cfg = CacheConfig(backend="redis", url="redis://localhost:6379/0", key_prefix="app:")
    backend = RedisCacheBackend(cfg, client=fake)

    assert await backend.ping() is True
    await backend.set("greeting", b"salam", ttl=60)
    assert "app:greeting" in fake.store
    assert await backend.get("greeting") == b"salam"

    assert await backend.incr("hits", 2, ttl=60) == 2
    assert await backend.incr("hits", 3, ttl=60) == 5

    assert await backend.delete("greeting") is True
    assert await backend.get("greeting") is None

    await backend.set("other", b"v", ttl=60)
    await backend.clear()
    assert await backend.get("other") is None

    await backend.shutdown()
    assert fake.closed is True

    # Missing URL raises ConfigurationError
    no_url = RedisCacheBackend(CacheConfig(backend="redis", url=None))
    with pytest.raises(ConfigurationError, match="SHETAB_CACHE_URL"):
        await no_url.get("k")

    # Missing optional redis package raises actionable ConfigurationError
    import shetabpy.cache.redis as redis_mod

    def _missing_import(name: str) -> object:
        raise ImportError(f"No module named {name!r}")

    monkeypatch.setattr(redis_mod.importlib, "import_module", _missing_import)
    no_pkg = RedisCacheBackend(CacheConfig(backend="redis", url="redis://localhost:6379/0"))
    with pytest.raises(ConfigurationError, match=r"shetabpy\[redis\]"):
        await no_pkg.get("k")


def test_env_switching_factory_and_no_default_redis_import(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Importing core framework must never pull in optional redis package.
    assert "redis" not in sys.modules

    monkeypatch.setenv("SHETAB_CACHE_BACKEND", "filesystem")
    monkeypatch.setenv("SHETAB_CACHE_DIR", str(tmp_path / "env-fs"))
    assert isinstance(create_cache_backend(), FilesystemCacheBackend)

    monkeypatch.setenv("SHETAB_CACHE_BACKEND", "memory")
    assert isinstance(create_cache_backend(), InMemoryCacheBackend)

    monkeypatch.setenv("SHETAB_CACHE_BACKEND", "redis")
    monkeypatch.setenv("SHETAB_CACHE_URL", "redis://redis.svc:6379/0")
    assert isinstance(create_cache_backend(), RedisCacheBackend)

    monkeypatch.setenv("SHETAB_CACHE_BACKEND", "noop")
    assert isinstance(create_cache_backend(), NoopCacheBackend)

    # Custom pkg.mod:factory entrypoint
    custom_mod_path = tmp_path / "custom_cache_plugin.py"
    custom_mod_path.write_text(
        "from shetabpy.cache import CacheBackend, CacheConfig, InMemoryCacheBackend\n"
        "def make_cache(config: CacheConfig) -> CacheBackend:\n"
        "    return InMemoryCacheBackend(config)\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(sys, "path", [str(tmp_path), *sys.path])
    try:
        monkeypatch.setenv("SHETAB_CACHE_BACKEND", "custom_cache_plugin:make_cache")
        custom = create_cache_backend()
        assert isinstance(custom, InMemoryCacheBackend)
    finally:
        sys.modules.pop("custom_cache_plugin", None)

    monkeypatch.setenv("SHETAB_CACHE_BACKEND", "does-not-exist")
    with pytest.raises(ConfigurationError, match="Unknown cache backend"):
        create_cache_backend()


# ---------------------------------------------------------------------------
# 2. DI injection & @Service async method @Cache + Lifecycle hooks
# ---------------------------------------------------------------------------


def _sku_key(sku: str) -> str:
    return f"sku:{sku}"


@Service(scope=Scope.APPLICATION)
class _CatalogService:
    def __init__(self, cache: Inject[CacheBackend], cache_cfg: Inject[CacheConfig]) -> None:
        self.cache = cache
        self.cache_cfg = cache_cfg
        self.calls = 0

    @Cache(ttl=30, key=_sku_key)
    async def get_price(self, sku: str) -> dict[str, object]:
        self.calls += 1
        return {"sku": sku, "calls": self.calls}


@Service(scope=Scope.APPLICATION)
class _BadSyncService:
    @Cache(ttl=10)
    def sync_compute(self) -> int:
        return 1


@Service(scope=Scope.APPLICATION)
class _ResiliencyService:
    @Cache(ttl=10)
    async def fetch(self) -> int:
        return 42


async def test_di_cache_injection_lifecycle_and_service_method_caching(tmp_path: Path) -> None:
    @GET("/price/{sku}")
    async def price_route(sku: str, svc: Inject[_CatalogService]) -> dict[str, object]:
        return await svc.get_price(sku)

    @GET("/manual-cache")
    async def manual_route(cache: Inject[CacheBackend]) -> dict[str, str]:
        await cache.set("manual:k", b"ok", ttl=30)
        val = await cache.get("manual:k")
        return {"val": val.decode("utf-8") if val else "none"}

    cfg = CacheConfig(backend="filesystem", dir=str(tmp_path / "svc-cache"))
    app = Shetab(
        routes=[price_route, manual_route],
        services=[_CatalogService],
        cache=cfg,
        auto_discover=False,
    )

    assert app.cache_config == cfg
    assert isinstance(app.cache_backend, FilesystemCacheBackend)

    await app.startup()
    try:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            r1, r2 = await asyncio.gather(
                client.get("/price/abc"),
                client.get("/price/abc"),
            )
            assert r1.status_code == 200
            assert r2.status_code == 200
            # SingleFlight coalesced concurrent calls to 1 execution
            svc_inst = await app.container.resolve(_CatalogService)
            assert isinstance(svc_inst, _CatalogService)
            assert svc_inst.calls == 1
            assert r1.json() == {"sku": "abc", "calls": 1}
            assert r2.json() == {"sku": "abc", "calls": 1}

            r_manual = await client.get("/manual-cache")
            assert r_manual.json() == {"val": "ok"}
    finally:
        await app.shutdown()


async def test_sync_service_method_with_cache_is_rejected() -> None:
    @GET("/bad")
    async def bad_route(svc: Inject[_BadSyncService]) -> dict[str, int]:
        return {"v": svc.sync_compute()}

    app = Shetab(
        routes=[bad_route],
        services=[_BadSyncService],
        cache=CacheConfig(backend="memory"),
        auto_discover=False,
    )

    with pytest.raises(RouteValidationError, match="requires an async def method"):
        await app.container.resolve(_BadSyncService)


async def test_service_cache_fail_open_vs_fail_closed() -> None:
    @GET("/resilient")
    async def resilient(svc: Inject[_ResiliencyService]) -> dict[str, int]:
        return {"value": await svc.fetch()}

    failing = _FailingCacheBackend()
    app_open = Shetab(
        routes=[resilient],
        services=[_ResiliencyService],
        cache=CacheConfig(backend="noop", fail_open=True),
        cache_backend=failing,
        auto_discover=False,
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app_open),
        base_url="http://testserver",
    ) as client:
        res = await client.get("/resilient")
        assert res.status_code == 200
        assert res.json() == {"value": 42}

    app_closed = Shetab(
        routes=[resilient],
        services=[_ResiliencyService],
        cache=CacheConfig(backend="noop", fail_open=False),
        cache_backend=failing,
        auto_discover=False,
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app_closed),
        base_url="http://testserver",
    ) as client:
        res_err = await client.get("/resilient")
        assert res_err.status_code == 500


# ---------------------------------------------------------------------------
# 3. Route @Cache + @Authorize ordering + SingleFlight + Vary + HEAD
# ---------------------------------------------------------------------------


async def test_route_cache_vary_condition_head_singleflight_and_auth_order() -> None:
    hits = {"feed": 0, "item": 0, "secret": 0, "err": 0}

    def _bypass_if_nocache(req: Request) -> bool:
        return req.query_params.get("nocache") != "1"

    @GET("/feed")
    @Cache(
        ttl=60,
        vary=("Accept-Language",),
        condition=_bypass_if_nocache,
    )
    @CacheControl(public=True, max_age=60)
    @ResponseHeader("X-Source", "feed")
    async def get_feed(request: Request) -> dict[str, object]:
        hits["feed"] += 1
        return {
            "lang": request.headers.get("accept-language") or "en",
            "count": hits["feed"],
        }

    @GET("/items/{item_id}")
    @Cache(ttl=60, key="item:{item_id}")
    async def get_item(item_id: int) -> dict[str, int]:
        await asyncio.sleep(0.02)
        hits["item"] += 1
        return {"id": item_id, "count": hits["item"]}

    class _TestAuthBackend:
        async def authenticate(self, request: Request) -> AuthIdentity | None:
            if request.headers.get("authorization") == "Bearer valid":
                return AuthIdentity(subject="u1", scopes=frozenset({"reports"}))
            return None

    @GET("/protected-report")
    @Authorize(["reports"])
    @Cache(ttl=60)
    async def protected_report() -> dict[str, int]:
        hits["secret"] += 1
        return {"secret_calls": hits["secret"]}

    @GET("/maybe-fail")
    @Cache(ttl=60)
    async def maybe_fail(fail: int = 1) -> dict[str, int]:
        hits["err"] += 1
        if fail == 1:
            raise HTTPException(400, "bad input")
        return {"ok": hits["err"]}

    app = Shetab(
        routes=[get_feed, get_item, protected_report, maybe_fail],
        middlewares=[auth_middleware(_TestAuthBackend())],
        cache=CacheConfig(backend="memory"),
        auto_discover=False,
    )

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        # HEAD on cold cache must NOT poison GET cache
        head_cold = await client.head("/feed", headers={"Accept-Language": "fr"})
        assert head_cold.status_code == 200
        assert head_cold.content == b""
        assert _header_map(head_cold)["cache-control"] == "public, max-age=60"

        # GET after cold HEAD computes once and warms cache
        r_fr1 = await client.get("/feed", headers={"Accept-Language": "fr"})
        r_fr2 = await client.get("/feed", headers={"Accept-Language": "fr"})
        assert r_fr1.json() == {"lang": "fr", "count": 2}
        assert r_fr2.json() == {"lang": "fr", "count": 2}
        assert _header_map(r_fr2)["x-source"] == "feed"

        # Different Accept-Language gets its own cache variant
        r_de = await client.get("/feed", headers={"Accept-Language": "de"})
        assert r_de.json() == {"lang": "de", "count": 3}

        # HEAD on warm cache serves empty body without incrementing handler counter
        head_warm = await client.head("/feed", headers={"Accept-Language": "de"})
        assert head_warm.status_code == 200
        assert head_warm.content == b""
        assert hits["feed"] == 3

        # condition=False bypasses cache
        r_bypass = await client.get("/feed?nocache=1", headers={"Accept-Language": "fr"})
        assert r_bypass.json()["count"] == 4

        # Stampede coalescing on /items/{item_id}
        stampede = await asyncio.gather(*(client.get("/items/99") for _ in range(8)))
        assert all(r.json() == {"id": 99, "count": 1} for r in stampede)
        assert hits["item"] == 1

        # Warm protected cache with authorized user, then verify anonymous gets 401!
        r_auth1 = await client.get("/protected-report", headers={"Authorization": "Bearer valid"})
        r_auth2 = await client.get("/protected-report", headers={"Authorization": "Bearer valid"})
        assert r_auth1.status_code == 200
        assert r_auth2.json() == {"secret_calls": 1}

        r_anon = await client.get("/protected-report")
        assert r_anon.status_code == 401
        assert hits["secret"] == 1

        # Non-2xx responses must NOT be cached
        e1 = await client.get("/maybe-fail?fail=1")
        e2 = await client.get("/maybe-fail?fail=1")
        assert e1.status_code == 400
        assert e2.status_code == 400
        assert hits["err"] == 2


# ---------------------------------------------------------------------------
# 4. @CacheControl & @ResponseHeader validation, inheritance, and render modes
# ---------------------------------------------------------------------------


def test_cache_control_and_response_header_validation() -> None:
    with pytest.raises(RouteValidationError, match="public=True"):
        CacheControl(public=True, private=True)

    with pytest.raises(RouteValidationError, match="no_store=True"):
        CacheControl(no_store=True, public=True)

    with pytest.raises(RouteValidationError, match="non-negative"):
        CacheControl(max_age=-1)

    with pytest.raises(RouteValidationError, match="at least one directive"):
        CacheControl()

    with pytest.raises(RouteValidationError, match="Invalid HTTP header name"):
        ResponseHeader("Bad Header", "value")

    with pytest.raises(RouteValidationError, match="Invalid control character"):
        ResponseHeader("X-Test", "abc\r\nInjected: true")


async def test_headers_controller_inheritance_override_and_render_modes(tmp_path: Path) -> None:
    tpl_dir = tmp_path / "templates"
    tpl_dir.mkdir()
    (tpl_dir / "hello.html").write_text("<h1>{{ msg }}</h1>", encoding="utf-8")

    @Controller("/hdr")
    @CacheControl(public=True, max_age=30)
    @ResponseHeader("X-Ctrl", "base")
    @ResponseHeader("X-Shared", "ctrl")
    class HeaderController:
        @GET("/inherited")
        async def inherited(self) -> dict[str, bool]:
            return {"ok": True}

        @GET("/overridden")
        @CacheControl(no_store=True)
        @ResponseHeader("X-Shared", "route")
        @ResponseHeader("X-Route", "leaf")
        async def overridden(self) -> dict[str, bool]:
            return {"ok": True}

        @GET("/handler-wins")
        async def handler_wins(self) -> Response:
            return Response(
                content=b'{"custom":true}',
                media_type="application/json",
                headers={"Cache-Control": "private, max-age=5", "X-Ctrl": "handler"},
            )

    @GET("/html-view", render="python")
    @CacheControl(private=True, max_age=10, must_revalidate=True)
    @ResponseHeader("X-Mode", "python")
    async def html_view() -> HTML:
        return HTML("<p>hi</p>")

    @GET("/tpl-view", render="template")
    @CacheControl(public=True, max_age=120, s_maxage=300, immutable=True)
    @ResponseHeader("X-Mode", "template")
    async def tpl_view() -> Template:
        return Template("hello.html", {"msg": "world"})

    app = Shetab(
        controllers=[HeaderController],
        routes=[html_view, tpl_view],
        templates=TemplateConfig(directories=(str(tpl_dir),)),
        cache=CacheConfig(backend="memory"),
        auto_discover=False,
    )

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        r_inh = await client.get("/hdr/inherited")
        h_inh = _header_map(r_inh)
        assert h_inh["cache-control"] == "public, max-age=30"
        assert h_inh["x-ctrl"] == "base"
        assert h_inh["x-shared"] == "ctrl"

        r_ovr = await client.get("/hdr/overridden")
        h_ovr = _header_map(r_ovr)
        assert h_ovr["cache-control"] == "no-store"
        assert h_ovr["x-ctrl"] == "base"
        assert h_ovr["x-shared"] == "route"
        assert h_ovr["x-route"] == "leaf"

        r_win = await client.get("/hdr/handler-wins")
        h_win = _header_map(r_win)
        assert h_win["cache-control"] == "private, max-age=5"
        assert h_win["x-ctrl"] == "handler"
        assert h_win["x-shared"] == "ctrl"

        r_py = await client.get("/html-view")
        h_py = _header_map(r_py)
        assert h_py["cache-control"] == "private, must-revalidate, max-age=10"
        assert h_py["x-mode"] == "python"

        r_tpl = await client.get("/tpl-view")
        h_tpl = _header_map(r_tpl)
        assert h_tpl["cache-control"] == "public, max-age=120, s-maxage=300, immutable"
        assert h_tpl["x-mode"] == "template"
        assert "<h1>world</h1>" in r_tpl.text


# ---------------------------------------------------------------------------
# 5. AOT parity & zero-rebuild env switching in prebuilt .shetab/compiled_app.py
# ---------------------------------------------------------------------------


async def test_aot_compiled_app_parity_manifest_and_runtime_env_switch(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app_mod_file = tmp_path / "phase3_aot_app.py"
    app_mod_file.write_text(
        """from __future__ import annotations

from shetabpy import (
    GET,
    HTML,
    Authorize,
    Cache,
    CacheBackend,
    CacheControl,
    Inject,
    Response,
    ResponseHeader,
    Scope,
    Service,
)

CALL_COUNTS = {"public": 0, "secret": 0, "svc": 0}


@Service(scope=Scope.APPLICATION)
class MetricsService:
    def __init__(self, cache: Inject[CacheBackend]) -> None:
        self.cache = cache

    @Cache(ttl=60)
    async def compute(self, tag: str) -> dict[str, object]:
        CALL_COUNTS["svc"] += 1
        return {"tag": tag, "svc_calls": CALL_COUNTS["svc"], "backend": type(self.cache).__name__}


@GET("/cached-public")
@Cache(ttl=60, vary=("X-Tenant",))
@CacheControl(public=True, max_age=120)
@ResponseHeader("X-Edge", "cached")
async def cached_public(svc: Inject[MetricsService]) -> dict[str, object]:
    CALL_COUNTS["public"] += 1
    svc_res = await svc.compute("v1")
    return {"public_calls": CALL_COUNTS["public"], "svc": svc_res}


@GET("/cached-secret")
@Authorize(["admin"])
@Cache(ttl=60)
async def cached_secret() -> dict[str, int]:
    CALL_COUNTS["secret"] += 1
    return {"secret_calls": CALL_COUNTS["secret"]}


@GET("/static-ssg", render="ssg")
@CacheControl(public=True, max_age=86400, immutable=True)
@ResponseHeader("X-Static-Tag", "ssg-v1")
async def static_ssg() -> Response:
    return Response(content=b"<html>static</html>", media_type="text/html")
""",
        encoding="utf-8",
    )

    monkeypatch.setattr(sys, "path", [str(tmp_path), *sys.path])
    monkeypatch.chdir(tmp_path)
    out_dir = tmp_path / ".shetab"
    try:
        importlib.invalidate_caches()
        registry = build_registry(scan=["phase3_aot_app"])
        di_graph = build_di_graph(registry, scan=["phase3_aot_app"])

        # Pre-create an SSG HTML file on disk and pass SSGPageRecord as build() does
        ssg_file = out_dir / "ssg" / "static-ssg" / "index.html"
        ssg_file.parent.mkdir(parents=True, exist_ok=True)
        ssg_file.write_text("<html>static</html>", encoding="utf-8")

        result = build_compiled_artifacts(
            registry,
            output_dir=out_dir,
            di_graph=di_graph,
            build_ssg=False,
        )
        # Verify manifest contains Phase 3 fields
        manifest = json.loads(result.manifest_path.read_text(encoding="utf-8"))
        by_path = {entry["path"]: entry for entry in manifest["routes"]}
        assert by_path["/cached-public"]["cache_control"] == "public, max-age=120"
        assert by_path["/cached-public"]["response_headers"]["x-edge"] == "cached"
        assert by_path["/cached-public"]["server_cache"] == {
            "ttl": 60,
            "namespace": None,
            "vary": ["x-tenant"],
        }
        assert by_path["/cached-secret"]["server_cache"]["ttl"] == 60

        ssg_rec = SSGPageRecord(
            url_path="/static-ssg",
            file_path=".shetab/ssg/static-ssg/index.html",
            source_route="/static-ssg",
            sha256="0" * 64,
        )
        aot_code = render_compiled_app_source(
            registry,
            di_graph=di_graph,
            ssg_pages=(ssg_rec,),
        )
        result.compiled_app_path.write_text(aot_code, encoding="utf-8")

        # Load compiled module once!
        spec = importlib.util.spec_from_file_location("phase3_compiled", result.compiled_app_path)
        assert spec is not None and spec.loader is not None
        compiled_mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(compiled_mod)

        # 1) Runtime env switch to filesystem WITHOUT rebuilding compiled_app.py!
        fs_dir = tmp_path / "runtime-fs-cache"
        monkeypatch.setenv("SHETAB_CACHE_BACKEND", "filesystem")
        monkeypatch.setenv("SHETAB_CACHE_DIR", str(fs_dir))
        app_fs = compiled_mod.create_compiled_app()
        assert isinstance(app_fs.cache_backend, FilesystemCacheBackend)

        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app_fs),
            base_url="http://testserver",
        ) as client:
            r1 = await client.get("/cached-public", headers={"X-Tenant": "acme"})
            r2 = await client.get("/cached-public", headers={"X-Tenant": "acme"})
            assert r1.status_code == 200
            assert r1.json()["public_calls"] == 1
            assert r2.json()["public_calls"] == 1
            assert r2.json()["svc"]["backend"] == "FilesystemCacheBackend"
            assert _header_map(r2)["cache-control"] == "public, max-age=120"
            assert _header_map(r2)["x-edge"] == "cached"

            # Unauthenticated call to @Authorize + @Cache route must return 401
            r_unauth = await client.get("/cached-secret")
            assert r_unauth.status_code == 401

            # Pre-rendered SSG route respects @CacheControl + @ResponseHeader
            r_ssg = await client.get("/static-ssg")
            assert r_ssg.status_code == 200
            h_ssg = _header_map(r_ssg)
            assert h_ssg["cache-control"] == "public, max-age=86400, immutable"
            assert h_ssg["x-static-tag"] == "ssg-v1"

        # 2) Switch env to memory WITHOUT rebuilding!
        monkeypatch.setenv("SHETAB_CACHE_BACKEND", "memory")
        app_mem = compiled_mod.create_compiled_app()
        assert isinstance(app_mem.cache_backend, InMemoryCacheBackend)

        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app_mem),
            base_url="http://testserver",
        ) as client:
            r_mem = await client.get("/cached-public", headers={"X-Tenant": "acme"})
            assert r_mem.status_code == 200
            assert r_mem.json()["public_calls"] == 2
            assert r_mem.json()["svc"]["svc_calls"] == 2
            assert r_mem.json()["svc"]["backend"] == "InMemoryCacheBackend"
    finally:
        sys.modules.pop("phase3_aot_app", None)
        sys.modules.pop("phase3_compiled", None)
