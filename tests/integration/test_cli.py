"""Integration tests for the `shetabpy` CLI (`build`, `check`, `routes`)."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

from shetabpy.cli.main import main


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
