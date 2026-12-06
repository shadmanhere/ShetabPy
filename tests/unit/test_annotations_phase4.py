"""Phase 4 tests: trusted-proxy Request.client_ip, @RateLimit backends, @Csrf/@CsrfExempt, AOT."""

from __future__ import annotations

import importlib
import importlib.util
import json
import sys
from pathlib import Path
from typing import Annotated

import httpx
import pytest
from pydantic import BaseModel

from shetabpy import (
    GET,
    HTML,
    POST,
    PUT,
    Authorize,
    CacheConfig,
    CacheRateLimitBackend,
    ConfigurationError,
    Controller,
    Csrf,
    CSRFConfig,
    CsrfExempt,
    FilesystemCacheBackend,
    Form,
    Inject,
    InMemoryCacheBackend,
    NoopRateLimitBackend,
    RateLimit,
    RateLimitBackend,
    RateLimitConfig,
    RateLimitDecision,
    RedisCacheBackend,
    Request,
    RouteValidationError,
    Scope,
    Service,
    Shetab,
    ShetabConfig,
    auth_middleware,
    create_rate_limit_backend,
    get_csrf_token,
    resolve_client_ip,
)
from shetabpy.core.asgi import HTTPScope, Receive
from shetabpy.core.compiler import build_compiled_artifacts, build_di_graph, build_registry
from shetabpy.http.headers import Headers
from shetabpy.http.security import AuthIdentity


async def _dummy_receive() -> dict[str, object]:
    return {"type": "http.request", "body": b"", "more_body": False}


def _make_scope(
    *,
    peer_ip: str = "198.51.100.77",
    headers: list[tuple[bytes, bytes]] | None = None,
) -> HTTPScope:
    return {
        "type": "http",
        "http_version": "1.1",
        "method": "GET",
        "path": "/",
        "query_string": b"",
        "headers": headers or [],
        "client": (peer_ip, 50000),
    }


def _header_map(response: httpx.Response) -> dict[str, str]:
    return {k.lower(): v for k, v in response.headers.items()}


class _TestAuthBackend:
    async def authenticate(self, request: Request) -> AuthIdentity | None:
        token = request.headers.get("authorization")
        if token == "Bearer alice":
            return AuthIdentity(subject="alice", scopes=frozenset({"api"}))
        if token == "Bearer bob":
            return AuthIdentity(subject="bob", scopes=frozenset({"api"}))
        return None


class _FailingRateLimitBackend:
    def __init__(self) -> None:
        self.started = False
        self.stopped = False

    async def check_and_increment(
        self,
        key: str,
        limit: int,
        window_seconds: int,
    ) -> RateLimitDecision:
        del key, limit, window_seconds
        raise RuntimeError("rate limit backend offline")

    async def startup(self) -> None:
        self.started = True

    async def shutdown(self) -> None:
        self.stopped = True

    async def ping(self) -> bool:
        return False


@Service(scope=Scope.APPLICATION)
class _RateLimitProbeService:
    def __init__(
        self,
        rl_backend: Inject[RateLimitBackend],
        rl_cfg: Inject[RateLimitConfig],
    ) -> None:
        self.rl_backend = rl_backend
        self.rl_cfg = rl_cfg


class _TransferForm(BaseModel):
    amount: int
    csrf_token: str = ""


# ---------------------------------------------------------------------------
# 1. Trusted proxies & safe Request.client_ip resolution
# ---------------------------------------------------------------------------


def test_shetab_config_trusted_proxies_parsing_and_validation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cfg_empty = ShetabConfig()
    assert cfg_empty.trusted_proxies == ()

    monkeypatch.setenv("SHETAB_TRUSTED_PROXIES", "127.0.0.1, 10.0.0.0/8, ::1")
    cfg_csv = ShetabConfig()
    assert cfg_csv.trusted_proxies == ("127.0.0.1", "10.0.0.0/8", "::1")

    monkeypatch.setenv("SHETAB_TRUSTED_PROXIES", '["172.16.0.0/12", "*"]')
    cfg_json = ShetabConfig()
    assert cfg_json.trusted_proxies == ("172.16.0.0/12", "*")

    monkeypatch.setenv("SHETAB_TRUSTED_PROXIES", "not-an-ip-cidr")
    with pytest.raises(ValueError, match="Invalid trusted proxy entry"):
        ShetabConfig()


def test_request_client_ip_ignores_spoofed_headers_and_walks_trusted_proxies() -> None:
    # Untrusted immediate peer: spoofed X-Forwarded-For / Forwarded MUST be ignored!
    spoof_scope = _make_scope(
        peer_ip="198.51.100.5",
        headers=[
            (b"x-forwarded-for", b"1.2.3.4"),
            (b"forwarded", b"for=5.6.7.8"),
        ],
    )
    assert resolve_client_ip(spoof_scope, Headers(spoof_scope["headers"]), ()) == "198.51.100.5"
    assert (
        resolve_client_ip(spoof_scope, Headers(spoof_scope["headers"]), ("10.0.0.0/8",))
        == "198.51.100.5"
    )

    # Trusted proxy CIDR: walk right-to-left skipping trusted hops (so spoofed left IP is ignored)
    trusted_scope = _make_scope(
        peer_ip="10.0.1.9",
        headers=[(b"x-forwarded-for", b"9.9.9.9, 203.0.113.42, 10.0.0.2")],
    )
    assert (
        resolve_client_ip(
            trusted_scope,
            Headers(trusted_scope["headers"]),
            ("127.0.0.1", "10.0.0.0/8"),
        )
        == "203.0.113.42"
    )

    # RFC 7239 Forwarded header with quotes and IPv6 brackets + port
    fwd_scope = _make_scope(
        peer_ip="127.0.0.1",
        headers=[(b"forwarded", b'for="[2001:db8::1]:4321", for="10.0.0.5:8080"')],
    )
    assert (
        resolve_client_ip(
            fwd_scope,
            Headers(fwd_scope["headers"]),
            ("127.0.0.1", "10.0.0.0/8"),
        )
        == "2001:db8::1"
    )


async def test_request_client_ip_inside_shetab_app_uses_config_trusted_proxies() -> None:
    @GET("/whoami")
    async def whoami(req: Request) -> dict[str, str | None]:
        return {"ip": req.client_ip}

    app = Shetab(
        config=ShetabConfig(trusted_proxies=("10.0.0.0/8",)),
        routes=[whoami],
        cache=CacheConfig(backend="memory"),
        auto_discover=False,
    )

    # Direct call simulating peer 10.0.0.3 -> trusts X-Forwarded-For right-to-left
    captured: list[dict[str, object]] = []

    async def _send(msg: dict[str, object]) -> None:
        captured.append(msg)

    scope = _make_scope(
        peer_ip="10.0.0.3",
        headers=[(b"x-forwarded-for", b"203.0.113.88, 10.0.0.9")],
    )
    scope["path"] = "/whoami"
    await app(scope, cast_receive(_dummy_receive), _send)
    body_msgs = [m for m in captured if m["type"] == "http.response.body"]
    payload = json.loads(bytes(body_msgs[-1]["body"]).decode("utf-8"))  # type: ignore[arg-type]
    assert payload == {"ip": "203.0.113.88"}


def cast_receive(fn: object) -> Receive:
    return fn  # type: ignore[return-value]


# ---------------------------------------------------------------------------
# 2. @RateLimit validation, window expiry, per-IP, per-user, backends, fail_open
# ---------------------------------------------------------------------------


def test_rate_limit_decorator_validation() -> None:
    with pytest.raises(RouteValidationError, match="positive integer"):
        RateLimit(0, 60)

    with pytest.raises(RouteValidationError, match="positive integer"):
        RateLimit(10, 0)

    with pytest.raises(RouteValidationError, match="Invalid @RateLimit key"):
        RateLimit(10, 60, key="bad")  # type: ignore[arg-type]

    with pytest.raises(RouteValidationError, match="scope_name"):
        RateLimit(10, 60, scope_name="   ")


async def test_rate_limit_fixed_window_expiry_headers_and_html_429(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import shetabpy.http.rate_limit as rl_mod

    now = 1_700_000_000.0
    monkeypatch.setattr(rl_mod.time, "time", lambda: now)

    @GET("/api-ping")
    @RateLimit(2, 10)
    async def api_ping() -> dict[str, bool]:
        return {"ok": True}

    @GET("/page-rl", render="python")
    @RateLimit(1, 10)
    async def page_rl() -> HTML:
        return HTML("<p>ok</p>")

    app = Shetab(
        routes=[api_ping, page_rl],
        cache=CacheConfig(backend="memory"),
        auto_discover=False,
    )

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        r1 = await client.get("/api-ping")
        h1 = _header_map(r1)
        assert r1.status_code == 200
        assert h1["x-ratelimit-limit"] == "2"
        assert h1["x-ratelimit-remaining"] == "1"
        assert "x-ratelimit-reset" in h1

        r2 = await client.get("/api-ping")
        assert r2.status_code == 200
        assert _header_map(r2)["x-ratelimit-remaining"] == "0"

        r3 = await client.get("/api-ping")
        h3 = _header_map(r3)
        assert r3.status_code == 429
        assert r3.json()["error"]["code"] == "rate_limit_exceeded"
        assert int(h3["retry-after"]) >= 1
        assert h3["x-ratelimit-limit"] == "2"
        assert h3["x-ratelimit-remaining"] == "0"

        # Advance past 10s window -> bucket resets
        now += 10.0
        r4 = await client.get("/api-ping")
        assert r4.status_code == 200
        assert _header_map(r4)["x-ratelimit-remaining"] == "1"

        # HTML route renders HTML 429 error page when throttled
        p1 = await client.get("/page-rl")
        assert p1.status_code == 200
        p2 = await client.get("/page-rl")
        assert p2.status_code == 429
        assert "text/html" in _header_map(p2)["content-type"]


async def test_rate_limit_per_user_and_controller_override(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import shetabpy.http.rate_limit as rl_mod

    monkeypatch.setattr(rl_mod.time, "time", lambda: 1_700_000_000.0)

    def _custom_key(req: Request) -> str:
        return req.headers.get("x-api-key") or "anon"

    @Controller("/limited")
    @RateLimit(1, 60)
    class LimitedController:
        @GET("/ctrl-default")
        async def ctrl_default(self) -> dict[str, bool]:
            return {"ctrl": True}

        @GET("/custom")
        @RateLimit(2, 60, key=_custom_key)
        async def custom(self) -> dict[str, bool]:
            return {"custom": True}

    @GET("/user-quota")
    @Authorize(["api"])
    @RateLimit(1, 60, key="user")
    async def user_quota() -> dict[str, bool]:
        return {"user": True}

    app = Shetab(
        controllers=[LimitedController],
        routes=[user_quota],
        middlewares=[auth_middleware(_TestAuthBackend())],
        cache=CacheConfig(backend="memory"),
        auto_discover=False,
    )

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        # Anonymous caller hits 401 BEFORE consuming user-quota rate limit
        assert (await client.get("/user-quota")).status_code == 401

        # Alice consumes her bucket; Bob still has his separate per-user bucket
        assert (
            await client.get("/user-quota", headers={"Authorization": "Bearer alice"})
        ).status_code == 200
        assert (
            await client.get("/user-quota", headers={"Authorization": "Bearer alice"})
        ).status_code == 429
        assert (
            await client.get("/user-quota", headers={"Authorization": "Bearer bob"})
        ).status_code == 200

        # Controller default limit=1
        assert (await client.get("/limited/ctrl-default")).status_code == 200
        assert (await client.get("/limited/ctrl-default")).status_code == 429

        # Route custom key overrides controller rule
        assert (await client.get("/limited/custom", headers={"X-Api-Key": "k1"})).status_code == 200
        assert (await client.get("/limited/custom", headers={"X-Api-Key": "k1"})).status_code == 200
        assert (await client.get("/limited/custom", headers={"X-Api-Key": "k1"})).status_code == 429
        assert (await client.get("/limited/custom", headers={"X-Api-Key": "k2"})).status_code == 200


def test_rate_limit_env_switching_backends_kill_switch_and_redis_isolation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("SHETAB_RATE_LIMIT_BACKEND", "cache")
    b_cache = create_rate_limit_backend(cache_backend=InMemoryCacheBackend())
    assert isinstance(b_cache, CacheRateLimitBackend)

    monkeypatch.setenv("SHETAB_RATE_LIMIT_BACKEND", "memory")
    b_mem = create_rate_limit_backend()
    assert isinstance(b_mem, CacheRateLimitBackend)
    assert isinstance(b_mem._cache, InMemoryCacheBackend)  # pyright: ignore[reportPrivateUsage]

    monkeypatch.setenv("SHETAB_RATE_LIMIT_BACKEND", "filesystem")
    monkeypatch.setenv("SHETAB_RATE_LIMIT_DIR", str(tmp_path / "rl-fs"))
    b_fs = create_rate_limit_backend()
    assert isinstance(b_fs, CacheRateLimitBackend)
    assert isinstance(b_fs._cache, FilesystemCacheBackend)  # pyright: ignore[reportPrivateUsage]

    monkeypatch.setenv("SHETAB_RATE_LIMIT_BACKEND", "redis")
    monkeypatch.delenv("SHETAB_RATE_LIMIT_URL", raising=False)
    with pytest.raises(ConfigurationError, match="SHETAB_RATE_LIMIT_URL"):
        create_rate_limit_backend()

    monkeypatch.setenv("SHETAB_RATE_LIMIT_URL", "redis://ratelimit.svc:6379/2")
    b_redis = create_rate_limit_backend()
    assert isinstance(b_redis, CacheRateLimitBackend)
    assert isinstance(b_redis._cache, RedisCacheBackend)  # pyright: ignore[reportPrivateUsage]
    assert b_redis._cache._config.url == "redis://ratelimit.svc:6379/2"  # pyright: ignore[reportPrivateUsage]

    monkeypatch.setenv("SHETAB_RATE_LIMIT_BACKEND", "noop")
    assert isinstance(create_rate_limit_backend(), NoopRateLimitBackend)

    # Custom pkg.mod:factory backend
    plugin_file = tmp_path / "custom_rl_plugin.py"
    plugin_file.write_text(
        "from shetabpy.http.rate_limit import (\n"
        "    NoopRateLimitBackend, RateLimitBackend, RateLimitConfig,\n"
        ")\n"
        "def make_rl(config: RateLimitConfig) -> RateLimitBackend:\n"
        "    return NoopRateLimitBackend(config)\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(sys, "path", [str(tmp_path), *sys.path])
    try:
        monkeypatch.setenv("SHETAB_RATE_LIMIT_BACKEND", "custom_rl_plugin:make_rl")
        assert isinstance(create_rate_limit_backend(), NoopRateLimitBackend)
    finally:
        sys.modules.pop("custom_rl_plugin", None)

    # Master kill-switch forces NoopRateLimitBackend even when backend='redis'
    monkeypatch.setenv("SHETAB_RATE_LIMIT_BACKEND", "redis")
    monkeypatch.setenv("SHETAB_RATE_LIMIT_ENABLED", "false")
    assert isinstance(create_rate_limit_backend(), NoopRateLimitBackend)

    # Invalid backend
    monkeypatch.setenv("SHETAB_RATE_LIMIT_ENABLED", "true")
    monkeypatch.setenv("SHETAB_RATE_LIMIT_BACKEND", "invalid-backend")
    with pytest.raises(ConfigurationError, match="Unknown rate-limit backend"):
        create_rate_limit_backend()


async def test_rate_limit_di_lifecycle_fail_open_and_instance_isolation() -> None:
    @GET("/rl-check")
    @RateLimit(1, 60)
    async def rl_check(probe: Inject[_RateLimitProbeService]) -> dict[str, str]:
        return {"backend": type(probe.rl_backend).__name__}

    failing_backend = _FailingRateLimitBackend()
    app_open = Shetab(
        routes=[rl_check],
        services=[_RateLimitProbeService],
        cache=CacheConfig(backend="memory"),
        rate_limit=RateLimitConfig(backend="memory", fail_open=True),
        rate_limit_backend=failing_backend,
        auto_discover=False,
    )
    app_isolated = Shetab(
        routes=[rl_check],
        services=[_RateLimitProbeService],
        cache=CacheConfig(backend="memory"),
        rate_limit=RateLimitConfig(backend="memory"),
        auto_discover=False,
    )

    await app_open.startup()
    assert failing_backend.started is True
    assert app_open.rate_limit_backend is not app_isolated.rate_limit_backend
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app_open),
            base_url="http://testserver",
        ) as client_open:
            r_open = await client_open.get("/rl-check")
            assert r_open.status_code == 200
            assert r_open.json() == {"backend": "_FailingRateLimitBackend"}
    finally:
        await app_open.shutdown()
    assert failing_backend.stopped is True

    app_closed = Shetab(
        routes=[rl_check],
        services=[_RateLimitProbeService],
        cache=CacheConfig(backend="memory"),
        rate_limit=RateLimitConfig(backend="memory", fail_open=False),
        rate_limit_backend=_FailingRateLimitBackend(),
        auto_discover=False,
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app_closed),
        base_url="http://testserver",
    ) as client_closed:
        r_err = await client_closed.get("/rl-check")
        assert r_err.status_code == 500


# ---------------------------------------------------------------------------
# 3. CSRF protection (@Csrf, @CsrfExempt, CSRFConfig, Form replay)
# ---------------------------------------------------------------------------


def test_csrf_conflict_rejected_on_route_and_controller() -> None:
    @GET("/conflict")
    @Csrf
    @CsrfExempt
    async def conflict_route() -> dict[str, bool]:
        return {"ok": True}

    with pytest.raises(RouteValidationError, match="both @Csrf and @CsrfExempt"):
        Shetab(routes=[conflict_route], cache=CacheConfig(backend="memory"), auto_discover=False)

    @Controller("/ctrl-conflict")
    @Csrf
    @CsrfExempt
    class ConflictCtrl:
        @GET("/x")
        async def x(self) -> dict[str, bool]:
            return {"ok": True}

    with pytest.raises(RouteValidationError, match="both @Csrf and @CsrfExempt"):
        Shetab(
            controllers=[ConflictCtrl],
            cache=CacheConfig(backend="memory"),
            auto_discover=False,
        )


async def test_csrf_cookie_header_form_replay_exempt_and_html_403() -> None:
    @GET("/token-page")
    async def token_page() -> dict[str, str | None]:
        return {"token": get_csrf_token()}

    @POST("/submit-header")
    async def submit_header() -> dict[str, bool]:
        return {"submitted": True}

    @POST("/submit-form")
    async def submit_form(form: Annotated[_TransferForm, Form()]) -> dict[str, object]:
        return {"amount": form.amount, "token_len": len(form.csrf_token)}

    @POST("/webhook-exempt")
    @CsrfExempt
    async def webhook_exempt() -> dict[str, bool]:
        return {"webhook": True}

    @PUT("/html-mutate", render="python")
    async def html_mutate() -> HTML:
        return HTML("<p>updated</p>")

    app = Shetab(
        routes=[token_page, submit_header, submit_form, webhook_exempt, html_mutate],
        cache=CacheConfig(backend="memory"),
        csrf=CSRFConfig(),
        auto_discover=False,
    )

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        # Safe GET sets cookie and binds get_csrf_token()
        r_get = await client.get("/token-page")
        assert r_get.status_code == 200
        issued_token = r_get.json()["token"]
        assert isinstance(issued_token, str) and len(issued_token) >= 20
        assert client.cookies.get("shetab_csrf") == issued_token

        # Missing CSRF header/form on POST fails with 403 JSON
        r_missing = await client.post("/submit-header")
        assert r_missing.status_code == 403
        assert r_missing.json()["error"]["code"] == "csrf_invalid"

        # Mismatched CSRF token fails with 403
        r_bad = await client.post("/submit-header", headers={"X-CSRF-Token": "wrong-token"})
        assert r_bad.status_code == 403

        # Valid X-CSRF-Token header succeeds
        r_hdr = await client.post("/submit-header", headers={"X-CSRF-Token": issued_token})
        assert r_hdr.status_code == 200
        assert r_hdr.json() == {"submitted": True}

        # Valid form csrf_token field succeeds AND downstream Form() still sees full body
        r_form = await client.post(
            "/submit-form",
            data={"amount": "250", "csrf_token": issued_token},
        )
        assert r_form.status_code == 200
        assert r_form.json() == {"amount": 250, "token_len": len(issued_token)}

        # @CsrfExempt bypasses CSRF even on POST
        r_exempt = await client.post("/webhook-exempt")
        assert r_exempt.status_code == 200
        assert r_exempt.json() == {"webhook": True}

        # HTML route renders HTML 403 on missing CSRF
        r_html_403 = await client.put("/html-mutate")
        assert r_html_403.status_code == 403
        assert "text/html" in _header_map(r_html_403)["content-type"]


async def test_csrf_route_opt_in_without_global_config() -> None:
    @GET("/csrf-issue")
    @Csrf
    async def issue() -> dict[str, str | None]:
        return {"token": get_csrf_token()}

    @POST("/csrf-protected")
    @Csrf
    async def protected() -> dict[str, bool]:
        return {"ok": True}

    @POST("/open-post")
    async def open_post() -> dict[str, bool]:
        return {"open": True}

    app = Shetab(
        routes=[issue, protected, open_post],
        cache=CacheConfig(backend="memory"),
        auto_discover=False,
    )

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        # Unannotated POST works without CSRF
        assert (await client.post("/open-post")).status_code == 200
        # @Csrf POST requires token even without app-level CSRFConfig
        assert (await client.post("/csrf-protected")).status_code == 403

        r_get = await client.get("/csrf-issue")
        tok = r_get.json()["token"]
        assert isinstance(tok, str)
        assert (
            await client.post("/csrf-protected", headers={"X-CSRF-Token": tok})
        ).status_code == 200


# ---------------------------------------------------------------------------
# 4. AOT parity: compiled_app.py runtime switching, CSRF & trusted_proxies
# ---------------------------------------------------------------------------


async def test_aot_phase4_rate_limit_csrf_and_trusted_proxy_parity(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app_mod_file = tmp_path / "phase4_aot_app.py"
    app_mod_file.write_text(
        """from __future__ import annotations

from shetabpy import (
    GET,
    POST,
    CSRFConfig,
    Inject,
    RateLimit,
    RateLimitBackend,
    Request,
    Scope,
    Service,
    Shetab,
    ShetabConfig,
    CsrfExempt,
    get_csrf_token,
)


@Service(scope=Scope.APPLICATION)
class RLProbe:
    def __init__(self, rl: Inject[RateLimitBackend]) -> None:
        self.rl = rl


app = Shetab(
    config=ShetabConfig(trusted_proxies=("10.0.0.0/8",)),
    csrf=CSRFConfig(),
    auto_discover=False,
)


@GET("/aot-rl")
@RateLimit(1, 60)
async def aot_rl(probe: Inject[RLProbe], req: Request) -> dict[str, object]:
    return {
        "backend": type(probe.rl).__name__,
        "token": get_csrf_token(),
        "ip": req.client_ip,
    }


@POST("/aot-csrf")
async def aot_csrf() -> dict[str, bool]:
    return {"ok": True}


@POST("/aot-exempt")
@CsrfExempt
async def aot_exempt() -> dict[str, bool]:
    return {"exempt": True}
""",
        encoding="utf-8",
    )

    monkeypatch.setattr(sys, "path", [str(tmp_path), *sys.path])
    monkeypatch.chdir(tmp_path)
    out_dir = tmp_path / ".shetab"
    try:
        importlib.invalidate_caches()
        registry = build_registry(scan=["phase4_aot_app"])
        from shetabpy.core.compiler import build_application_bundle

        bundle = build_application_bundle(scan=["phase4_aot_app"])
        di_graph = build_di_graph(registry, scan=["phase4_aot_app"])
        result = build_compiled_artifacts(
            bundle.registry,
            output_dir=out_dir,
            di_graph=di_graph,
            app_settings=bundle.app_settings,
            build_ssg=False,
        )

        # Verify manifest metadata
        manifest = json.loads(result.manifest_path.read_text(encoding="utf-8"))
        by_path = {entry["path"]: entry for entry in manifest["routes"]}
        assert by_path["/aot-rl"]["rate_limits"] == [
            {"requests": 1, "window_seconds": 60, "key": "ip", "scope_name": None}
        ]
        assert by_path["/aot-exempt"]["csrf"] is False

        spec = importlib.util.spec_from_file_location("phase4_compiled", result.compiled_app_path)
        assert spec is not None and spec.loader is not None
        compiled_mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(compiled_mod)

        # 1) Memory cache + memory rate limit
        monkeypatch.setenv("SHETAB_CACHE_BACKEND", "memory")
        monkeypatch.setenv("SHETAB_RATE_LIMIT_BACKEND", "memory")
        monkeypatch.setenv("SHETAB_RATE_LIMIT_ENABLED", "true")
        app_mem = compiled_mod.create_compiled_app()

        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app_mem),
            base_url="http://testserver",
        ) as client:
            r1 = await client.get("/aot-rl")
            assert r1.status_code == 200
            tok = r1.json()["token"]
            assert isinstance(tok, str) and len(tok) >= 20
            assert r1.json()["backend"] == "CacheRateLimitBackend"

            # Second hit exceeds limit=1
            r2 = await client.get("/aot-rl")
            assert r2.status_code == 429

            # CSRF enforced on /aot-csrf and bypassed on /aot-exempt
            assert (await client.post("/aot-csrf")).status_code == 403
            assert (
                await client.post("/aot-csrf", headers={"X-CSRF-Token": tok})
            ).status_code == 200
            assert (await client.post("/aot-exempt")).status_code == 200

        # 2) Switch env kill-switch to disabled WITHOUT rebuilding!
        monkeypatch.setenv("SHETAB_RATE_LIMIT_ENABLED", "false")
        app_off = compiled_mod.create_compiled_app()
        assert isinstance(app_off.rate_limit_backend, NoopRateLimitBackend)

        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app_off),
            base_url="http://testserver",
        ) as client:
            assert (await client.get("/aot-rl")).json()["backend"] == "NoopRateLimitBackend"
            assert (await client.get("/aot-rl")).status_code == 200
    finally:
        sys.modules.pop("phase4_aot_app", None)
        sys.modules.pop("phase4_compiled", None)
