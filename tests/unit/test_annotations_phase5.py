"""Phase 5 tests: multipart UploadedFile uploads, env-switchable storage, OpenAPI, AOT parity."""

from __future__ import annotations

import importlib
import importlib.util
import inspect
import io
import json
import subprocess
import sys
import tempfile
from collections.abc import AsyncIterator
from pathlib import Path
from types import SimpleNamespace
from typing import Annotated, BinaryIO, Protocol, cast

import httpx
import pytest
from pydantic import BaseModel

from shetabpy import (
    DELETE,
    GET,
    HEAD,
    POST,
    ConfigurationError,
    File,
    FilesystemStorageBackend,
    Form,
    HealthRegistry,
    HTTPException,
    Inject,
    InMemoryStorageBackend,
    RouteValidationError,
    S3StorageBackend,
    Shetab,
    ShetabConfig,
    StorageBackend,
    StorageConfig,
    StoredObject,
    UploadedFile,
    create_health_router,
    create_storage_backend,
)
from shetabpy.core.asgi import ASGIEvent
from shetabpy.core.compiler import (
    build_compiled_artifacts,
    build_di_graph,
    build_registry,
)
from shetabpy.http import parse_multipart_stream, sanitize_filename
from shetabpy.typescript.generator import render_typescript_definitions
from shetabpy.typescript.schemas import generate_openapi_schema


class _Readable(Protocol):
    def read(self, size: int = -1, /) -> bytes: ...


class _FakeS3Error(Exception):
    def __init__(self, code: str, status: int) -> None:
        super().__init__(code)
        self.response = {
            "Error": {"Code": code},
            "ResponseMetadata": {"HTTPStatusCode": status},
        }


class _FakeStreamingBody:
    def __init__(self, data: bytes) -> None:
        self._buf = io.BytesIO(data)
        self.closed = False

    def read(self, amt: int | None = None) -> bytes:
        return self._buf.read(-1 if amt is None else amt)

    def close(self) -> None:
        self.closed = True


class _FakeS3Client:
    """In-memory S3 client double matching boto3 S3 client methods used by S3StorageBackend."""

    def __init__(self) -> None:
        self.objects: dict[tuple[str, str], tuple[bytes, str]] = {}
        self.closed = False
        self.fail_head_bucket = False
        self.upload_fileobj_calls = 0

    def put_object(
        self,
        *,
        Bucket: str,
        Key: str,
        Body: bytes,
        ContentType: str,
    ) -> dict[str, object]:
        self.objects[(Bucket, Key)] = (bytes(Body), ContentType)
        return {"ETag": '"fake-etag-put"'}

    def upload_fileobj(
        self,
        Fileobj: object,
        Bucket: str,
        Key: str,
        ExtraArgs: dict[str, object] | None = None,
    ) -> None:
        self.upload_fileobj_calls += 1
        chunks: list[bytes] = []
        reader = cast("_Readable", Fileobj)
        while True:
            part = reader.read(4096)
            if not part:
                break
            chunks.append(part)
        ct = (
            str(ExtraArgs.get("ContentType", "application/octet-stream"))
            if ExtraArgs is not None
            else "application/octet-stream"
        )
        self.objects[(Bucket, Key)] = (b"".join(chunks), ct)

    def get_object(self, *, Bucket: str, Key: str) -> dict[str, object]:
        entry = self.objects.get((Bucket, Key))
        if entry is None:
            raise _FakeS3Error("NoSuchKey", 404)
        return {"Body": _FakeStreamingBody(entry[0]), "ContentType": entry[1]}

    def head_object(self, *, Bucket: str, Key: str) -> dict[str, object]:
        entry = self.objects.get((Bucket, Key))
        if entry is None:
            raise _FakeS3Error("404", 404)
        return {"ContentLength": len(entry[0]), "ContentType": entry[1]}

    def delete_object(self, *, Bucket: str, Key: str) -> dict[str, object]:
        self.objects.pop((Bucket, Key), None)
        return {}

    def head_bucket(self, *, Bucket: str) -> dict[str, object]:
        del Bucket
        if self.fail_head_bucket:
            raise RuntimeError("S3 unreachable")
        return {}

    def generate_presigned_url(
        self,
        ClientMethod: str,
        *,
        Params: dict[str, object],
        ExpiresIn: int,
    ) -> str:
        return (
            f"https://presigned.example.test/{ClientMethod}"
            f"?bucket={Params['Bucket']}&key={Params['Key']}&expires={ExpiresIn}"
        )

    def close(self) -> None:
        self.closed = True


class _UploadMetaForm(BaseModel):
    title: str
    folder: str = "general"


class _JsonPayload(BaseModel):
    name: str


def _custom_memory_storage_factory(cfg: StorageConfig) -> StorageBackend:
    return InMemoryStorageBackend(cfg)


def _chunked_receive(payload: bytes, *, chunk_size: int):
    offset = 0

    async def _receive() -> ASGIEvent:
        nonlocal offset
        if offset >= len(payload):
            return {"type": "http.request", "body": b"", "more_body": False}
        nxt = min(len(payload), offset + chunk_size)
        chunk = payload[offset:nxt]
        offset = nxt
        return {
            "type": "http.request",
            "body": chunk,
            "more_body": offset < len(payload),
        }

    return _receive


def _build_multipart_payload(
    boundary: str,
    parts: list[tuple[str, str | None, str | None, bytes]],
) -> bytes:
    out = bytearray()
    b_bytes = boundary.encode("latin-1")
    for name, filename, content_type, data in parts:
        out.extend(b"--" + b_bytes + b"\r\n")
        if filename is not None:
            out.extend(
                f'Content-Disposition: form-data; name="{name}"; filename="{filename}"\r\n'.encode()
            )
            if content_type is not None:
                out.extend(f"Content-Type: {content_type}\r\n".encode("latin-1"))
        else:
            out.extend(f'Content-Disposition: form-data; name="{name}"\r\n'.encode())
        out.extend(b"\r\n")
        out.extend(data)
        out.extend(b"\r\n")
    out.extend(b"--" + b_bytes + b"--\r\n")
    return bytes(out)


# ---------------------------------------------------------------------------
# 1. Storage Backends & Env-Only Factory Switching
# ---------------------------------------------------------------------------


async def test_filesystem_storage_backend_crud_streaming_and_traversal_guards(
    tmp_path: Path,
) -> None:
    root = tmp_path / "uploads"
    cfg = StorageConfig(
        backend="filesystem",
        dir=str(root),
        key_prefix="tenant-a",
        public_base_url="https://cdn.example.com/media/",
    )
    backend = FilesystemStorageBackend(cfg)
    assert not root.exists()

    await backend.startup()
    assert root.exists()
    assert await backend.ping() is True

    # Bytes put
    obj1 = await backend.put("avatars/pic.png", b"PNGDATA", content_type="image/png")
    assert obj1.key == "tenant-a/avatars/pic.png"
    assert obj1.size == 7
    assert obj1.content_type == "image/png"
    assert obj1.etag is not None
    assert obj1.url == "https://cdn.example.com/media/tenant-a/avatars/pic.png"
    assert await backend.exists("avatars/pic.png") is True
    assert await backend.get("avatars/pic.png") == b"PNGDATA"
    assert await backend.url("avatars/pic.png") == obj1.url

    # Streaming async iterable put + chunked stream read
    async def _gen() -> AsyncIterator[bytes]:
        yield b"chunk1-"
        yield b"chunk2-"
        yield b"chunk3"

    obj2 = await backend.put("docs/readme.txt", _gen(), content_type="text/plain")
    assert obj2.size == len(b"chunk1-chunk2-chunk3")
    collected = [chunk async for chunk in backend.stream("docs/readme.txt", chunk_size=5)]
    assert b"".join(collected) == b"chunk1-chunk2-chunk3"

    # ReadableBinaryStream put
    obj3 = await backend.put("bin/raw.bin", io.BytesIO(b"streamed-bytes"))
    assert obj3.size == len(b"streamed-bytes")
    assert await backend.get("bin/raw.bin") == b"streamed-bytes"

    # Delete
    assert await backend.delete("avatars/pic.png") is True
    assert await backend.delete("avatars/pic.png") is False
    assert await backend.exists("avatars/pic.png") is False
    assert await backend.get("avatars/pic.png") is None

    # Path traversal & invalid key rejection
    for bad_key in ("../escape.txt", "/abs/path.txt", "a/../../b", "a\\b.txt", "C:drive.txt", ""):
        with pytest.raises(ValueError):
            await backend.put(bad_key, b"x")
        with pytest.raises(ValueError):
            await backend.get(bad_key)

    await backend.shutdown()


async def test_inmemory_storage_backend_isolation_and_crud() -> None:
    store_a = InMemoryStorageBackend(
        StorageConfig(backend="memory", public_base_url="https://files.test")
    )
    store_b = InMemoryStorageBackend(StorageConfig(backend="memory"))

    obj = await store_a.put("reports/q1.csv", b"a,b\n1,2\n", content_type="text/csv")
    assert obj.url == "https://files.test/reports/q1.csv"
    assert await store_a.exists("reports/q1.csv") is True
    assert await store_b.exists("reports/q1.csv") is False

    chunks = [c async for c in store_a.stream("reports/q1.csv", chunk_size=3)]
    assert b"".join(chunks) == b"a,b\n1,2\n"
    assert await store_a.delete("reports/q1.csv") is True
    assert await store_a.get("reports/q1.csv") is None

    with pytest.raises(FileNotFoundError):
        async for _ in store_a.stream("reports/q1.csv"):
            pass


async def test_s3_storage_backend_aws_r2_presigned_and_missing_extra(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 1. Missing bucket raises ConfigurationError
    no_bucket = S3StorageBackend(StorageConfig(backend="s3", bucket=None))
    with pytest.raises(ConfigurationError, match="SHETAB_STORAGE_BUCKET"):
        await no_bucket.put("a.txt", b"hi")

    # 2. Missing boto3 extra raises clear ConfigurationError
    real_import = importlib.import_module

    def _missing_boto3(name: str, package: str | None = None) -> object:
        if name == "boto3" or name.startswith("botocore"):
            raise ImportError("No module named 'boto3'")
        return real_import(name, package)

    monkeypatch.setattr(importlib, "import_module", _missing_boto3)
    s3_uninstalled = S3StorageBackend(StorageConfig(backend="s3", bucket="my-bucket"))
    with pytest.raises(ConfigurationError, match=r"shetabpy\[s3\]"):
        await s3_uninstalled.startup()

    # 3. Cloudflare R2 / MinIO client configuration forwarding (mocked boto3 + botocore.config)
    captured_client_kwargs: dict[str, object] = {}

    def _fake_boto3_client(service: str, **kwargs: object) -> _FakeS3Client:
        assert service == "s3"
        captured_client_kwargs.update(kwargs)
        return _FakeS3Client()

    def _fake_botocore_config_fn(**kw: object) -> dict[str, object]:
        return {"botocore_config": kw}

    fake_boto3 = SimpleNamespace(client=_fake_boto3_client)
    fake_botocore_cfg = SimpleNamespace(Config=_fake_botocore_config_fn)

    def _mocked_import(name: str, package: str | None = None) -> object:
        if name == "boto3":
            return fake_boto3
        if name == "botocore.config":
            return fake_botocore_cfg
        return real_import(name, package)

    monkeypatch.setattr(importlib, "import_module", _mocked_import)
    r2_cfg = StorageConfig(
        backend="s3",
        bucket="r2-bucket",
        endpoint_url="https://acc.r2.cloudflarestorage.com",
        region="auto",
        access_key_id="key-123",
        secret_access_key="secret-xyz",  # type: ignore[arg-type]
        force_path_style=True,
    )
    r2_backend = S3StorageBackend(r2_cfg)
    await r2_backend.startup()
    assert captured_client_kwargs["endpoint_url"] == "https://acc.r2.cloudflarestorage.com"
    assert captured_client_kwargs["region_name"] == "auto"
    assert captured_client_kwargs["aws_access_key_id"] == "key-123"
    assert captured_client_kwargs["aws_secret_access_key"] == "secret-xyz"
    assert captured_client_kwargs["config"] == {
        "botocore_config": {"s3": {"addressing_style": "path"}}
    }

    # IRSA / Kubernetes mode omits static access keys when unset
    captured_client_kwargs.clear()
    irsa_backend = S3StorageBackend(StorageConfig(backend="s3", bucket="eks-bucket"))
    await irsa_backend.startup()
    assert "aws_access_key_id" not in captured_client_kwargs
    assert "aws_secret_access_key" not in captured_client_kwargs

    # 4. End-to-end CRUD, streaming upload_fileobj, presigned URL, ping, shutdown
    fake_client = _FakeS3Client()
    s3 = S3StorageBackend(
        StorageConfig(
            backend="s3",
            bucket="prod-assets",
            key_prefix="tenants",
            public_base_url="https://cdn.r2.dev",
        ),
        client=fake_client,
    )
    assert await s3.ping() is True
    fake_client.fail_head_bucket = True
    assert await s3.ping() is False
    fake_client.fail_head_bucket = False

    obj = await s3.put("photos/cat.jpg", b"cat-bytes", content_type="image/jpeg")
    assert obj.key == "tenants/photos/cat.jpg"
    assert obj.url == "https://cdn.r2.dev/tenants/photos/cat.jpg"
    assert await s3.exists("photos/cat.jpg") is True
    assert await s3.get("photos/cat.jpg") == b"cat-bytes"

    # Streamed SpooledTemporaryFile uses upload_fileobj instead of put_object
    with tempfile.SpooledTemporaryFile(max_size=64, mode="w+b") as spooled:
        spooled.write(b"large-binary-stream-" * 10)
        spooled.seek(0)
        streamed_obj = await s3.put(
            "big/archive.bin",
            cast("BinaryIO", spooled),
            content_type="application/octet-stream",
        )
    assert fake_client.upload_fileobj_calls == 1
    assert streamed_obj.size == len(b"large-binary-stream-" * 10)
    downloaded = [chunk async for chunk in s3.stream("big/archive.bin", chunk_size=16)]
    assert b"".join(downloaded) == b"large-binary-stream-" * 10

    # Presigned URL when expires_in is requested
    presigned = await s3.url("photos/cat.jpg", expires_in=900)
    assert presigned is not None
    assert "expires=900" in presigned
    assert await s3.url("photos/cat.jpg") == "https://cdn.r2.dev/tenants/photos/cat.jpg"

    assert await s3.delete("photos/cat.jpg") is True
    assert await s3.delete("photos/cat.jpg") is False
    await s3.shutdown()
    assert fake_client.closed is True


def test_storage_env_switching_and_factory(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("SHETAB_STORAGE_BACKEND", "filesystem")
    monkeypatch.setenv("SHETAB_STORAGE_DIR", str(tmp_path / "env-uploads"))
    fs_backend = create_storage_backend()
    assert isinstance(fs_backend, FilesystemStorageBackend)

    monkeypatch.setenv("SHETAB_STORAGE_BACKEND", "memory")
    mem_backend = create_storage_backend()
    assert isinstance(mem_backend, InMemoryStorageBackend)

    monkeypatch.setenv("SHETAB_STORAGE_BACKEND", "s3")
    monkeypatch.setenv("SHETAB_STORAGE_BUCKET", "env-bucket")
    s3_backend = create_storage_backend()
    assert isinstance(s3_backend, S3StorageBackend)

    assert callable(_custom_memory_storage_factory)
    custom_spec = f"{__name__}:_custom_memory_storage_factory"
    monkeypatch.setenv("SHETAB_STORAGE_BACKEND", custom_spec)
    custom_backend = create_storage_backend()
    assert isinstance(custom_backend, InMemoryStorageBackend)

    with pytest.raises(ConfigurationError, match="Unknown storage backend"):
        create_storage_backend(StorageConfig(backend="invalid-backend"))


async def test_storage_di_injection_lifecycle_and_readyz_health(tmp_path: Path) -> None:
    upload_dir = tmp_path / "app-uploads"

    @POST("/save-direct")
    async def save_direct(
        file: UploadedFile,
        storage: Inject[StorageBackend],
        cfg: Inject[StorageConfig],
    ) -> dict[str, object]:
        stored: StoredObject = await file.save(storage, prefix="docs")
        return {"key": stored.key, "size": stored.size, "backend": cfg.backend}

    app = Shetab(
        routes=[save_direct],
        storage=StorageConfig(backend="filesystem", dir=str(upload_dir)),
        auto_discover=False,
    )
    health = HealthRegistry()
    health.add_check("storage", app.storage_backend.ping)
    app.include_router(create_health_router(health))

    async with app:
        assert upload_dir.is_dir()
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            ready = await client.get("/readyz")
            assert ready.status_code == 200
            assert ready.json()["checks"]["storage"] is True

            resp = await client.post(
                "/save-direct",
                files={"file": ("../../evil name.txt", b"hello storage", "text/plain")},
            )
            assert resp.status_code == 200
            body = resp.json()
            assert body["backend"] == "filesystem"
            assert body["size"] == len(b"hello storage")
            assert ".." not in str(body["key"])
            assert str(body["key"]).startswith("docs/")
            assert await app.storage_backend.get(str(body["key"])) == b"hello storage"


# ---------------------------------------------------------------------------
# 2. Raw ASGI Multipart Parser, Spooling, Cleanup & Filename Sanitization
# ---------------------------------------------------------------------------


def test_sanitize_filename_prevents_traversal_and_control_chars() -> None:
    assert sanitize_filename("../../etc/passwd") == "passwd"
    assert sanitize_filename("C:\\Users\\evil\\..\\photo final.png") == "photo_final.png"
    assert sanitize_filename("...\x00\r\n") == "upload"
    assert sanitize_filename(None) == "upload"
    long_name = ("a" * 240) + ".pdf"
    sanitized = sanitize_filename(long_name)
    assert len(sanitized) <= 200
    assert sanitized.endswith(".pdf")


async def test_parse_multipart_stream_chunked_1byte_and_errors() -> None:
    boundary = "ShetabBoundary123"
    payload = _build_multipart_payload(
        boundary,
        [
            ("note", None, None, b"hello"),
            ("doc", "a.txt", "text/plain", b"0123456789ABCDEF"),
        ],
    )
    # 3-byte chunks split boundaries and headers across ASGI receive events
    parsed = await parse_multipart_stream(
        f"multipart/form-data; boundary={boundary}",
        _chunked_receive(payload, chunk_size=3),
        max_body_bytes=4096,
        spool_threshold=4,
    )
    try:
        assert parsed.field_map() == {"note": "hello"}
        uploaded = parsed.files["doc"][0]
        assert uploaded.filename == "a.txt"
        assert uploaded.content_type == "text/plain"
        assert uploaded.size == 16
        assert uploaded.rolled_to_disk is True
        assert await uploaded.read() == b"0123456789ABCDEF"
        chunks = [c async for c in uploaded.chunks(chunk_size=6)]
        assert b"".join(chunks) == b"0123456789ABCDEF"
    finally:
        await parsed.close()
    assert uploaded.closed is True

    # Malformed / missing boundary -> 400
    with pytest.raises(HTTPException) as bad_ct:
        await parse_multipart_stream("application/json", _chunked_receive(b"{}", chunk_size=10))
    assert bad_ct.value.status_code == 415

    with pytest.raises(HTTPException) as missing_b:
        await parse_multipart_stream("multipart/form-data", _chunked_receive(b"", chunk_size=10))
    assert missing_b.value.status_code == 400

    # Truncated stream -> 400
    with pytest.raises(HTTPException) as trunc_exc:
        await parse_multipart_stream(
            f"multipart/form-data; boundary={boundary}",
            _chunked_receive(b"--" + boundary.encode() + b"\r\n", chunk_size=64),
        )
    assert trunc_exc.value.status_code == 400

    # Too many parts -> 400
    with pytest.raises(HTTPException) as parts_exc:
        await parse_multipart_stream(
            f"multipart/form-data; boundary={boundary}",
            _chunked_receive(payload, chunk_size=64),
            max_parts=1,
        )
    assert parts_exc.value.status_code == 400

    # Oversized payload -> 413
    with pytest.raises(HTTPException) as size_exc:
        await parse_multipart_stream(
            f"multipart/form-data; boundary={boundary}",
            _chunked_receive(payload, chunk_size=16),
            max_body_bytes=32,
        )
    assert size_exc.value.status_code == 413


# ---------------------------------------------------------------------------
# 3. Route Binding, Validation, Mixed Forms & Temp-File Cleanup
# ---------------------------------------------------------------------------


async def test_route_file_binding_single_multi_optional_mixed_and_constraints(
    tmp_path: Path,
) -> None:
    captured_files: list[UploadedFile] = []

    @POST("/single")
    async def upload_single(
        avatar: Annotated[
            UploadedFile,
            File(alias="file", max_bytes=32, allowed_types=("image/*", "text/plain")),
        ],
        storage: Inject[StorageBackend],
    ) -> dict[str, object]:
        captured_files.append(avatar)
        stored = await avatar.save(storage, key="avatars/user1.txt")
        return {"filename": avatar.filename, "size": stored.size, "key": stored.key}

    @POST("/multi")
    async def upload_multi(
        files: list[UploadedFile],
        meta: Annotated[_UploadMetaForm, Form()],
        count: Annotated[int, Form(alias="item_count")] = 1,
    ) -> dict[str, object]:
        captured_files.extend(files)
        contents = [{"name": f.filename, "text": (await f.read()).decode("utf-8")} for f in files]
        return {
            "title": meta.title,
            "folder": meta.folder,
            "count": count,
            "files": contents,
        }

    @POST("/optional")
    async def upload_optional(
        attachment: UploadedFile | None = None,
        note: Annotated[str, Form()] = "none",
    ) -> dict[str, object]:
        if attachment is not None:
            captured_files.append(attachment)
        return {
            "has_file": attachment is not None,
            "note": note,
        }

    @POST("/boom")
    async def upload_boom(file: UploadedFile) -> dict[str, str]:
        captured_files.append(file)
        raise RuntimeError("simulated handler crash")

    app = Shetab(
        config=ShetabConfig(max_request_body_bytes=2048),
        routes=[upload_single, upload_multi, upload_optional, upload_boom],
        storage=StorageConfig(backend="filesystem", dir=str(tmp_path / "uploads")),
        auto_discover=False,
    )

    async with app:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            # Single file success
            res1 = await client.post(
                "/single",
                files={"file": ("hello.txt", b"small-content", "text/plain")},
            )
            assert res1.status_code == 200
            assert res1.json() == {
                "filename": "hello.txt",
                "size": 13,
                "key": "avatars/user1.txt",
            }
            assert captured_files[-1].closed is True

            # Wildcard image/* allowed
            res_img = await client.post(
                "/single",
                files={"file": ("pic.webp", b"webpbytes", "image/webp")},
            )
            assert res_img.status_code == 200
            assert captured_files[-1].closed is True

            # File max_bytes constraint -> 422
            res_big_file = await client.post(
                "/single",
                files={"file": ("big.txt", b"x" * 64, "text/plain")},
            )
            assert res_big_file.status_code == 422

            # Disallowed MIME type -> 422
            res_bad_type = await client.post(
                "/single",
                files={"file": ("bad.exe", b"mz", "application/x-msdownload")},
            )
            assert res_bad_type.status_code == 422

            # Request exceeding ShetabConfig.max_request_body_bytes -> 413
            res_413 = await client.post(
                "/single",
                files={"file": ("huge.txt", b"z" * 4096, "text/plain")},
            )
            assert res_413.status_code == 413

            # Multi-file + BaseModel Form + scalar Form(alias=...)
            res_multi = await client.post(
                "/multi",
                data={"title": "Q4", "folder": "finance", "item_count": "3"},
                files=[
                    ("files", ("one.txt", b"first", "text/plain")),
                    ("files", ("two.txt", b"second", "text/plain")),
                ],
            )
            assert res_multi.status_code == 200
            assert res_multi.json() == {
                "title": "Q4",
                "folder": "finance",
                "count": 3,
                "files": [
                    {"name": "one.txt", "text": "first"},
                    {"name": "two.txt", "text": "second"},
                ],
            }
            assert all(f.closed for f in captured_files)

            # Optional file omitted (multipart with text field only)
            res_opt = await client.post("/optional", data={"note": "just text"})
            assert res_opt.status_code == 200
            assert res_opt.json() == {"has_file": False, "note": "just text"}

            # Handler exception still closes UploadedFile
            res_boom = await client.post(
                "/boom",
                files={"file": ("crash.txt", b"abc", "text/plain")},
            )
            assert res_boom.status_code == 500
            assert captured_files[-1].closed is True


async def test_spooled_temp_file_deleted_on_handler_exception(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rolled_files: list[tempfile.SpooledTemporaryFile[bytes]] = []
    created_temp_names: list[Path] = []
    orig_spooled = tempfile.SpooledTemporaryFile

    def _tracking_spooled(*args: object, **kwargs: object) -> tempfile.SpooledTemporaryFile[bytes]:
        spooled = orig_spooled(
            max_size=8,
            mode="w+b",
            dir=str(tmp_path),
        )  # force disk rollover for >8 bytes
        orig_rollover = spooled.rollover

        def _tracked_rollover() -> None:
            orig_rollover()
            rolled_files.append(spooled)
            name = getattr(spooled, "name", None)
            if isinstance(name, str):
                created_temp_names.append(Path(name))

        monkeypatch.setattr(spooled, "rollover", _tracked_rollover)
        del args, kwargs
        return spooled

    import shetabpy.http.multipart as mp_mod

    monkeypatch.setattr(mp_mod.tempfile, "SpooledTemporaryFile", _tracking_spooled)

    @POST("/crash")
    async def crash_upload(file: UploadedFile) -> dict[str, str]:
        assert file.size > 8
        raise RuntimeError("boom after rollover")

    app = Shetab(
        routes=[crash_upload],
        storage=StorageConfig(backend="memory"),
        auto_discover=False,
    )
    async with app:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            resp = await client.post(
                "/crash",
                files={"file": ("rolled.bin", b"0123456789ABCDEF", "application/octet-stream")},
            )
            assert resp.status_code == 500

    assert len(rolled_files) == 1
    assert rolled_files[0].closed is True
    assert list(tmp_path.iterdir()) == []  # noqa: ASYNC240
    for temp_path in created_temp_names:
        assert not temp_path.exists()


def test_compile_time_validation_rejects_invalid_upload_routes() -> None:
    @GET("/bad-get")
    async def bad_get(file: UploadedFile) -> dict[str, str]:
        del file
        return {}

    @HEAD("/bad-head")
    async def bad_head(file: UploadedFile) -> None:
        del file

    @DELETE("/bad-del")
    async def bad_del(file: UploadedFile) -> None:
        del file

    for bad_fn in (bad_get, bad_head, bad_del):
        with pytest.raises(RouteValidationError, match="UploadedFile"):
            build_registry(functions=[bad_fn])

    @POST("/mix-body-then-file")
    async def mix_1(body: _JsonPayload, file: UploadedFile) -> dict[str, str]:
        del body, file
        return {}

    @POST("/mix-file-then-body")
    async def mix_2(file: UploadedFile, body: _JsonPayload) -> dict[str, str]:
        del body, file
        return {}

    with pytest.raises(RouteValidationError, match="JSON"):
        build_registry(functions=[mix_1])
    with pytest.raises(RouteValidationError, match="multiple request body/form/file"):
        build_registry(functions=[mix_2])

    @POST("/bad-marker-type")
    async def bad_marker(bad: Annotated[str, File()]) -> dict[str, str]:
        del bad
        return {}

    with pytest.raises(RouteValidationError, match="must be UploadedFile"):
        build_registry(functions=[bad_marker])


# ---------------------------------------------------------------------------
# 4. OpenAPI 3.1 & TypeScript Contracts
# ---------------------------------------------------------------------------


def test_openapi_and_typescript_emit_multipart_schemas() -> None:
    @POST("/upload-doc")
    async def upload_doc(
        file: UploadedFile,
        attachments: list[UploadedFile],
        meta: Annotated[_UploadMetaForm, Form()],
        tag: Annotated[str, Form()] = "default",
    ) -> dict[str, str]:
        del file, attachments, meta, tag
        return {}

    registry = build_registry(functions=[upload_doc])
    openapi = generate_openapi_schema(registry)
    paths = cast("dict[str, dict[str, object]]", openapi["paths"])
    op = cast("dict[str, object]", paths["/upload-doc"]["post"])
    req_body = cast("dict[str, object]", op["requestBody"])
    assert req_body["required"] is True
    content = cast("dict[str, dict[str, object]]", req_body["content"])
    assert "multipart/form-data" in content
    schema = cast("dict[str, object]", content["multipart/form-data"]["schema"])
    props = cast("dict[str, object]", schema["properties"])
    assert props["file"] == {"type": "string", "format": "binary"}
    assert props["attachments"] == {
        "type": "array",
        "items": {"type": "string", "format": "binary"},
    }
    assert "title" in props
    assert "folder" in props
    assert "tag" in props
    assert set(cast("list[str]", schema["required"])) == {"file", "attachments", "title"}

    ts_defs = render_typescript_definitions(registry)
    assert "body: FormData;" in ts_defs


# ---------------------------------------------------------------------------
# 5. Core Python-Only App Never Imports boto3
# ---------------------------------------------------------------------------


def test_core_upload_app_never_imports_boto3(tmp_path: Path) -> None:
    script = f"""
import asyncio
import sys
import httpx
from shetabpy import Inject, POST, Shetab, StorageBackend, StorageConfig, UploadedFile

@POST("/up")
async def up(file: UploadedFile, storage: Inject[StorageBackend]) -> dict[str, int]:
    obj = await file.save(storage, key="item.bin")
    return {{"size": obj.size}}

app = Shetab(
    routes=[up],
    storage=StorageConfig(backend="filesystem", dir={str(tmp_path / "u")!r}),
    auto_discover=False,
)

async def main() -> None:
    async with app:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            resp = await client.post(
                "/up",
                files={{"file": ("a.bin", b"1234", "application/octet-stream")}},
            )
            assert resp.status_code == 200
            assert resp.json() == {{"size": 4}}

asyncio.run(main())
assert "boto3" not in sys.modules
assert "botocore" not in sys.modules
"""
    proc = subprocess.run(
        [sys.executable, "-c", script],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr


# ---------------------------------------------------------------------------
# 6. AOT .shetab/compiled_app.py Parity
# ---------------------------------------------------------------------------


async def test_aot_compiled_app_multipart_and_storage_parity(tmp_path: Path) -> None:
    module_name = "aot_phase5_sample_mod"
    sample_file = tmp_path / f"{module_name}.py"
    sample_file.write_text(
        """
from typing import Annotated
from pydantic import BaseModel
from shetabpy import File, Form, Inject, POST, StorageBackend, UploadedFile

class UploadDetails(BaseModel):
    label: str

LAST_UPLOADED: list[UploadedFile] = []

@POST("/aot/upload")
async def aot_upload(
    file: Annotated[UploadedFile, File(max_bytes=64, allowed_types=("text/plain",))],
    details: Annotated[UploadDetails, Form()],
    storage: Inject[StorageBackend],
    gallery: list[UploadedFile] | None = None,
    version: Annotated[int, Form()] = 1,
) -> dict[str, object]:
    LAST_UPLOADED.append(file)
    if gallery:
        LAST_UPLOADED.extend(gallery)
    saved = await file.save(storage, prefix="aot")
    return {
        "key": saved.key,
        "size": saved.size,
        "label": details.label,
        "version": version,
        "gallery_count": len(gallery) if gallery else 0,
    }

@POST("/aot/fail")
async def aot_fail(file: UploadedFile) -> dict[str, str]:
    LAST_UPLOADED.append(file)
    raise RuntimeError("aot crash")
""",
        encoding="utf-8",
    )

    sys.path.insert(0, str(tmp_path))
    try:
        mod = importlib.import_module(module_name)
        registry = build_registry(scan=[module_name])
        di_graph = build_di_graph(registry, scan=[module_name])
        out_dir = tmp_path / ".shetab"
        artifacts = build_compiled_artifacts(
            registry,
            output_dir=out_dir,
            di_graph=di_graph,
            max_body_bytes=2048,
        )

        openapi_doc = json.loads(artifacts.openapi_path.read_text(encoding="utf-8"))
        assert (
            "multipart/form-data"
            in (openapi_doc["paths"]["/aot/upload"]["post"]["requestBody"]["content"])
        )
        manifest_doc = json.loads(artifacts.manifest_path.read_text(encoding="utf-8"))
        upload_entry = next(r for r in manifest_doc["routes"] if r["path"] == "/aot/upload")
        assert upload_entry["has_multipart"] is True
        assert upload_entry["file_params"] == ["file", "gallery"]

        spec = importlib.util.spec_from_file_location(
            "compiled_phase5_aot",
            artifacts.compiled_app_path,
        )
        assert spec is not None and spec.loader is not None
        compiled_mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(compiled_mod)

        storage_dir = tmp_path / "aot-storage"
        compiled_app: Shetab = compiled_mod.create_compiled_app(
            ShetabConfig(max_request_body_bytes=2048),
            storage_config=StorageConfig(backend="filesystem", dir=str(storage_dir)),
        )

        async with compiled_app:
            transport = httpx.ASGITransport(app=compiled_app)
            async with httpx.AsyncClient(
                transport=transport,
                base_url="http://testserver",
            ) as client:
                # Valid upload with mixed Form + scalar Form + multi-file
                ok_resp = await client.post(
                    "/aot/upload",
                    data={"label": "invoice", "version": "2"},
                    files=[
                        ("file", ("inv.txt", b"invoice-body", "text/plain")),
                        ("gallery", ("g1.txt", b"1", "text/plain")),
                        ("gallery", ("g2.txt", b"2", "text/plain")),
                    ],
                )
                assert ok_resp.status_code == 200
                payload = ok_resp.json()
                assert payload["label"] == "invoice"
                assert payload["version"] == 2
                assert payload["gallery_count"] == 2
                assert payload["size"] == len(b"invoice-body")
                assert (
                    await compiled_app.storage_backend.get(str(payload["key"])) == b"invoice-body"
                )

                # Constraint violation -> 422
                bad_type = await client.post(
                    "/aot/upload",
                    data={"label": "x"},
                    files={"file": ("x.bin", b"abc", "application/octet-stream")},
                )
                assert bad_type.status_code == 422

                # Oversized body -> 413
                too_big = await client.post(
                    "/aot/upload",
                    data={"label": "x"},
                    files={"file": ("big.txt", b"z" * 4096, "text/plain")},
                )
                assert too_big.status_code == 413

                # Handler exception still closes UploadedFile
                crash_resp = await client.post(
                    "/aot/fail",
                    files={"file": ("boom.txt", b"data", "text/plain")},
                )
                assert crash_resp.status_code == 500

        tracked = mod.LAST_UPLOADED
        assert len(tracked) >= 4
        assert all(item.closed for item in tracked)
        assert inspect.iscoroutinefunction(compiled_app.storage_backend.put)
    finally:
        sys.path.remove(str(tmp_path))
        sys.modules.pop(module_name, None)
        sys.modules.pop("compiled_phase5_aot", None)
