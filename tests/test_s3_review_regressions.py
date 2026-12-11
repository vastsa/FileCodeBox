"""Regressions for namespace isolation and direct-upload quota accounting."""
import asyncio
import sqlite3
import uuid
from datetime import datetime, timedelta, timezone

import pytest
from fastapi import HTTPException

from apps.base.models import FileCodes, PresignUploadAttempt, PresignUploadSession, StorageReservation
from apps.base.quota import get_storage_usage, reserve_storage
from apps.base.services import FileUploadService
from core.settings import settings
from core.storage.s3 import S3FileStorage
from core.utils import get_now
from tests.test_s3_confirm_concurrency import start_upload
from tests.test_s3_storage_moto import s3_storage as s3_storage


async def test_copy_client_does_not_retry_ambiguous_requests(s3_storage):
    async with s3_storage._client(copy_once=True) as client:
        assert client.meta.config.retries["total_max_attempts"] == 1


async def test_sweep_never_lists_or_deletes_other_instance(tmp_path, initialized_client, s3_storage, monkeypatch):
    from apps.base import tasks

    upload_id, owner = uuid.uuid4().hex, uuid.uuid4().hex
    # An intentionally nested path must still have an independent list prefix.
    settings.user_config = {**settings.user_config, "storage_path": "tenant-a/presign-v2/staging/tenant-b"}
    remote_namespace = FileUploadService.presign_namespace()
    remote_key = FileUploadService.presign_attempt_path(upload_id, owner, "file.bin", remote_namespace)
    remote_staging = FileUploadService.presign_staging_path(uuid.uuid4().hex, remote_namespace)
    # A separate instance has its own database and references the shared object.
    with sqlite3.connect(tmp_path / "tenant-b.sqlite3") as other_db:
        other_db.execute("CREATE TABLE filecodes (file_path TEXT, uuid_file_name TEXT)")
        other_db.execute("INSERT INTO filecodes VALUES (?, ?)", (remote_key.rsplit("/", 1)[0], "file.bin"))
    legacy_key = f"presign/promoted/{uuid.uuid4().hex}/{uuid.uuid4().hex}/legacy.bin"
    settings.user_config = {**settings.user_config, "storage_path": "tenant-a"}
    local_namespace = FileUploadService.presign_namespace()
    local_key = FileUploadService.presign_attempt_path(uuid.uuid4().hex, uuid.uuid4().hex, "orphan.bin")
    async with s3_storage._client() as s3:
        for key in (remote_key, remote_staging, local_key, legacy_key):
            await s3.put_object(Bucket=s3_storage.bucket_name, Key=key, Body=b"payload")
    original = S3FileStorage.list_stale_presign_attempts_page
    original_staging = S3FileStorage.list_stale_presign_uploads_page
    seen = []

    async def include_recent(self, before, continuation=None, *, namespace):
        seen.append(namespace)
        return await original(self, datetime.now(timezone.utc) + timedelta(minutes=1), continuation, namespace=namespace)

    async def include_recent_staging(self, before, continuation=None, *, namespace):
        seen.append(namespace)
        return await original_staging(
            self, datetime.now(timezone.utc) + timedelta(minutes=1), continuation, namespace=namespace
        )

    async def no_refresh():
        pass

    monkeypatch.setattr(tasks, "refresh_settings", no_refresh)
    monkeypatch.setattr(S3FileStorage, "list_stale_presign_attempts_page", include_recent)
    monkeypatch.setattr(S3FileStorage, "list_stale_presign_uploads_page", include_recent_staging)
    await tasks.clean_expired_presign_sessions_once()
    assert seen and set(seen) == {local_namespace}
    assert not await s3_storage.file_exists(local_key)
    assert await s3_storage.file_exists(remote_key)
    assert await s3_storage.file_exists(remote_staging)
    assert await s3_storage.file_exists(legacy_key)


async def test_copy_reservation_survives_normal_ttl(initialized_client, s3_storage, monkeypatch):
    from apps.base import quota

    upload_id = await start_upload(initialized_client)
    session = await PresignUploadSession.get(upload_id=upload_id)
    settings.user_config = {**settings.user_config, "storage_limit": 7}
    await reserve_storage(f"presign:{upload_id}", 7, 30)
    entered, release = asyncio.Event(), asyncio.Event()
    original = S3FileStorage.promote_presigned_upload

    async def pause(self, *args, **kwargs):
        entered.set()
        await asyncio.wait_for(release.wait(), 10)
        return await original(self, *args, **kwargs)

    monkeypatch.setattr(S3FileStorage, "promote_presigned_upload", pause)
    confirmation = asyncio.create_task(FileUploadService.confirm_direct_upload(session))
    try:
        await asyncio.wait_for(entered.wait(), 10)
        future = await get_now() + timedelta(hours=1)

        async def future_now():
            return future

        monkeypatch.setattr(quota, "get_now", future_now)
        with pytest.raises(HTTPException) as error:
            await reserve_storage("other-upload", 7, 900)
        assert error.value.status_code == 507
        assert (await StorageReservation.all().first()).expires_at.year == 9999
    finally:
        release.set()
    await asyncio.wait_for(confirmation, 10)
    assert await FileCodes.all().count() == 1
    assert not await PresignUploadAttempt.all().exists()
    assert not await StorageReservation.all().exists()


async def test_invalid_expiration_never_starts_copy(initialized_client, s3_storage):
    response = await initialized_client.post(
        "/presign/upload/init",
        json={"file_name": "invalid.bin", "file_size": 7, "expire_value": 8, "expire_style": "day"},
    )
    assert response.status_code == 403
    upload_id = await start_upload(initialized_client)
    await PresignUploadSession.filter(upload_id=upload_id).update(expire_value=8)
    session = await PresignUploadSession.get(upload_id=upload_id)
    for _ in range(3):
        with pytest.raises(HTTPException) as error:
            await FileUploadService.confirm_direct_upload(session)
        assert error.value.status_code == 403
    assert not await PresignUploadAttempt.filter(upload_id=upload_id).exists()
    async with s3_storage._client() as s3:
        result = await s3.list_objects_v2(
            Bucket=s3_storage.bucket_name, Prefix=f"{FileUploadService.presign_namespace()}/promoted/{upload_id}/"
        )
    assert result.get("KeyCount", 0) == 0


async def test_failed_copy_retains_quota_until_cleanup(initialized_client, s3_storage, monkeypatch):
    from apps.base import tasks

    upload_id = await start_upload(initialized_client)
    session = await PresignUploadSession.get(upload_id=upload_id)
    settings.user_config = {**settings.user_config, "storage_limit": 7}
    original = S3FileStorage.promote_presigned_upload

    async def fail_after_copy(self, *args, **kwargs):
        await original(self, *args, **kwargs)
        raise OSError("injected ambiguous failure")

    async def no_refresh():
        pass

    monkeypatch.setattr(S3FileStorage, "promote_presigned_upload", fail_after_copy)
    with pytest.raises(HTTPException) as first:
        await FileUploadService.confirm_direct_upload(session)
    assert first.value.status_code == 503
    attempt = await PresignUploadAttempt.get(upload_id=upload_id)
    assert await s3_storage.file_exists(attempt.object_key)
    assert (await get_storage_usage())["reserved"] == 7
    with pytest.raises(HTTPException) as blocked:
        await FileUploadService.confirm_direct_upload(session)
    assert blocked.value.status_code == 507
    assert await PresignUploadAttempt.filter(upload_id=upload_id).count() == 1
    await PresignUploadAttempt.filter(id=attempt.id).update(created_at=await get_now() - timedelta(days=2))
    monkeypatch.setattr(tasks, "refresh_settings", no_refresh)
    await tasks.clean_expired_presign_sessions_once()
    assert await PresignUploadAttempt.filter(id=attempt.id, copy_completed=False).exists()
    assert (await get_storage_usage())["reserved"] == 7
    # Deletion cannot prove the provider has stopped an ambiguous request.
    # Simulate an even later completion: quota must remain reserved.
    async with s3_storage._client() as s3:
        await s3.put_object(Bucket=s3_storage.bucket_name, Key=attempt.object_key, Body=b"payload")
    await tasks.clean_expired_presign_sessions_once()
    assert (await get_storage_usage())["reserved"] == 7
    with pytest.raises(HTTPException) as blocked_again:
        await reserve_storage("another-upload", 1, 900)
    assert blocked_again.value.status_code == 507


async def test_database_failure_keeps_attempt_accounted_until_cleanup(initialized_client, s3_storage, monkeypatch):
    from apps.base import tasks

    upload_id = await start_upload(initialized_client)
    session = await PresignUploadSession.get(upload_id=upload_id)
    settings.user_config = {**settings.user_config, "storage_limit": 7}
    original_create = FileUploadService.create_file_record
    original_delete = S3FileStorage.delete_file

    async def fail_after_insert(*args, **kwargs):
        await original_create(*args, **kwargs)
        raise RuntimeError("injected database failure")

    async def fail_delete(*args, **kwargs):
        raise OSError("injected delete failure")

    async def no_refresh():
        pass

    monkeypatch.setattr(FileUploadService, "create_file_record", fail_after_insert)
    with pytest.raises(RuntimeError, match="injected database failure"):
        await FileUploadService.confirm_direct_upload(session)
    assert await FileCodes.all().count() == 0
    attempt = await PresignUploadAttempt.get(upload_id=upload_id)
    assert await s3_storage.file_exists(attempt.object_key)
    assert (await get_storage_usage())["reserved"] == 7
    with pytest.raises(HTTPException) as blocked:
        await FileUploadService.confirm_direct_upload(session)
    assert blocked.value.status_code == 507
    assert await PresignUploadAttempt.filter(upload_id=upload_id).count() == 1
    await PresignUploadAttempt.filter(id=attempt.id).update(created_at=await get_now() - timedelta(days=2))
    monkeypatch.setattr(tasks, "refresh_settings", no_refresh)
    monkeypatch.setattr(S3FileStorage, "delete_file", fail_delete)
    await tasks.clean_expired_presign_sessions_once()
    assert await PresignUploadAttempt.filter(id=attempt.id).exists()
    assert (await get_storage_usage())["reserved"] == 7
    monkeypatch.setattr(S3FileStorage, "delete_file", original_delete)
    await tasks.clean_expired_presign_sessions_once()
    assert not await PresignUploadAttempt.filter(id=attempt.id).exists()
    assert (await get_storage_usage())["reserved"] == 0
    monkeypatch.setattr(FileUploadService, "create_file_record", original_create)
    await FileUploadService.confirm_direct_upload(session)
    assert await FileCodes.all().count() == 1


async def test_zero_size_failed_copies_are_bounded(initialized_client, s3_storage, monkeypatch):
    upload_id = await start_upload(initialized_client, data=b"")
    session = await PresignUploadSession.get(upload_id=upload_id)
    original = S3FileStorage.promote_presigned_upload

    async def fail_after_copy(self, *args, **kwargs):
        await original(self, *args, **kwargs)
        raise OSError("injected ambiguous failure")

    monkeypatch.setattr(S3FileStorage, "promote_presigned_upload", fail_after_copy)
    for _ in range(2):
        with pytest.raises(HTTPException) as failure:
            await FileUploadService.confirm_direct_upload(session)
        assert failure.value.status_code == 503
    with pytest.raises(HTTPException) as blocked:
        await FileUploadService.confirm_direct_upload(session)
    assert blocked.value.status_code == 409
    assert await PresignUploadAttempt.filter(upload_id=upload_id).count() == 2
    assert not await FileCodes.all().exists()
