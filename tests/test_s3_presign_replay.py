"""Security regression: signed PUT URL must not overwrite a confirmed file."""
import httpx
import pytest
from datetime import datetime, timedelta, timezone
from apps.base.models import PresignUploadSession, FileCodes
from apps.base.services import FileUploadService
from core.settings import settings
from tests.test_s3_storage_moto import s3_storage as s3_storage
from core.utils import get_now
from core.storage.s3 import S3FileStorage


@pytest.mark.asyncio
async def test_presigned_put_replay_after_confirmation(initialized_client, s3_storage):
    client = initialized_client
    settings.user_config = {**settings.user_config, "upload_size": 1024}
    original = b"AAAAAAA"
    replacement = b"BBBBBBB"  # same byte length; signed content-length does not help
    response = await client.post(
        "/presign/upload/init",
        json={"file_name": "replay.bin", "file_size": len(original),
              "expire_value": 1, "expire_style": "day"},
    )
    assert response.status_code == 200, response.text
    detail = response.json()["detail"]
    assert detail["mode"] == "direct"
    upload_id = detail["upload_id"]
    session = await PresignUploadSession.get(upload_id=upload_id)
    staged_key = FileUploadService.presign_staging_path(upload_id)
    assert staged_key != session.save_path
    async with httpx.AsyncClient() as http:
        first = await http.put(detail["upload_url"], content=original)
        assert first.status_code in (200, 201, 204), first.text
        confirm = await client.post(f"/presign/upload/confirm/{upload_id}")
        assert confirm.status_code == 200, confirm.text
        replay = await http.put(detail["upload_url"], content=replacement)
    assert replay.status_code in (200, 201, 204, 403, 404), replay.text
    record = await FileCodes.get()
    final_key = record.file_path + "/" + record.uuid_file_name
    async with s3_storage._client() as s3:
        obj = await s3.get_object(Bucket=s3_storage.bucket_name, Key=final_key)
        stored = await obj["Body"].read()
    print(f"replay HTTP: {replay.status_code}; confirmed bytes: {stored!r}")
    assert stored == original
    records = await FileCodes.all()
    assert len(records) == 1 and records[0].size == len(original)


@pytest.mark.asyncio
async def test_recreated_staging_is_cleaned_after_url_expiry(initialized_client, s3_storage, monkeypatch):
    from apps.base import tasks

    init = await initialized_client.post(
        "/presign/upload/init",
        json={"file_name": "replay.bin", "file_size": 7,
              "expire_value": 1, "expire_style": "day"},
    )
    detail = init.json()["detail"]
    upload_id = detail["upload_id"]
    async with httpx.AsyncClient() as http:
        assert (await http.put(detail["upload_url"], content=b"payload")).status_code == 200
        assert (await initialized_client.post(f"/presign/upload/confirm/{upload_id}")).status_code == 200
        assert (await http.put(detail["upload_url"], content=b"payload")).status_code == 200
    row = await PresignUploadSession.get(upload_id=upload_id)
    record = await FileCodes.get()
    final_key = record.file_path + "/" + record.uuid_file_name
    await PresignUploadSession.filter(id=row.id).update(expires_at=await get_now() - timedelta(hours=2))

    async def no_refresh():
        pass

    monkeypatch.setattr(tasks, "refresh_settings", no_refresh)
    await tasks.clean_expired_presign_sessions_once()
    assert not await s3_storage.file_exists(FileUploadService.presign_staging_path(upload_id))
    assert await s3_storage.file_exists(final_key)
    assert not await PresignUploadSession.filter(id=row.id).exists()


@pytest.mark.asyncio
async def test_cancel_deletes_staging_not_final(initialized_client, s3_storage):
    client = initialized_client
    init = await client.post(
        "/presign/upload/init",
        json={"file_name": "cancel.bin", "file_size": 7,
              "expire_value": 1, "expire_style": "day"},
    )
    assert init.status_code == 200, init.text
    detail = init.json()["detail"]
    upload_id = detail["upload_id"]
    session = await PresignUploadSession.get(upload_id=upload_id)
    async with httpx.AsyncClient() as http:
        response = await http.put(detail["upload_url"], content=b"payload")
    assert response.status_code in (200, 201, 204)
    assert not await s3_storage.file_exists(session.save_path)
    cancelled = await client.delete(f"/presign/upload/{upload_id}")
    assert cancelled.status_code == 200, cancelled.text
    assert not await s3_storage.file_exists(FileUploadService.presign_staging_path(upload_id))
    assert not await s3_storage.file_exists(session.save_path)


@pytest.mark.asyncio
async def test_cancelled_legacy_session_retries_cleanup(initialized_client, s3_storage, monkeypatch):
    from apps.base import tasks

    init = await initialized_client.post(
        "/presign/upload/init",
        json={"file_name": "legacy.bin", "file_size": 7,
              "expire_value": 1, "expire_style": "day"},
    )
    upload_id = init.json()["detail"]["upload_id"]
    row = await PresignUploadSession.get(upload_id=upload_id)
    async with s3_storage._client() as s3:
        await s3.put_object(Bucket=s3_storage.bucket_name, Key=row.save_path, Body=b"payload")
    assert (await initialized_client.delete(f"/presign/upload/{upload_id}")).status_code == 200
    await PresignUploadSession.filter(id=row.id).update(expires_at=await get_now() - timedelta(hours=2))

    async def no_refresh():
        pass

    original = S3FileStorage.delete_file
    async def fail_delete(*args, **kwargs):
        raise OSError("temporary storage failure")

    monkeypatch.setattr(tasks, "refresh_settings", no_refresh)
    monkeypatch.setattr(S3FileStorage, "delete_file", fail_delete)
    await tasks.clean_expired_presign_sessions_once()
    assert (await PresignUploadSession.get(id=row.id)).mode == "cleaning"
    assert await s3_storage.file_exists(row.save_path)
    monkeypatch.setattr(S3FileStorage, "delete_file", original)
    await tasks.clean_expired_presign_sessions_once()
    assert not await s3_storage.file_exists(row.save_path)
    assert not await PresignUploadSession.filter(id=row.id).exists()


@pytest.mark.asyncio
async def test_sweep_removes_old_orphans_but_keeps_active_and_other_keys(initialized_client, s3_storage, monkeypatch):
    from apps.base import tasks

    init = await initialized_client.post(
        "/presign/upload/init",
        json={"file_name": "active.bin", "file_size": 7,
              "expire_value": 1, "expire_style": "day"},
    )
    active_id = init.json()["detail"]["upload_id"]
    namespace = FileUploadService.presign_namespace()
    orphan_key = FileUploadService.presign_staging_path("a" * 32)
    active_key = FileUploadService.presign_staging_path(active_id)
    other_key = f"{namespace}/staging/other-application-object"
    async with s3_storage._client() as s3:
        for key in (orphan_key, active_key, other_key):
            await s3.put_object(Bucket=s3_storage.bucket_name, Key=key, Body=b"payload")

    original = S3FileStorage.list_stale_presign_uploads_page
    recent, _ = await original(s3_storage, datetime.now(timezone.utc) - timedelta(days=1), namespace=namespace)
    assert orphan_key not in recent
    pages = []
    async def include_recent(self, before, continuation=None, *, namespace):
        if not pages:
            keys, _ = await original(self, datetime.now(timezone.utc) + timedelta(minutes=1), namespace=namespace)
            pages.extend(keys)
        if continuation:
            return pages[1:], None
        return pages[:1], "second-page"

    async def no_refresh():
        pass

    monkeypatch.setattr(tasks, "refresh_settings", no_refresh)
    monkeypatch.setattr(S3FileStorage, "list_stale_presign_uploads_page", include_recent)
    await tasks.clean_expired_presign_sessions_once()
    assert not await s3_storage.file_exists(orphan_key)
    assert await s3_storage.file_exists(active_key)
    assert await s3_storage.file_exists(other_key)
