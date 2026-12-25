"""S3 storage backend coverage via moto (in-memory S3).

The largest remaining test blind spot (the whole backend had only stub-level
tests). Focus on failure branches: missing objects, chunk merge failures,
cleanup scoping, presign behavior. Exercises the real settings → S3FileStorage
config surface.
"""
import hashlib
import io
from types import SimpleNamespace

import pytest
from core.errors import StorageError
from core.storage import S3FileStorage, StoredFile

S3_SETTINGS = {
    "file_storage": "s3",
    "s3_bucket_name": "drill-bucket",
    "s3_access_key_id": "testing",
    "s3_secret_access_key": "testing",
    "s3_hostname": "minio.local",
    "s3_region_name": "us-east-1",
    "s3_endpoint_url": "",
    "jwt_secret": "drill" * 12,
    "s3_signature_version": "s3v4",
}


@pytest.fixture
async def s3_storage(monkeypatch):
    """Real in-process moto HTTP server (mock_aws cannot intercept aioboto3's
    aiohttp stack) + S3 config override + bucket creation."""
    monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")
    monkeypatch.setenv("no_proxy", "127.0.0.1,localhost")
    from core.settings import settings
    from moto.server import ThreadedMotoServer

    server = ThreadedMotoServer("127.0.0.1", 0)
    server.start()
    endpoint = f"http://127.0.0.1:{server._server.server_port}"
    original = dict(settings.user_config)
    settings.user_config = {**original, **S3_SETTINGS, "s3_endpoint_url": endpoint}
    try:
        session = __import__("aioboto3").Session(
            aws_access_key_id="testing", aws_secret_access_key="testing"
        )
        async with session.client("s3", endpoint_url=endpoint, region_name="us-east-1") as s3:
            await s3.create_bucket(Bucket="drill-bucket")
        yield S3FileStorage()
    finally:
        settings.user_config = original
        server.stop()


def _stored(key: str) -> StoredFile:
    return StoredFile(
        file_path=key.rsplit("/", 1)[0], uuid_file_name=key.rsplit("/", 1)[1]
    )


def _records(chunks: dict[int, bytes]) -> dict:
    return {
        i: SimpleNamespace(
            chunk_hash=hashlib.sha256(d).hexdigest(),
            file_size=sum(map(len, chunks.values())),
            chunk_size=len(chunks[0]),
        )
        for i, d in chunks.items()
    }


async def _seed_chunks(s3_storage, upload_id, save_path, chunks: dict[int, bytes]):
    for index, data in chunks.items():
        await s3_storage.save_chunk(upload_id, index, data, "ignored", save_path)


@pytest.mark.asyncio
class TestS3ObjectBasics:
    async def test_save_and_exists_roundtrip(self, s3_storage):
        await s3_storage.save_file(
            io.BytesIO(b"payload"), "share/data/f.bin", "application/octet-stream"
        )
        assert await s3_storage.file_exists("share/data/f.bin") is True
        assert await s3_storage.file_exists("share/data/missing.bin") is False

    async def test_delete_file_removes_object(self, s3_storage):
        await s3_storage.save_file(io.BytesIO(b"payload"), "share/data/f.bin")
        await s3_storage.delete_file(_stored("share/data/f.bin"))
        assert await s3_storage.file_exists("share/data/f.bin") is False

    async def test_presigned_upload_url_targets_bucket_and_key(self, s3_storage):
        url = await s3_storage.generate_presigned_upload_url("share/data/f.bin", 900, file_size=7)
        assert "content-length" in url
        assert "drill-bucket" in url
        assert "share/data/f.bin" in url  # key 必须出现在 URL（path 或签名参数）
        assert "X-Amz-Signature" in url
        s3_storage.signature_version = "s3v2"
        assert await s3_storage.generate_presigned_upload_url("source", file_size=7) is None
        await s3_storage.save_file(io.BytesIO(b"payload"), "share/data/v2.bin")
        assert await s3_storage.file_exists("share/data/v2.bin")

    async def test_get_file_url_proxy_uses_local_dispatch(self, s3_storage):
        """proxy 模式必须走本地 /share/download 分发（取件计数/前置 404 生效）。"""
        from core.settings import settings

        settings.user_config = {**settings.user_config, "s3_proxy": 1}
        proxied_storage = S3FileStorage()
        file_code = StoredFile(
            file_path="share/data", uuid_file_name="f.bin", code="abcd1"
        )
        proxied = await proxied_storage.get_file_url(file_code)
        assert proxied.startswith("/share/download?")

    async def test_get_file_url_direct_returns_presigned(self, s3_storage):
        file_code = StoredFile(
            file_path="share/data", uuid_file_name="f.bin", code="abcd1"
        )
        direct = await s3_storage.get_file_url(file_code)
        assert direct.startswith("http") and "drill-bucket" in direct
        assert "response-content-disposition=attachment" in direct
        assert "response-content-type=application%2Foctet-stream" in direct


@pytest.mark.asyncio
class TestS3GetFileResponse:
    async def test_missing_object_raises_404_upfront(self, s3_storage):
        """缺失对象必须前置 404，而不是签发 200 的坏流（与 local 后端语义对齐）。"""
        with pytest.raises(StorageError) as exc_info:
            await s3_storage.get_file_response(_stored("share/data/ghost.bin"))
        assert exc_info.value.status_code == 404

    async def test_existing_object_returns_download_with_length(self, s3_storage):
        await s3_storage.save_file(io.BytesIO(b"payload"), "share/data/f.bin")
        download = await s3_storage.get_file_response(_stored("share/data/f.bin"))
        assert download.headers["Content-Length"] == "7"
        assert download.headers["Content-Disposition"].startswith("attachment;")

    async def test_stream_factory_roundtrip_via_presigned_url(self, s3_storage):
        """流式生成器经 presigned URL 真实往返 moto 服务，内容一致。"""
        payload = b"stream-roundtrip-payload"
        await s3_storage.save_file(io.BytesIO(payload), "share/data/s.bin")
        download = await s3_storage.get_file_response(_stored("share/data/s.bin"))
        chunks = [chunk async for chunk in download.stream_factory()]
        assert b"".join(chunks) == payload


@pytest.mark.asyncio
class TestS3ChunkMerge:
    async def test_merge_success_roundtrip_then_cleanup(self, s3_storage):
        upload_id = "up01"
        save_path = "share/data/2026/01/01/up01/merged.bin"
        parts = {0: b"AAAA", 1: b"BB"}
        await _seed_chunks(s3_storage, upload_id, save_path, parts)
        _, file_hash = await s3_storage.merge_chunks(
            upload_id, 2, 4, save_path, _records(parts)
        )
        assert file_hash == hashlib.sha256(b"AAAABB").hexdigest()

        async with s3_storage._client() as s3:
            resp = await s3.get_object(Bucket="drill-bucket", Key=save_path)
            merged = await resp["Body"].read()
        assert merged == b"AAAABB"

        await s3_storage.clean_chunks(upload_id, save_path)
        assert (
            await s3_storage.file_exists(
                f"share/data/2026/01/01/up01/chunks/{upload_id}/0.part"
            )
            is False
        )

    async def test_merge_missing_chunk_aborts_and_raises(self, s3_storage):
        upload_id = "up02"
        save_path = "share/data/2026/01/01/up02/merged.bin"
        await _seed_chunks(s3_storage, upload_id, save_path, {1: b"BBBB"})  # 缺分片 0
        with pytest.raises(ValueError, match="分片0"):
            await s3_storage.merge_chunks(
                upload_id, 2, 4, save_path, _records({0: b"AAAA", 1: b"BBBB"})
            )
        # abort 后不得留下半成品对象
        assert await s3_storage.file_exists(save_path) is False

    async def test_merge_hash_mismatch_aborts_and_raises(self, s3_storage):
        upload_id = "up03"
        save_path = "share/data/2026/01/01/up03/merged.bin"
        await _seed_chunks(s3_storage, upload_id, save_path, {0: b"AAAA"})
        bad_records = {0: SimpleNamespace(chunk_hash="f" * 64)}  # 与实际不符
        with pytest.raises(ValueError, match="哈希不匹配"):
            await s3_storage.merge_chunks(upload_id, 1, 4, save_path, bad_records)
        assert await s3_storage.file_exists(save_path) is False

    async def test_clean_chunks_scoped_to_upload_only(self, s3_storage):
        # 注意 chunk 目录派生自 save_path 的父目录——两个 upload 必须各自 save_path
        save_a = "share/data/2026/01/01/upa/merged.bin"
        save_b = "share/data/2026/01/01/upb/merged.bin"
        await _seed_chunks(s3_storage, "upa", save_a, {0: b"AA"})
        await _seed_chunks(s3_storage, "upb", save_b, {0: b"BB"})
        await s3_storage.clean_chunks("upa", save_a)
        assert (
            await s3_storage.file_exists("share/data/2026/01/01/upa/chunks/upa/0.part")
            is False
        )
        assert (
            await s3_storage.file_exists("share/data/2026/01/01/upb/chunks/upb/0.part")
            is True
        )

    async def test_save_chunk_stores_declared_hash_metadata(self, s3_storage):
        await s3_storage.save_chunk("upm", 0, b"DATA", "cafe" * 16, "share/data/x/m.bin")
        async with s3_storage._client() as s3:
            head = await s3.head_object(
                Bucket="drill-bucket", Key="share/data/x/chunks/upm/0.part"
            )
        assert head["Metadata"]["chunk-hash"] == "cafe" * 16


async def test_direct_publish_validates_snapshot_and_retires_reusable_put(initialized_client, s3_storage):
    import asyncio
    from datetime import timedelta

    import aiohttp

    from apps.base.models import FileCodes, PresignUploadSession
    from apps.base.upload_sessions import retire_presign
    from core.utils import get_now
    from tests.test_integration_journey import _set_db_config

    for name, value in {**S3_SETTINGS, "s3_endpoint_url": s3_storage.endpoint_url}.items():
        await _set_db_config(name, value)
    client = initialized_client
    init = await client.post("/presign/upload/init", json={"file_name": "doc.txt", "file_size": 4})
    detail = init.json()["detail"]
    assert detail["mode"] == "direct"
    url = detail["upload_url"]
    upload_id = detail["upload_id"]
    confirm = f"/presign/upload/confirm/{upload_id}"
    async with aiohttp.ClientSession() as http:
        async with http.put(url, data=b"abcd") as put:
            assert put.status == 200
        results = await asyncio.gather(client.post(confirm), client.post(confirm))
        assert sorted(r.status_code for r in results) == [200, 404]
        record = await FileCodes.get()
        assert record.size == 4
        session = await PresignUploadSession.get(upload_id=upload_id)
        assert session.mode == "cleanup"
        assert await record.get_file_path() != session.save_path
        async with http.put(url, data=b"efgh") as put:
            assert put.status == 200
        session.expires_at = await get_now() - timedelta(seconds=1)
        await retire_presign(session, s3_storage)
        async with s3_storage._client() as s3:
            obj = await s3.get_object(Bucket=s3_storage.bucket_name, Key=await record.get_file_path())
            assert await obj["Body"].read() == b"abcd"
            assert obj["ContentDisposition"] == "attachment"
            assert not await PresignUploadSession.all().exists()
            assert not await s3_storage.file_exists(session.save_path)


@pytest.mark.parametrize("name,declared,status", [("doc.bin", 9, 400), ("doc.png", 4, 403)])
async def test_direct_rejects_inconsistent_objects(db, s3_storage, name, declared, status):
    from datetime import timedelta
    from fastapi import HTTPException
    from apps.base.models import FileCodes, PresignUploadSession
    from apps.base.services import FileUploadService
    from core.utils import get_now

    session = await PresignUploadSession.create(
        upload_id="invalid", file_name=name, file_size=declared, mode="direct",
        save_path=f"staging/{name}", expires_at=await get_now() + timedelta(minutes=10),
    )
    await s3_storage.save_file(io.BytesIO(b"data"), session.save_path)
    with pytest.raises((StorageError, HTTPException)) as error:
        await FileUploadService.confirm_direct_upload(session)
    assert error.value.status_code == status
    assert not await FileCodes.all().exists()
    async with s3_storage._client() as s3:
        result = await s3.list_objects_v2(Bucket=s3_storage.bucket_name, Prefix="staging/")
        assert result["KeyCount"] == 0
