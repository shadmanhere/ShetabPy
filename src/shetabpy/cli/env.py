"""Canonical `.env.example` rendering, inspection, and non-destructive updates."""

from __future__ import annotations

import re
import tomllib
from dataclasses import dataclass
from pathlib import Path
from typing import Literal, cast

from shetabpy.exceptions import CLIError

DEFAULT_ENV_EXAMPLE_FILE = ".env.example"

EnvState = Literal["missing", "outdated", "up_to_date"]
EnvAction = Literal["created", "updated", "overwritten", "up_to_date"]

_SECTION_BAR = "# " + ("=" * 78)
_ENV_ASSIGNMENT_RE = re.compile(r"^\s*(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*=")


@dataclass(frozen=True, slots=True)
class EnvEntry:
    """Single documented environment variable entry in `.env.example`."""

    key: str
    default: str
    comments: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class EnvSection:
    """Logical section of documented environment variables."""

    title: str
    entries: tuple[EnvEntry, ...]


@dataclass(frozen=True, slots=True)
class EnvStatus:
    """Inspection report comparing a project's `.env.example` against ShetabPy defaults."""

    state: EnvState
    file_path: Path
    missing_keys: tuple[str, ...]
    present_keys: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class EnvUpdateResult:
    """Summary of changes made while updating or creating `.env.example`."""

    action: EnvAction
    file_path: Path
    added_keys: tuple[str, ...]


def build_env_sections(app_name: str = "ShetabPy") -> tuple[EnvSection, ...]:
    """Return the canonical ordered `.env.example` sections and entries."""
    return (
        EnvSection(
            title="Application & Server Configuration (ShetabConfig, prefix: SHETAB_)",
            entries=(
                EnvEntry(
                    key="SHETAB_APP_NAME",
                    default=app_name,
                    comments=(
                        "Application display name reported in OpenAPI metadata and runtime info.",
                        'Default in ShetabConfig: "ShetabPy"',
                    ),
                ),
                EnvEntry(
                    key="SHETAB_ENVIRONMENT",
                    default="development",
                    comments=(
                        "Deployment environment: development | testing | staging | production.",
                        'In "production", internal exception details are never exposed '
                        "even if debug=true.",
                    ),
                ),
                EnvEntry(
                    key="SHETAB_DEBUG",
                    default="false",
                    comments=(
                        "Enable debug mode (true | false).",
                        "Exposes internal error details in HTTP responses only when "
                        "environment != production.",
                    ),
                ),
                EnvEntry(
                    key="SHETAB_HOST",
                    default="127.0.0.1",
                    comments=(
                        "Bind host address for `shetabpy dev` and `shetabpy start`.",
                        "Use 0.0.0.0 when running inside containers or production servers.",
                    ),
                ),
                EnvEntry(
                    key="SHETAB_PORT",
                    default="8000",
                    comments=("TCP port to listen on (integer between 1 and 65535).",),
                ),
                EnvEntry(
                    key="SHETAB_WORKERS",
                    default="1",
                    comments=(
                        "Number of Uvicorn worker processes for `shetabpy start` (integer >= 1).",
                        "Ignored by `shetabpy dev`, which always runs a single reloadable worker.",
                    ),
                ),
                EnvEntry(
                    key="SHETAB_LOG_LEVEL",
                    default="INFO",
                    comments=("Minimum log severity: DEBUG | INFO | WARNING | ERROR | CRITICAL.",),
                ),
                EnvEntry(
                    key="SHETAB_LOG_FORMAT",
                    default="text",
                    comments=(
                        "Log output format: text (human-readable) | "
                        "json (structured single-line JSON).",
                    ),
                ),
                EnvEntry(
                    key="SHETAB_MAX_REQUEST_BODY_BYTES",
                    default="1048576",
                    comments=(
                        "Maximum allowed HTTP request body size in bytes (integer >= 1).",
                        "Default is 1048576 (1 MiB); requests exceeding this return HTTP 413.",
                    ),
                ),
                EnvEntry(
                    key="SHETAB_REQUIRE_AUTH_BY_DEFAULT",
                    default="false",
                    comments=(
                        "Require authentication by default for all routes not marked @Public "
                        "(true | false).",
                        "When true, routes without @Authorize still require a valid "
                        "AuthIdentity unless @Public.",
                    ),
                ),
                EnvEntry(
                    key="SHETAB_TRUSTED_PROXIES",
                    default="",
                    comments=(
                        "Comma-separated or JSON list of trusted proxy IPs or CIDRs "
                        "(or '*' for any proxy).",
                        "Only forwarded headers from immediate peers matching these entries "
                        "affect Request.client_ip.",
                    ),
                ),
            ),
        ),
        EnvSection(
            title="AOT Runtime Entrypoint (shetabpy.deployment.adapters)",
            entries=(
                EnvEntry(
                    key="SHETAB_COMPILED_APP",
                    default=".shetab/compiled_app.py",
                    comments=(
                        "Project-relative path to the compiled AOT artifact loaded by",
                        "`load_compiled_app_from_env` for multi-worker `shetabpy start`,",
                        "auto-reload `shetabpy dev`, and container entrypoints.",
                    ),
                ),
            ),
        ),
        EnvSection(
            title=(
                "Database Configuration (DatabaseConfig, prefix: SHETAB_DB_, optional [db] extra)"
            ),
            entries=(
                EnvEntry(
                    key="SHETAB_DB_URL",
                    default="sqlite+aiosqlite:///:memory:",
                    comments=(
                        "Async SQLAlchemy database connection URL.",
                        "Examples:",
                        "  sqlite+aiosqlite:///./app.db",
                        "  postgresql+asyncpg://user:password@localhost:5432/dbname",
                    ),
                ),
                EnvEntry(
                    key="SHETAB_DB_ECHO",
                    default="false",
                    comments=(
                        "Log all generated SQL statements via SQLAlchemy engine echo "
                        "(true | false).",
                    ),
                ),
                EnvEntry(
                    key="SHETAB_DB_POOL_SIZE",
                    default="5",
                    comments=(
                        "Persistent connection pool size (integer >= 1).",
                        "Ignored for SQLite URLs or when SHETAB_DB_USE_NULL_POOL=true.",
                    ),
                ),
                EnvEntry(
                    key="SHETAB_DB_MAX_OVERFLOW",
                    default="10",
                    comments=(
                        "Maximum temporary overflow connections beyond SHETAB_DB_POOL_SIZE "
                        "(integer >= 0).",
                    ),
                ),
                EnvEntry(
                    key="SHETAB_DB_POOL_TIMEOUT",
                    default="30.0",
                    comments=(
                        "Seconds to wait for a pooled connection before raising a timeout "
                        "error (float > 0).",
                    ),
                ),
                EnvEntry(
                    key="SHETAB_DB_POOL_RECYCLE",
                    default="1800",
                    comments=(
                        "Seconds before recycling a pooled connection "
                        "(integer >= -1; -1 disables recycling).",
                    ),
                ),
                EnvEntry(
                    key="SHETAB_DB_POOL_PRE_PING",
                    default="true",
                    comments=(
                        "Test pooled connections for liveness before checkout (true | false).",
                    ),
                ),
                EnvEntry(
                    key="SHETAB_DB_USE_NULL_POOL",
                    default="false",
                    comments=(
                        "Disable connection pooling and use SQLAlchemy NullPool (true | false).",
                        "Recommended true for serverless/ephemeral workloads.",
                    ),
                ),
                EnvEntry(
                    key="SHETAB_DB_AUTO_COMMIT",
                    default="false",
                    comments=(
                        "Automatically commit open transactions when a request-scoped "
                        "AsyncSession exits",
                        "without error (true | false). Default false; explicit "
                        "`transaction()` is recommended.",
                    ),
                ),
            ),
        ),
        EnvSection(
            title="Cache Configuration (CacheConfig, prefix: SHETAB_CACHE_)",
            entries=(
                EnvEntry(
                    key="SHETAB_CACHE_BACKEND",
                    default="filesystem",
                    comments=(
                        "Cache backend implementation: filesystem | memory | redis | noop | "
                        "pkg.mod:factory.",
                        "Default is filesystem (safe for 500MB/1-vCPU VPS; switch to redis "
                        "for Kubernetes).",
                    ),
                ),
                EnvEntry(
                    key="SHETAB_CACHE_DIR",
                    default=".shetab/cache",
                    comments=(
                        "Directory where FilesystemCacheBackend stores sharded cache files "
                        "(used when backend=filesystem).",
                    ),
                ),
                EnvEntry(
                    key="SHETAB_CACHE_MAX_BYTES",
                    default="104857600",
                    comments=(
                        "Maximum total cached bytes on disk for filesystem backend "
                        "(integer >= 1; default 100 MiB).",
                    ),
                ),
                EnvEntry(
                    key="SHETAB_CACHE_MAX_ENTRIES",
                    default="10000",
                    comments=(
                        "Maximum number of entries in filesystem or memory cache backends "
                        "(integer >= 1).",
                    ),
                ),
                EnvEntry(
                    key="SHETAB_CACHE_URL",
                    default="",
                    comments=(
                        "Redis connection URL (required when backend=redis, "
                        "e.g. redis://localhost:6379/0).",
                    ),
                ),
                EnvEntry(
                    key="SHETAB_CACHE_KEY_PREFIX",
                    default="shetab:",
                    comments=("Key prefix prepended to keys stored by RedisCacheBackend.",),
                ),
                EnvEntry(
                    key="SHETAB_CACHE_DEFAULT_TTL",
                    default="300",
                    comments=(
                        "Default @Cache TTL in seconds when ttl= is omitted on the decorator "
                        "(integer >= 1).",
                    ),
                ),
                EnvEntry(
                    key="SHETAB_CACHE_FAIL_OPEN",
                    default="true",
                    comments=(
                        "Fail open on cache backend read/write errors instead of failing the "
                        "HTTP request (true | false).",
                    ),
                ),
                EnvEntry(
                    key="SHETAB_CACHE_SOCKET_TIMEOUT",
                    default="2.0",
                    comments=(
                        "Redis socket connect/read timeout in seconds "
                        "(float > 0; used when backend=redis).",
                    ),
                ),
            ),
        ),
        EnvSection(
            title="Rate Limit Configuration (RateLimitConfig, prefix: SHETAB_RATE_LIMIT_)",
            entries=(
                EnvEntry(
                    key="SHETAB_RATE_LIMIT_BACKEND",
                    default="cache",
                    comments=(
                        "Rate limit backend: cache | memory | filesystem | redis | noop | "
                        "pkg.mod:factory.",
                        "Default is 'cache' (delegates to CacheBackend with isolated key_prefix).",
                    ),
                ),
                EnvEntry(
                    key="SHETAB_RATE_LIMIT_ENABLED",
                    default="true",
                    comments=("Master kill-switch for @RateLimit enforcement (true | false).",),
                ),
                EnvEntry(
                    key="SHETAB_RATE_LIMIT_KEY_PREFIX",
                    default="shetab:rl:",
                    comments=("Key prefix prepended to all rate-limit bucket counters.",),
                ),
                EnvEntry(
                    key="SHETAB_RATE_LIMIT_DIR",
                    default=".shetab/ratelimit",
                    comments=("Directory used when SHETAB_RATE_LIMIT_BACKEND=filesystem.",),
                ),
                EnvEntry(
                    key="SHETAB_RATE_LIMIT_URL",
                    default="",
                    comments=(
                        "Dedicated Redis URL when SHETAB_RATE_LIMIT_BACKEND=redis "
                        "(falls back to CacheConfig URL when using backend=cache).",
                    ),
                ),
                EnvEntry(
                    key="SHETAB_RATE_LIMIT_MAX_ENTRIES",
                    default="50000",
                    comments=(
                        "Maximum in-memory or filesystem bucket entries when using dedicated "
                        "memory/filesystem backends (integer >= 1).",
                    ),
                ),
                EnvEntry(
                    key="SHETAB_RATE_LIMIT_FAIL_OPEN",
                    default="true",
                    comments=(
                        "Allow requests through if the rate-limit backend errors (true | false).",
                    ),
                ),
            ),
        ),
        EnvSection(
            title="Storage Configuration (StorageConfig, prefix: SHETAB_STORAGE_)",
            entries=(
                EnvEntry(
                    key="SHETAB_STORAGE_BACKEND",
                    default="filesystem",
                    comments=(
                        "Object storage backend: filesystem | memory | s3 | pkg.mod:factory.",
                        "Default is filesystem (stdlib-only for 500MB/1-vCPU VPS; "
                        "switch to s3 for AWS S3 / Cloudflare R2 / MinIO).",
                    ),
                ),
                EnvEntry(
                    key="SHETAB_STORAGE_DIR",
                    default=".shetab/uploads",
                    comments=("Root directory used when SHETAB_STORAGE_BACKEND=filesystem.",),
                ),
                EnvEntry(
                    key="SHETAB_STORAGE_BUCKET",
                    default="",
                    comments=(
                        "S3 / R2 / MinIO bucket name (required when SHETAB_STORAGE_BACKEND=s3).",
                    ),
                ),
                EnvEntry(
                    key="SHETAB_STORAGE_ENDPOINT_URL",
                    default="",
                    comments=(
                        "Optional custom S3 endpoint URL (required for Cloudflare R2, MinIO, "
                        "DigitalOcean Spaces, Backblaze B2).",
                        "Example (Cloudflare R2): https://<account_id>.r2.cloudflarestorage.com",
                        "Example (MinIO):         http://127.0.0.1:9000",
                    ),
                ),
                EnvEntry(
                    key="SHETAB_STORAGE_REGION",
                    default="auto",
                    comments=(
                        "S3 region name (default: auto, compatible with Cloudflare R2 and "
                        "custom S3 providers).",
                    ),
                ),
                EnvEntry(
                    key="SHETAB_STORAGE_ACCESS_KEY_ID",
                    default="",
                    comments=(
                        "Static S3 access key ID (leave empty when using Kubernetes IAM/IRSA "
                        "or AWS instance profiles).",
                    ),
                ),
                EnvEntry(
                    key="SHETAB_STORAGE_SECRET_ACCESS_KEY",
                    default="",
                    comments=(
                        "Static S3 secret access key (leave empty when using Kubernetes "
                        "IAM/IRSA or AWS instance profiles).",
                    ),
                ),
                EnvEntry(
                    key="SHETAB_STORAGE_KEY_PREFIX",
                    default="",
                    comments=(
                        "Optional relative key prefix prepended to all stored object keys "
                        "(e.g. uploads/prod).",
                    ),
                ),
                EnvEntry(
                    key="SHETAB_STORAGE_PUBLIC_BASE_URL",
                    default="",
                    comments=(
                        "Optional public CDN/base URL used to construct StoredObject.url "
                        "(e.g. https://cdn.example.com).",
                    ),
                ),
                EnvEntry(
                    key="SHETAB_STORAGE_FORCE_PATH_STYLE",
                    default="false",
                    comments=(
                        "Force path-style S3 addressing instead of virtual-hosted style "
                        "(set true for MinIO / local S3).",
                    ),
                ),
            ),
        ),
    )


def expected_env_keys() -> tuple[str, ...]:
    """Return all canonical ShetabPy environment variable keys in display order."""
    return tuple(entry.key for section in build_env_sections() for entry in section.entries)


def _render_entry_lines(entry: EnvEntry) -> list[str]:
    lines = [f"# {comment}" for comment in entry.comments]
    lines.append(f"{entry.key}={entry.default}")
    return lines


def _render_section_lines(section: EnvSection) -> list[str]:
    lines = [_SECTION_BAR, f"# {section.title}", _SECTION_BAR]
    for entry in section.entries:
        lines.append("")
        lines.extend(_render_entry_lines(entry))
    return lines


def render_env_example(app_name: str = "ShetabPy") -> str:
    """Render a documented `.env.example` covering all ShetabPy configuration keys."""
    lines: list[str] = []
    for idx, section in enumerate(build_env_sections(app_name)):
        if idx > 0:
            lines.append("")
        lines.extend(_render_section_lines(section))
    return "\n".join(lines) + "\n"


def _resolve_env_file(cwd: Path, file_arg: str | None = None) -> Path:
    resolved_cwd = cwd.resolve()
    raw_file = DEFAULT_ENV_EXAMPLE_FILE if file_arg is None else file_arg.strip()
    if not raw_file:
        raise CLIError("Env file --file must not be empty.")
    rel_file = Path(raw_file)
    if rel_file.is_absolute():
        raise CLIError("Env file --file must be project-relative, not absolute.")
    candidate = (resolved_cwd / rel_file).resolve()
    if not candidate.is_relative_to(resolved_cwd):
        raise CLIError("Env file --file must stay inside the project root.")
    if candidate.is_dir():
        raise CLIError(f"Env file path {raw_file!r} points to a directory.")
    return candidate


def _infer_app_name(cwd: Path) -> str:
    pyproject_path = cwd / "pyproject.toml"
    if not pyproject_path.is_file():
        return "ShetabPy"
    try:
        data = tomllib.loads(pyproject_path.read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError):
        return "ShetabPy"
    project_raw = data.get("project")
    if not isinstance(project_raw, dict):
        return "ShetabPy"
    name = cast("dict[str, object]", project_raw).get("name")
    if not isinstance(name, str):
        return "ShetabPy"
    cleaned = name.strip()
    if not cleaned or cleaned.lower() == "shetabpy":
        return "ShetabPy"
    return cleaned


def _parse_env_keys(content: str) -> dict[str, int]:
    keys: dict[str, int] = {}
    for idx, line in enumerate(content.splitlines()):
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        match = _ENV_ASSIGNMENT_RE.match(line)
        if match is not None:
            keys.setdefault(match.group(1), idx)
    return keys


def inspect_env_status(
    cwd: Path | None = None,
    *,
    file_arg: str | None = None,
) -> EnvStatus:
    """Inspect whether `.env.example` is missing, outdated, or up to date."""
    resolved_cwd = (cwd if cwd is not None else Path.cwd()).resolve()
    target = _resolve_env_file(resolved_cwd, file_arg)
    rel_target = target.relative_to(resolved_cwd)
    expected = expected_env_keys()

    if not target.is_file():
        return EnvStatus(
            state="missing",
            file_path=rel_target,
            missing_keys=expected,
            present_keys=(),
        )

    try:
        content = target.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise CLIError(f"Failed to read {rel_target.as_posix()!r}: {exc}") from exc

    present_map = _parse_env_keys(content)
    missing = tuple(key for key in expected if key not in present_map)
    present = tuple(key for key in expected if key in present_map)
    state: EnvState = "outdated" if missing else "up_to_date"
    return EnvStatus(
        state=state,
        file_path=rel_target,
        missing_keys=missing,
        present_keys=present,
    )


def update_env_example(
    cwd: Path | None = None,
    *,
    file_arg: str | None = None,
    force: bool = False,
    app_name: str | None = None,
) -> EnvUpdateResult:
    """Create or non-destructively update `.env.example` with missing ShetabPy keys."""
    resolved_cwd = (cwd if cwd is not None else Path.cwd()).resolve()
    target = _resolve_env_file(resolved_cwd, file_arg)
    rel_target = target.relative_to(resolved_cwd)
    resolved_app_name = app_name if app_name is not None else _infer_app_name(resolved_cwd)
    existed = target.is_file()

    if force or not existed:
        previous_missing = inspect_env_status(resolved_cwd, file_arg=file_arg).missing_keys
        rendered = render_env_example(resolved_app_name)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(rendered.encode("utf-8"))
        action: EnvAction = "created" if not existed else "overwritten"
        added = expected_env_keys() if not existed else previous_missing
        return EnvUpdateResult(action=action, file_path=rel_target, added_keys=added)

    try:
        raw_text = target.read_bytes().decode("utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise CLIError(f"Failed to read {rel_target.as_posix()!r}: {exc}") from exc

    newline = "\r\n" if "\r\n" in raw_text else "\n"
    lines = raw_text.splitlines()
    added_keys: list[str] = []

    for section in build_env_sections(resolved_app_name):
        present_map = _parse_env_keys("\n".join(lines))
        missing_entries = [entry for entry in section.entries if entry.key not in present_map]
        if not missing_entries:
            continue

        existing_indices = [
            present_map[entry.key] for entry in section.entries if entry.key in present_map
        ]
        if existing_indices:
            insert_at = max(existing_indices) + 1
            block: list[str] = []
            for entry in missing_entries:
                block.append("")
                block.extend(_render_entry_lines(entry))
                added_keys.append(entry.key)
            lines[insert_at:insert_at] = block
        else:
            while lines and not lines[-1].strip():
                lines.pop()
            if lines:
                lines.append("")
            lines.extend(_render_section_lines(section))
            added_keys.extend(entry.key for entry in missing_entries)

    if not added_keys:
        return EnvUpdateResult(action="up_to_date", file_path=rel_target, added_keys=())

    updated_text = newline.join(lines) + newline
    target.write_bytes(updated_text.encode("utf-8"))
    return EnvUpdateResult(
        action="updated",
        file_path=rel_target,
        added_keys=tuple(added_keys),
    )
