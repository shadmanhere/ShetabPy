"""Feature module and individual component scaffolding for the `shetabpy` CLI."""

from __future__ import annotations

import ast
import keyword
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from shetabpy.core.discovery import load_pyproject_scan_config
from shetabpy.exceptions import ShetabError

ScaffoldComponent = Literal["model", "repository", "service", "controller"]


@dataclass(frozen=True, slots=True)
class ModuleSpec:
    """Normalized names and routing metadata derived from a user-supplied module name."""

    segments: tuple[str, ...]
    slugs: tuple[str, ...]
    entity: str
    route_path: str
    tag: str
    display_name: str


@dataclass(frozen=True, slots=True)
class ScaffoldResult:
    """Summary of directories and files created by a scaffold operation."""

    target_dir: Path
    created_files: tuple[Path, ...]


def _singularize_word(word: str) -> str:
    if word.endswith("ies") and len(word) > 3:
        return f"{word[:-3]}y"
    if word.endswith(("sses", "shes", "ches", "xes", "zes")) and len(word) > 4:
        return word[:-2]
    if word.endswith("s") and not word.endswith(("ss", "us", "is")) and len(word) > 2:
        return word[:-1]
    return word


def _to_pascal_entity(identifier: str) -> str:
    words = [part for part in identifier.split("_") if part]
    if not words:
        raise ShetabError(f"Cannot derive entity class name from {identifier!r}.")
    words[-1] = _singularize_word(words[-1])
    return "".join(f"{word[:1].upper()}{word[1:]}" for word in words)


def parse_module_spec(raw_name: str) -> ModuleSpec:
    """Validate and normalize a module name or slash-separated relative path."""
    cleaned = raw_name.strip()
    if not cleaned:
        raise ShetabError("Module name must not be empty.")
    if "\\" in cleaned or cleaned.startswith("/") or Path(cleaned).is_absolute():
        raise ShetabError(
            f"Module name {raw_name!r} must be a relative name or slash-separated path."
        )

    raw_parts = cleaned.split("/")
    segments: list[str] = []
    slugs: list[str] = []
    for part in raw_parts:
        if not part or part in {".", ".."}:
            raise ShetabError(f"Invalid module path segment in {raw_name!r}.")
        if part.startswith("-") or part.endswith("-") or "--" in part:
            raise ShetabError(f"Invalid hyphen placement in module segment {part!r}.")
        ident = part.replace("-", "_").lower()
        if not ident.isidentifier() or keyword.iskeyword(ident):
            raise ShetabError(
                f"Module segment {part!r} must be a valid non-keyword Python identifier."
            )
        segments.append(ident)
        slugs.append(part.lower().replace("_", "-"))

    entity = _to_pascal_entity(segments[-1])
    route_path = "/".join(slugs)
    return ModuleSpec(
        segments=tuple(segments),
        slugs=tuple(slugs),
        entity=entity,
        route_path=route_path,
        tag=slugs[-1],
        display_name="/".join(segments),
    )


def resolve_target_base_dir(
    cwd: Path,
    *,
    dir_arg: str | None = None,
    package_arg: str | None = None,
) -> Path:
    """Resolve the project package directory where scaffolded modules/files are placed."""
    resolved_cwd = cwd.resolve()
    if dir_arg is not None:
        cleaned_dir = dir_arg.strip()
        if not cleaned_dir:
            raise ShetabError("Target directory --dir must not be empty.")
        rel_dir = Path(cleaned_dir)
        if rel_dir.is_absolute():
            raise ShetabError("Target directory --dir must be project-relative, not absolute.")
        candidate = (resolved_cwd / rel_dir).resolve()
        if not candidate.is_relative_to(resolved_cwd):
            raise ShetabError("Target directory --dir must stay inside the project root.")
        return candidate

    pkg_name: str
    if package_arg is not None:
        cleaned_pkg = package_arg.strip()
        if not cleaned_pkg:
            raise ShetabError("Package name --package must not be empty.")
        pkg_name = cleaned_pkg
    else:
        scan_modules, _ = load_pyproject_scan_config(cwd)
        if not scan_modules:
            raise ShetabError(
                "No target package found. Pass --package, --dir, or configure "
                "[tool.shetabpy].scan in pyproject.toml."
            )
        pkg_name = scan_modules[0]

    pkg_parts = pkg_name.split(".")
    if any(not part.isidentifier() or keyword.iskeyword(part) for part in pkg_parts):
        raise ShetabError(f"Target package {pkg_name!r} is not a valid Python package path.")

    pkg_rel = Path(*pkg_parts)
    src_pkg = resolved_cwd / "src" / pkg_rel
    flat_pkg = resolved_cwd / pkg_rel
    if src_pkg.is_dir():
        return src_pkg
    if flat_pkg.is_dir():
        return flat_pkg
    if (resolved_cwd / "src").is_dir():
        return src_pkg
    return flat_pkg


def _ensure_package_inits(base_dir: Path, module_dir: Path) -> list[Path]:
    created: list[Path] = []
    module_dir.mkdir(parents=True, exist_ok=True)
    rel_parts = module_dir.relative_to(base_dir).parts
    current = base_dir
    dirs_to_init = [current]
    for part in rel_parts:
        current = current / part
        dirs_to_init.append(current)

    for directory in dirs_to_init:
        init_file = directory / "__init__.py"
        if not init_file.exists():
            init_file.write_text("", encoding="utf-8")
            created.append(init_file)
    return created


def _file_defines_class(path: Path, class_name: str) -> bool:
    if not path.is_file():
        return False
    try:
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    except (OSError, SyntaxError):
        return False
    return any(isinstance(node, ast.ClassDef) and node.name == class_name for node in tree.body)


def render_model(spec: ModuleSpec) -> str:
    """Render Pydantic DTO schemas for a feature module."""
    e = spec.entity
    return f'''"""Pydantic DTOs for the {spec.display_name} module."""

from __future__ import annotations

from pydantic import BaseModel


class {e}Base(BaseModel):
    """Shared {e} fields."""

    name: str


class {e}Create({e}Base):
    """Request payload for creating a {e}."""


class {e}Update(BaseModel):
    """Partial update payload for a {e}."""

    name: str | None = None


class {e}Out({e}Base):
    """Response representation for a {e}."""

    id: int
'''


def render_repository(spec: ModuleSpec, *, use_model: bool) -> str:
    """Render an @Service repository, wired to `.model` DTOs when available."""
    e = spec.entity
    if use_model:
        return f'''"""Repository persistence layer for the {spec.display_name} module."""

from __future__ import annotations

from shetabpy import Scope, Service

from .model import {e}Create, {e}Out, {e}Update


@Service(scope=Scope.APPLICATION)
class {e}Repository:
    """In-memory repository for {e} records."""

    def __init__(self) -> None:
        self._items: dict[int, {e}Out] = {{}}
        self._next_id: int = 1

    async def list_all(self) -> list[{e}Out]:
        """Return all stored {e} records."""
        return list(self._items.values())

    async def get_by_id(self, item_id: int) -> {e}Out | None:
        """Return a single {e} record by ID, or None if missing."""
        return self._items.get(item_id)

    async def create(self, data: {e}Create) -> {e}Out:
        """Persist and return a new {e} record."""
        item = {e}Out(id=self._next_id, name=data.name)
        self._items[item.id] = item
        self._next_id += 1
        return item

    async def update(self, item_id: int, data: {e}Update) -> {e}Out | None:
        """Update an existing {e} record and return it, or None if missing."""
        existing = self._items.get(item_id)
        if existing is None:
            return None
        update_fields: dict[str, object] = {{}}
        if data.name is not None:
            update_fields["name"] = data.name
        updated = existing.model_copy(update=update_fields)
        self._items[item_id] = updated
        return updated

    async def delete(self, item_id: int) -> bool:
        """Delete a {e} record by ID and return whether it existed."""
        return self._items.pop(item_id, None) is not None
'''

    return f'''"""Repository persistence layer for the {spec.display_name} module."""

from __future__ import annotations

from shetabpy import Scope, Service


@Service(scope=Scope.APPLICATION)
class {e}Repository:
    """In-memory repository for {e} records."""

    def __init__(self) -> None:
        self._items: dict[int, dict[str, object]] = {{}}
        self._next_id: int = 1

    async def list_all(self) -> list[dict[str, object]]:
        """Return all stored {e} records."""
        return list(self._items.values())

    async def get_by_id(self, item_id: int) -> dict[str, object] | None:
        """Return a single {e} record by ID, or None if missing."""
        return self._items.get(item_id)

    async def create(self, name: str) -> dict[str, object]:
        """Persist and return a new {e} record."""
        item: dict[str, object] = {{"id": self._next_id, "name": name}}
        self._items[self._next_id] = item
        self._next_id += 1
        return item

    async def delete(self, item_id: int) -> bool:
        """Delete a {e} record by ID and return whether it existed."""
        return self._items.pop(item_id, None) is not None
'''


def render_service(
    spec: ModuleSpec,
    *,
    use_repository: bool,
    use_model: bool,
) -> str:
    """Render an @Service business-logic class, wired to `.repository` and `.model`."""
    e = spec.entity
    if use_repository and use_model:
        return f'''"""Service business-logic layer for the {spec.display_name} module."""

from __future__ import annotations

from shetabpy import HTTPException, Inject, Scope, Service

from .model import {e}Create, {e}Out, {e}Update
from .repository import {e}Repository


@Service(scope=Scope.APPLICATION)
class {e}Service:
    """Application service coordinating {e} operations."""

    def __init__(self, repository: Inject[{e}Repository]) -> None:
        self.repository = repository

    async def list_items(self) -> list[{e}Out]:
        """Return all {e} records."""
        return await self.repository.list_all()

    async def get_item(self, item_id: int) -> {e}Out:
        """Return a single {e} by ID or raise HTTP 404."""
        item = await self.repository.get_by_id(item_id)
        if item is None:
            raise HTTPException(404, "{e} not found.", error_code="not_found")
        return item

    async def create_item(self, data: {e}Create) -> {e}Out:
        """Create and return a new {e}."""
        return await self.repository.create(data)

    async def update_item(self, item_id: int, data: {e}Update) -> {e}Out:
        """Update an existing {e} by ID or raise HTTP 404."""
        updated = await self.repository.update(item_id, data)
        if updated is None:
            raise HTTPException(404, "{e} not found.", error_code="not_found")
        return updated

    async def delete_item(self, item_id: int) -> None:
        """Delete an existing {e} by ID or raise HTTP 404."""
        deleted = await self.repository.delete(item_id)
        if not deleted:
            raise HTTPException(404, "{e} not found.", error_code="not_found")
'''

    if use_repository:
        return f'''"""Service business-logic layer for the {spec.display_name} module."""

from __future__ import annotations

from shetabpy import Inject, Scope, Service

from .repository import {e}Repository


@Service(scope=Scope.APPLICATION)
class {e}Service:
    """Application service delegating to {e}Repository."""

    def __init__(self, repository: Inject[{e}Repository]) -> None:
        self.repository = repository

    async def list_items(self) -> list[dict[str, object]]:
        """Return all {e} records."""
        return await self.repository.list_all()
'''

    return f'''"""Service business-logic layer for the {spec.display_name} module."""

from __future__ import annotations

from shetabpy import Scope, Service


@Service(scope=Scope.APPLICATION)
class {e}Service:
    """Standalone application service for {spec.display_name}."""

    async def list_items(self) -> list[dict[str, object]]:
        """Return {e} records."""
        return []
'''


def render_controller(
    spec: ModuleSpec,
    *,
    use_service: bool,
    use_model: bool,
) -> str:
    """Render an @Controller HTTP resource, wired to `.service` and `.model`."""
    e = spec.entity
    if use_service and use_model:
        return f'''"""HTTP controller routes for the {spec.display_name} module."""

from __future__ import annotations

from shetabpy import DELETE, GET, POST, PUT, Controller, Inject

from .model import {e}Create, {e}Out, {e}Update
from .service import {e}Service


@Controller("/{spec.route_path}", tags=("{spec.tag}",))
class {e}Controller:
    """REST endpoints for {spec.display_name}."""

    def __init__(self, service: Inject[{e}Service]) -> None:
        self.service = service

    @GET("/")
    async def list_items(self) -> list[{e}Out]:
        """List all {e} resources."""
        return await self.service.list_items()

    @GET("/{{item_id}}")
    async def get_item(self, item_id: int) -> {e}Out:
        """Retrieve a single {e} by ID."""
        return await self.service.get_item(item_id)

    @POST("/", status_code=201)
    async def create_item(self, data: {e}Create) -> {e}Out:
        """Create a new {e} resource."""
        return await self.service.create_item(data)

    @PUT("/{{item_id}}")
    async def update_item(self, item_id: int, data: {e}Update) -> {e}Out:
        """Update an existing {e} resource."""
        return await self.service.update_item(item_id, data)

    @DELETE("/{{item_id}}")
    async def delete_item(self, item_id: int) -> dict[str, bool]:
        """Delete an existing {e} resource."""
        await self.service.delete_item(item_id)
        return {{"deleted": True}}
'''

    if use_service:
        return f'''"""HTTP controller routes for the {spec.display_name} module."""

from __future__ import annotations

from shetabpy import GET, Controller, Inject

from .service import {e}Service


@Controller("/{spec.route_path}", tags=("{spec.tag}",))
class {e}Controller:
    """HTTP endpoints for {spec.display_name}."""

    def __init__(self, service: Inject[{e}Service]) -> None:
        self.service = service

    @GET("/")
    async def list_items(self) -> list[dict[str, object]]:
        """List {e} resources."""
        return await self.service.list_items()
'''

    return f'''"""HTTP controller routes for the {spec.display_name} module."""

from __future__ import annotations

from shetabpy import GET, Controller


@Controller("/{spec.route_path}", tags=("{spec.tag}",))
class {e}Controller:
    """HTTP endpoints for {spec.display_name}."""

    @GET("/")
    async def index(self) -> dict[str, str]:
        """Return a status payload for {spec.display_name}."""
        return {{"module": "{spec.route_path}"}}
'''


def _write_targets(
    cwd: Path,
    base_dir: Path,
    module_dir: Path,
    files: list[tuple[Path, str]],
    *,
    force: bool,
) -> ScaffoldResult:
    resolved_cwd = cwd.resolve()
    if not force:
        existing = [path for path, _ in files if path.exists()]
        if existing:
            rel_existing = ", ".join(path.relative_to(resolved_cwd).as_posix() for path in existing)
            raise ShetabError(
                f"Target file(s) already exist: {rel_existing}. Pass --force to overwrite."
            )

    init_files = _ensure_package_inits(base_dir, module_dir)
    created: list[Path] = list(init_files)
    for path, content in files:
        path.write_text(content, encoding="utf-8")
        created.append(path)

    return ScaffoldResult(
        target_dir=module_dir.relative_to(resolved_cwd),
        created_files=tuple(path.relative_to(resolved_cwd) for path in created),
    )


def generate_module(
    name: str,
    *,
    cwd: Path | None = None,
    dir_arg: str | None = None,
    package_arg: str | None = None,
    force: bool = False,
) -> ScaffoldResult:
    """Generate a complete feature module (model, repository, service, controller)."""
    resolved_cwd = (cwd if cwd is not None else Path.cwd()).resolve()
    spec = parse_module_spec(name)
    base_dir = resolve_target_base_dir(resolved_cwd, dir_arg=dir_arg, package_arg=package_arg)
    module_dir = base_dir.joinpath(*spec.segments)

    files: list[tuple[Path, str]] = [
        (module_dir / "model.py", render_model(spec)),
        (module_dir / "repository.py", render_repository(spec, use_model=True)),
        (
            module_dir / "service.py",
            render_service(spec, use_repository=True, use_model=True),
        ),
        (
            module_dir / "controller.py",
            render_controller(spec, use_service=True, use_model=True),
        ),
    ]
    return _write_targets(resolved_cwd, base_dir, module_dir, files, force=force)


def generate_component(
    kind: ScaffoldComponent,
    name: str,
    *,
    cwd: Path | None = None,
    dir_arg: str | None = None,
    package_arg: str | None = None,
    force: bool = False,
) -> ScaffoldResult:
    """Generate an individual layer file, wiring cleanly to existing siblings when present."""
    resolved_cwd = (cwd if cwd is not None else Path.cwd()).resolve()
    spec = parse_module_spec(name)
    base_dir = resolve_target_base_dir(resolved_cwd, dir_arg=dir_arg, package_arg=package_arg)
    module_dir = base_dir.joinpath(*spec.segments)

    has_model = _file_defines_class(module_dir / "model.py", f"{spec.entity}Out")
    has_repository = _file_defines_class(module_dir / "repository.py", f"{spec.entity}Repository")
    has_service = _file_defines_class(module_dir / "service.py", f"{spec.entity}Service")

    if kind == "model":
        content = render_model(spec)
    elif kind == "repository":
        content = render_repository(spec, use_model=has_model)
    elif kind == "service":
        content = render_service(spec, use_repository=has_repository, use_model=has_model)
    else:
        content = render_controller(spec, use_service=has_service, use_model=has_model)

    target_file = module_dir / f"{kind}.py"
    return _write_targets(
        resolved_cwd,
        base_dir,
        module_dir,
        [(target_file, content)],
        force=force,
    )
