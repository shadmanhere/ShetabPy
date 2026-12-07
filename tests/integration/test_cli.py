"""Integration tests for the `shetabpy` CLI (`build`, `check`, `routes`)."""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

import pytest

from shetabpy.cache import CacheConfig
from shetabpy.cli.main import main
from shetabpy.config import ShetabConfig
from shetabpy.database import DatabaseConfig
from shetabpy.http.rate_limit import RateLimitConfig
from shetabpy.storage import StorageConfig


def _create_cli_app_module(root: Path, mod_name: str, *, duplicate: bool = False) -> None:
    dup_block = (
        "\n@GET('/users/{other_id}')\nasync def dup(other_id: int) -> dict[str, int]:\n"
        "    return {'id': other_id}\n"
        if duplicate
        else ""
    )
    (root / f"{mod_name}.py").write_text(
        f"""from __future__ import annotations

from shetabpy import GET


@GET("/users/{{user_id}}")
async def get_user(user_id: int) -> dict[str, int]:
    return {{"id": user_id}}
{dup_block}""",
        encoding="utf-8",
    )


def test_cli_check_routes_and_build_commands(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    mod_name = "cli_ok_app"
    _create_cli_app_module(tmp_path, mod_name)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(sys, "path", [str(tmp_path), *sys.path])
    sys.modules.pop(mod_name, None)

    rc_check = main(["check", "--scan", mod_name])
    assert rc_check == 0
    assert "Check passed: 1 route(s)" in capsys.readouterr().out

    rc_routes_text = main(["routes", "--scan", mod_name])
    assert rc_routes_text == 0
    table_out = capsys.readouterr().out
    assert "/users/{user_id}" in table_out
    assert "GET" in table_out

    rc_routes_json = main(["routes", "--scan", mod_name, "--json"])
    assert rc_routes_json == 0
    parsed = json.loads(capsys.readouterr().out)
    assert len(parsed) == 1
    assert parsed[0]["path"] == "/users/{user_id}"

    rc_build = main(["build", "--scan", mod_name, "--output", ".shetab"])
    assert rc_build == 0
    build_out = capsys.readouterr().out
    assert ".shetab/compiled_app.py" in build_out
    assert ".shetab/types.ts" in build_out
    assert ".shetab/openapi.json" in build_out
    assert (tmp_path / ".shetab" / "compiled_app.py").is_file()
    assert (tmp_path / ".shetab" / "manifest.json").is_file()
    assert (tmp_path / ".shetab" / "types.ts").is_file()
    assert (tmp_path / ".shetab" / "openapi.json").is_file()


def test_cli_check_fails_on_duplicate_routes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    mod_name = "cli_dup_app"
    _create_cli_app_module(tmp_path, mod_name, duplicate=True)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(sys, "path", [str(tmp_path), *sys.path])
    sys.modules.pop(mod_name, None)

    rc = main(["check", "--scan", mod_name])
    assert rc == 1
    err = capsys.readouterr().err
    assert "Duplicate route" in err


def test_cli_check_fails_on_captive_dependency_and_build_succeeds_on_di_app(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    bad_mod = "cli_captive_di"
    (tmp_path / f"{bad_mod}.py").write_text(
        """from __future__ import annotations

from shetabpy import GET, Inject, Scope, Service


@Service(scope=Scope.REQUEST)
class ReqSvc:
    pass


@Service(scope=Scope.APPLICATION)
class AppSvc:
    def __init__(self, req: Inject[ReqSvc]) -> None:
        self.req = req


@GET("/")
async def index(svc: Inject[AppSvc]) -> dict[str, str]:
    return {"ok": "no"}
""",
        encoding="utf-8",
    )

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(sys, "path", [str(tmp_path), *sys.path])
    sys.modules.pop(bad_mod, None)

    rc_bad = main(["check", "--scan", bad_mod])
    assert rc_bad == 1
    assert "Captive dependency" in capsys.readouterr().err

    good_mod = "cli_good_di"
    (tmp_path / f"{good_mod}.py").write_text(
        """from __future__ import annotations

from shetabpy import GET, Inject, Scope, Service


@Service(scope=Scope.APPLICATION)
class GoodSvc:
    def label(self) -> str:
        return "ok"


@GET("/")
async def index(svc: Inject[GoodSvc]) -> dict[str, str]:
    return {"ok": svc.label()}
""",
        encoding="utf-8",
    )
    sys.modules.pop(good_mod, None)

    rc_check = main(["check", "--scan", good_mod])
    assert rc_check == 0
    assert "provider(s) validated" in capsys.readouterr().out

    rc_build = main(["build", "--scan", good_mod, "--output", ".shetab"])
    assert rc_build == 0
    assert (tmp_path / ".shetab" / "compiled_app.py").is_file()


def test_cli_generate_types_writes_portable_ts_and_openapi(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    import re

    mod_name = "cli_types_app"
    (tmp_path / f"{mod_name}.py").write_text(
        """from __future__ import annotations

from enum import StrEnum

from pydantic import BaseModel

from shetabpy import GET, POST


class Status(StrEnum):
    OK = "ok"


class ItemIn(BaseModel):
    name: str
    status: Status = Status.OK


class ItemOut(BaseModel):
    id: int
    name: str


@GET("/items")
async def list_items() -> list[ItemOut]:
    return []


@POST("/items", status_code=201)
async def create_item(data: ItemIn) -> ItemOut:
    return ItemOut(id=1, name=data.name)
""",
        encoding="utf-8",
    )

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(sys, "path", [str(tmp_path), *sys.path])
    sys.modules.pop(mod_name, None)

    rc = main(["generate", "types", "--scan", mod_name])
    assert rc == 0
    out = capsys.readouterr().out
    assert ".shetab/types.ts" in out
    assert ".shetab/openapi.json" in out

    ts_text = (tmp_path / ".shetab" / "types.ts").read_text(encoding="utf-8")
    openapi_text = (tmp_path / ".shetab" / "openapi.json").read_text(encoding="utf-8")

    abs_pattern = re.compile(r"(?:[A-Za-z]:[/\\]|/Users/|/home/)")
    assert not abs_pattern.search(ts_text)
    assert not abs_pattern.search(openapi_text)
    assert "export enum Status" in ts_text
    assert "export interface ItemOut" in ts_text
    assert json.loads(openapi_text)["openapi"] == "3.1.0"

    # Absolute output path must be rejected (Rule 17).
    rc_abs = main(["generate", "types", "--scan", mod_name, "--output", str(tmp_path / "abs.ts")])
    assert rc_abs == 1
    assert "project-relative" in capsys.readouterr().err


def test_cli_new_configures_local_uv_sources_when_requested_or_in_checkout(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.chdir(tmp_path)

    # 1. Outside a shetabpy checkout without --shetabpy-path -> no [tool.uv.sources].
    assert main(["new", "external-api"]) == 0
    capsys.readouterr()
    ext_toml = (tmp_path / "external-api" / "pyproject.toml").read_text(encoding="utf-8")
    assert "[tool.uv.sources]" not in ext_toml

    # 2. Explicit relative --shetabpy-path -> writes [tool.uv.sources].
    assert main(["new", "linked-api", "--shetabpy-path", "../ShetabPy"]) == 0
    capsys.readouterr()
    linked_toml = (tmp_path / "linked-api" / "pyproject.toml").read_text(encoding="utf-8")
    assert '[tool.uv.sources]\nshetabpy = { path = "../ShetabPy", editable = true }' in linked_toml

    # 3. Absolute --shetabpy-path must be rejected.
    assert main(["new", "bad-api", "--shetabpy-path", str(tmp_path)]) == 1
    assert "relative path" in capsys.readouterr().err

    # 4. Inside a local shetabpy checkout -> defaults to path = "..".
    (tmp_path / "pyproject.toml").write_text(
        '[project]\nname = "shetabpy"\nversion = "0.1.0"\n',
        encoding="utf-8",
    )
    assert main(["new", "local-api"]) == 0
    capsys.readouterr()
    local_toml = (tmp_path / "local-api" / "pyproject.toml").read_text(encoding="utf-8")
    assert '[tool.uv.sources]\nshetabpy = { path = "..", editable = true }' in local_toml


def test_cli_dev_start_and_new_commands(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    import re

    from shetabpy.deployment import PersistentWorkerAdapter, RuntimeProfile

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(sys, "path", [str(tmp_path), *sys.path])

    # 1. `shetabpy new` scaffolds a clean project without absolute paths.
    rc_new = main(["new", "demo-api"])
    assert rc_new == 0
    assert "demo-api" in capsys.readouterr().out

    proj_dir = tmp_path / "demo-api"
    assert (proj_dir / "pyproject.toml").is_file()
    assert (proj_dir / ".env.example").is_file()
    assert (proj_dir / "src" / "demo_api" / "routes.py").is_file()
    assert (proj_dir / ".agents" / "skills" / "shetabpy" / "SKILL.md").is_file()
    assert (proj_dir / ".agents" / "skills" / ".shetabpy-skills.json").is_file()
    for filename in ("__init__.py", "model.py", "repository.py", "service.py", "controller.py"):
        assert (proj_dir / "src" / "demo_api" / "items" / filename).is_file()
    for file_path in proj_dir.rglob("*"):
        if file_path.is_file():
            content = file_path.read_text(encoding="utf-8")
            assert not re.search(
                r"(?:(?<![A-Za-z0-9_+.-])[A-Za-z]:(?:\\|/(?!/))|/Users/|/home/)",
                content,
            )

    # Rejects path-traversal / non-simple project names.
    assert main(["new", "../escape"]) == 1
    assert "simple relative folder" in capsys.readouterr().err

    # 2. `shetabpy start` fails cleanly if compiled artifact is missing.
    assert main(["start"]) == 1
    assert "not found" in capsys.readouterr().err

    # 3. Build demo-api then verify `shetabpy start` and `shetabpy dev` invocations.
    monkeypatch.chdir(proj_dir)
    monkeypatch.setattr(sys, "path", [str(proj_dir / "src"), *sys.path])
    for mod_name in [
        name for name in sys.modules if name == "demo_api" or name.startswith("demo_api.")
    ]:
        sys.modules.pop(mod_name, None)

    assert main(["build", "--scan", "demo_api"]) == 0
    assert main(["start", "--mode", "ephemeral"]) == 0
    assert "Ephemeral entrypoint ready" in capsys.readouterr().out

    recorded_calls: list[tuple[object, RuntimeProfile, bool]] = []

    def fake_run(
        app_target: object,
        profile: RuntimeProfile,
        config: object = None,
        *,
        factory: bool = False,
    ) -> None:
        del config
        recorded_calls.append((app_target, profile, factory))

    monkeypatch.setattr(PersistentWorkerAdapter, "run", staticmethod(fake_run))

    assert main(["start", "--host", "0.0.0.0", "--port", "9001", "--workers", "2"]) == 0
    assert main(["dev", "--scan", "demo_api", "--port", "8088"]) == 0

    assert len(recorded_calls) == 2
    start_target, start_profile, start_factory = recorded_calls[0]
    assert start_target == "shetabpy.deployment.adapters:load_compiled_app_from_env"
    assert start_profile.workers == 2
    assert start_profile.port == 9001
    assert start_factory is True

    dev_target, dev_profile, dev_factory = recorded_calls[1]
    assert dev_target == "shetabpy.deployment.adapters:load_compiled_app_from_env"
    assert dev_profile.reload is True
    assert dev_profile.reload_dirs == (".shetab",)
    assert dev_profile.port == 8088
    assert dev_factory is True


def test_cli_new_generates_documented_env_example(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.chdir(tmp_path)
    assert main(["new", "env-api"]) == 0
    capsys.readouterr()

    proj_dir = tmp_path / "env-api"
    env_example_path = proj_dir / ".env.example"
    assert env_example_path.is_file()

    lines = env_example_path.read_text(encoding="utf-8").splitlines()
    parsed: dict[str, str] = {}
    for idx, line in enumerate(lines):
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        assert "=" in stripped, f"Expected KEY=VALUE line, got: {stripped!r}"
        key, value = stripped.split("=", 1)
        assert idx > 0 and lines[idx - 1].strip().startswith("#"), (
            f"Key {key!r} must have an explanatory comment immediately above it."
        )
        assert lines[idx - 1].lstrip("#").strip(), f"Comment above key {key!r} must not be empty."
        parsed[key] = value

    expected_keys = (
        {f"SHETAB_{name.upper()}" for name in ShetabConfig.model_fields}
        | {"SHETAB_COMPILED_APP"}
        | {f"SHETAB_DB_{name.upper()}" for name in DatabaseConfig.model_fields}
        | {f"SHETAB_CACHE_{name.upper()}" for name in CacheConfig.model_fields}
        | {f"SHETAB_RATE_LIMIT_{name.upper()}" for name in RateLimitConfig.model_fields}
        | {f"SHETAB_STORAGE_{name.upper()}" for name in StorageConfig.model_fields}
    )
    assert set(parsed) == expected_keys
    assert parsed["SHETAB_COMPILED_APP"] == ".shetab/compiled_app.py"

    for env_key in list(os.environ):
        if env_key.startswith("SHETAB_"):
            monkeypatch.delenv(env_key, raising=False)

    (proj_dir / ".env").write_text(env_example_path.read_text(encoding="utf-8"), encoding="utf-8")
    monkeypatch.chdir(proj_dir)

    app_cfg = ShetabConfig()
    assert app_cfg.app_name == "env-api"
    assert app_cfg.environment == "development"
    assert app_cfg.debug is False
    assert app_cfg.host == "127.0.0.1"
    assert app_cfg.port == 8000
    assert app_cfg.workers == 1
    assert app_cfg.log_level == "INFO"
    assert app_cfg.log_format == "text"
    assert app_cfg.max_request_body_bytes == 1_048_576

    db_cfg = DatabaseConfig()
    assert db_cfg.url == "sqlite+aiosqlite:///:memory:"
    assert db_cfg.echo is False
    assert db_cfg.pool_size == 5
    assert db_cfg.max_overflow == 10
    assert db_cfg.pool_timeout == 30.0
    assert db_cfg.pool_recycle == 1800
    assert db_cfg.pool_pre_ping is True
    assert db_cfg.use_null_pool is False
    assert db_cfg.auto_commit is False

    cache_cfg = CacheConfig()
    assert cache_cfg.backend == "filesystem"
    assert cache_cfg.dir == ".shetab/cache"
    assert cache_cfg.max_bytes == 104_857_600
    assert cache_cfg.max_entries == 10_000
    assert cache_cfg.url is None
    assert cache_cfg.key_prefix == "shetab:"
    assert cache_cfg.default_ttl == 300
    assert cache_cfg.fail_open is True
    assert cache_cfg.socket_timeout == 2.0
    assert app_cfg.trusted_proxies == ()

    rl_cfg = RateLimitConfig()
    assert rl_cfg.backend == "cache"
    assert rl_cfg.enabled is True
    assert rl_cfg.key_prefix == "shetab:rl:"
    assert rl_cfg.dir == ".shetab/ratelimit"
    assert rl_cfg.url is None
    assert rl_cfg.max_entries == 50_000
    assert rl_cfg.fail_open is True

    storage_cfg = StorageConfig()
    assert storage_cfg.backend == "filesystem"
    assert storage_cfg.dir == ".shetab/uploads"
    assert storage_cfg.bucket is None
    assert storage_cfg.endpoint_url is None
    assert storage_cfg.region == "auto"
    assert storage_cfg.access_key_id is None
    assert storage_cfg.secret_access_key is None
    assert storage_cfg.key_prefix == ""
    assert storage_cfg.public_base_url is None
    assert storage_cfg.force_path_style is False


async def test_cli_generate_module_and_individual_files_end_to_end(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    import re

    import httpx

    from shetabpy.deployment import load_compiled_app_from_path

    monkeypatch.chdir(tmp_path)
    assert main(["new", "shop-api"]) == 0
    capsys.readouterr()

    proj_dir = tmp_path / "shop-api"
    monkeypatch.chdir(proj_dir)
    monkeypatch.setattr(sys, "path", [str(proj_dir / "src"), *sys.path])

    def _clear_shop_modules() -> None:
        for mod_name in [
            name for name in sys.modules if name == "shop_api" or name.startswith("shop_api.")
        ]:
            sys.modules.pop(mod_name, None)

    _clear_shop_modules()
    try:
        # 1. Full module scaffolding via `g` alias.
        assert main(["g", "module", "products"]) == 0
        out = capsys.readouterr().out
        assert "products/controller.py" in out

        products_dir = proj_dir / "src" / "shop_api" / "products"
        for filename in ("__init__.py", "model.py", "repository.py", "service.py", "controller.py"):
            file_path = products_dir / filename
            assert file_path.is_file()
            assert not re.search(
                r"(?:(?<![A-Za-z0-9_+.-])[A-Za-z]:(?:\\|/(?!/))|/Users/|/home/)",
                file_path.read_text(encoding="utf-8"),
            )

        assert main(["check"]) == 0
        assert main(["build"]) == 0
        capsys.readouterr()

        types_ts = (proj_dir / ".shetab" / "types.ts").read_text(encoding="utf-8")
        assert "export interface ProductCreate" in types_ts
        assert "export interface ProductUpdate" in types_ts
        assert "export interface ProductOut" in types_ts

        compiled_app = load_compiled_app_from_path(proj_dir / ".shetab" / "compiled_app.py")
        async with (
            compiled_app,
            httpx.AsyncClient(
                transport=httpx.ASGITransport(app=compiled_app),
                base_url="http://testserver",
            ) as client,
        ):
            list_empty = await client.get("/products")
            assert list_empty.status_code == 200
            assert list_empty.json() == []

            created = await client.post("/products", json={"name": "Keyboard"})
            assert created.status_code == 201
            assert created.json() == {"id": 1, "name": "Keyboard"}

            fetched = await client.get("/products/1")
            assert fetched.status_code == 200
            assert fetched.json() == {"id": 1, "name": "Keyboard"}

            updated = await client.put("/products/1", json={"name": "Mechanical Keyboard"})
            assert updated.status_code == 200
            assert updated.json() == {"id": 1, "name": "Mechanical Keyboard"}

            deleted = await client.delete("/products/1")
            assert deleted.status_code == 200
            assert deleted.json() == {"deleted": True}

            missing = await client.get("/products/1")
            assert missing.status_code == 404

            items_empty = await client.get("/items")
            assert items_empty.status_code == 200
            assert items_empty.json() == []

            item_created = await client.post("/items", json={"name": "Book"})
            assert item_created.status_code == 201
            assert item_created.json() == {"id": 1, "name": "Book"}

        # 2. Incremental individual generation (model -> repository -> service -> controller).
        assert main(["generate", "model", "orders"]) == 0
        assert main(["generate", "repository", "orders"]) == 0
        assert main(["generate", "service", "orders"]) == 0
        assert main(["generate", "controller", "orders"]) == 0
        capsys.readouterr()

        # 3. Standalone individual files without siblings.
        assert main(["g", "ctrl", "health-check"]) == 0
        assert main(["g", "svc", "notifier"]) == 0
        assert main(["g", "repo", "audit-log"]) == 0
        assert main(["generate", "model", "settings"]) == 0
        capsys.readouterr()

        # 4. Nested module.
        assert main(["g", "mod", "billing/invoices"]) == 0
        capsys.readouterr()

        # 5. Duplicate prevention without --force, and overwrite with --force.
        assert main(["g", "ctrl", "health-check"]) == 1
        assert "already exist" in capsys.readouterr().err
        assert main(["g", "ctrl", "health-check", "--force"]) == 0
        capsys.readouterr()

        _clear_shop_modules()
        assert main(["check"]) == 0
        assert main(["build"]) == 0
        capsys.readouterr()

        assert main(["routes", "--json"]) == 0
        routes_json = json.loads(capsys.readouterr().out)
        paths = {entry["path"] for entry in routes_json}
        assert "/items" in paths
        assert "/products" in paths
        assert "/orders" in paths
        assert "/health-check" in paths
        assert "/billing/invoices" in paths
    finally:
        _clear_shop_modules()


def test_cli_skills_new_and_update_old_scaffold(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from shetabpy import __version__

    monkeypatch.chdir(tmp_path)

    # 1. `shetabpy new` installs version-matched AI skills by default.
    assert main(["new", "with-skills"]) == 0
    capsys.readouterr()
    with_skills_dir = tmp_path / "with-skills"
    assert (with_skills_dir / ".agents" / "skills" / "shetabpy" / "SKILL.md").is_file()
    monkeypatch.chdir(with_skills_dir)
    assert main(["skills", "status", "--check"]) == 0
    assert main(["skills", "update", "--check"]) == 0
    capsys.readouterr()

    # 2. Simulate an older scaffold without AI skills (`--no-skills`).
    monkeypatch.chdir(tmp_path)
    assert main(["new", "legacy-api", "--no-skills"]) == 0
    capsys.readouterr()
    legacy_dir = tmp_path / "legacy-api"
    assert not (legacy_dir / ".agents").exists()

    monkeypatch.chdir(legacy_dir)
    assert main(["skills", "status", "--check"]) == 1
    assert "missing" in capsys.readouterr().out
    assert main(["skills", "update", "--check"]) == 1
    capsys.readouterr()

    # Running `shetabpy skills update` installs skills into the old scaffold.
    assert main(["skills", "update"]) == 0
    assert "Installed ShetabPy" in capsys.readouterr().out
    assert (legacy_dir / ".agents" / "skills" / "shetabpy" / "SKILL.md").is_file()
    assert main(["skills", "status", "--check"]) == 0
    capsys.readouterr()

    # 3. Simulate an outdated version in the manifest after framework upgrade.
    manifest_path = legacy_dir / ".agents" / "skills" / ".shetabpy-skills.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["shetabpy_version"] = "0.0.9"
    manifest_path.write_text(json.dumps(manifest, indent=2), encoding="utf-8")

    assert main(["skills", "status", "--check"]) == 1
    assert "outdated" in capsys.readouterr().out
    assert main(["skills", "update"]) == 0
    assert f"to v{__version__}" in capsys.readouterr().out
    assert main(["skills", "status", "--check"]) == 0
    capsys.readouterr()

    # 4. Local edits are protected unless --force is passed.
    skill_md = legacy_dir / ".agents" / "skills" / "shetabpy" / "SKILL.md"
    skill_md.write_text("# custom local edit\n", encoding="utf-8")
    assert main(["skills", "update"]) == 1
    assert "locally modified" in capsys.readouterr().err
    assert main(["skills", "update", "--force"]) == 0
    capsys.readouterr()
    assert f'framework_version: "{__version__}"' in skill_md.read_text(encoding="utf-8")


def test_cli_hardened_error_handling_exit_codes_and_verbose(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    import importlib

    from shetabpy.exceptions import CLIError, ShetabError

    cli_main = importlib.import_module("shetabpy.cli.main")

    with pytest.raises(ShetabError):
        raise CLIError("bad cli arg")

    def raise_os_error(_args: object) -> int:
        raise OSError("disk full")

    monkeypatch.setattr(cli_main, "_cmd_check", raise_os_error)
    assert main(["check"]) == 1
    assert "error: disk full" in capsys.readouterr().err

    def raise_unexpected(_args: object) -> int:
        raise RuntimeError("boom")

    monkeypatch.setattr(cli_main, "_cmd_check", raise_unexpected)
    assert main(["check"]) == 1
    err_concise = capsys.readouterr().err
    assert "error: unexpected RuntimeError: boom" in err_concise
    assert "--verbose" in err_concise

    assert main(["--verbose", "check"]) == 1
    err_verbose = capsys.readouterr().err
    assert "Traceback (most recent call last):" in err_verbose
    assert "RuntimeError: boom" in err_verbose

    def raise_interrupt(_args: object) -> int:
        raise KeyboardInterrupt

    monkeypatch.setattr(cli_main, "_cmd_check", raise_interrupt)
    assert main(["check"]) == 130
    assert "Interrupted." in capsys.readouterr().err


def test_cli_env_status_and_update_workflow(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.chdir(tmp_path)
    assert main(["new", "env-upgrade-api"]) == 0
    capsys.readouterr()

    proj_dir = tmp_path / "env-upgrade-api"
    monkeypatch.chdir(proj_dir)

    assert main(["env", "status", "--check"]) == 0
    assert "up_to_date" in capsys.readouterr().out
    assert main(["env", "update", "--check"]) == 0
    capsys.readouterr()

    env_example = proj_dir / ".env.example"
    # Simulate an older scaffold missing SHETAB_STORAGE_* and having a custom var.
    kept_lines = [
        line
        for line in env_example.read_text(encoding="utf-8").splitlines()
        if not line.startswith("SHETAB_STORAGE_")
    ]
    env_example.write_text(
        "MY_CUSTOM_SECRET=keep-me\n" + "\n".join(kept_lines) + "\n",
        encoding="utf-8",
    )

    assert main(["env", "status", "--check"]) == 1
    out_status = capsys.readouterr().out
    assert "outdated" in out_status
    assert "SHETAB_STORAGE_BACKEND" in out_status

    assert main(["env", "update", "--check"]) == 1
    capsys.readouterr()

    assert main(["env", "update"]) == 0
    out_update = capsys.readouterr().out
    assert "Updated .env.example" in out_update
    assert "SHETAB_STORAGE_BACKEND" in out_update

    updated_content = env_example.read_text(encoding="utf-8")
    assert "MY_CUSTOM_SECRET=keep-me" in updated_content
    assert "SHETAB_STORAGE_BACKEND=filesystem" in updated_content
    assert main(["env", "status", "--check"]) == 0
    capsys.readouterr()

    assert main(["env", "update", "--force"]) == 0
    assert "Regenerated ShetabPy env example" in capsys.readouterr().out
    assert "MY_CUSTOM_SECRET=keep-me" not in env_example.read_text(encoding="utf-8")
    assert "SHETAB_APP_NAME=env-upgrade-api" in env_example.read_text(encoding="utf-8")
