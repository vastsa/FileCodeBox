"""Deterministic regression for S3 direct confirmation races (Moto only)."""
import asyncio
import uuid
from datetime import timedelta

import httpx
import pytest

from apps.base.models import FileCodes, PresignUploadSession, StorageReservation
from apps.base.services import FileUploadService
from core.storage.s3 import S3FileStorage
from tests.test_s3_storage_moto import s3_storage as s3_storage
from core.utils import get_now


async def start_upload(client, data=b"1234567"):
    init = await client.post(
        "/presign/upload/init",
        json={"file_name": "race.bin", "file_size": len(data),
              "expire_value": 1, "expire_style": "day"},
    )
    assert init.status_code == 200, init.text
    detail = init.json()["detail"]
    assert detail["mode"] == "direct"
    async with httpx.AsyncClient() as http:
        uploaded = await http.put(detail["upload_url"], content=data)
    assert uploaded.status_code in (200, 201, 204), uploaded.text
    return detail["upload_id"]


@pytest.mark.asyncio
async def test_two_confirms_have_one_winner(initialized_client, s3_storage, monkeypatch):
    client = initialized_client
    upload_id = await start_upload(client)
    entered = asyncio.Event()
    release = asyncio.Event()
    original = S3FileStorage.promote_presigned_upload

    async def delayed_copy(self, *args, **kwargs):
        entered.set()
        await asyncio.wait_for(release.wait(), timeout=8)
        return await original(self, *args, **kwargs)

    monkeypatch.setattr(S3FileStorage, "promote_presigned_upload", delayed_copy)
    first_task = asyncio.create_task(
        client.post(f"/presign/upload/confirm/{upload_id}")
    )
    try:
        await asyncio.wait_for(entered.wait(), timeout=8)
        second = await client.post(f"/presign/upload/confirm/{upload_id}")
        assert second.status_code == 409, second.text
        # A cancel must not delete a file from under an active confirmation.
        cancel = await client.delete(f"/presign/upload/{upload_id}")
        assert cancel.status_code == 409, cancel.text
    finally:
        release.set()
    first = await asyncio.wait_for(first_task, timeout=10)
    assert first.status_code == 200, first.text
    records = await FileCodes.all()
    assert len(records) == 1
    assert records[0].size == 7
    assert await s3_storage.file_exists(
        records[0].file_path + "/" + records[0].uuid_file_name
    )
    assert (await PresignUploadSession.get(upload_id=upload_id)).mode == "complete"
    assert not await StorageReservation.filter(token=f"presign:{upload_id}").exists()


@pytest.mark.asyncio
async def test_failed_promotion_releases_claim(initialized_client, s3_storage, monkeypatch):
    client = initialized_client
    upload_id = await start_upload(client)
    original = S3FileStorage.promote_presigned_upload
    calls = 0

    async def fail_once(self, *args, **kwargs):
        nonlocal calls
        calls += 1
        if calls == 1:
            raise RuntimeError("injected transient copy failure")
        return await original(self, *args, **kwargs)

    monkeypatch.setattr(S3FileStorage, "promote_presigned_upload", fail_once)
    failed = await client.post(f"/presign/upload/confirm/{upload_id}")
    assert failed.status_code == 503, failed.text
    row = await PresignUploadSession.get(upload_id=upload_id)
    assert row.mode == "direct"  # not stuck in confirming
    retried = await client.post(f"/presign/upload/confirm/{upload_id}")
    assert retried.status_code == 200, retried.text
    assert await FileCodes.all().count() == 1


async def test_cancel_claim_blocks_confirmation(initialized_client, s3_storage, monkeypatch):
    upload_id = await start_upload(initialized_client)
    entered, release = asyncio.Event(), asyncio.Event()
    original = S3FileStorage.delete_file

    async def delayed_delete(self, key):
        entered.set()
        await asyncio.wait_for(release.wait(), timeout=8)
        return await original(self, key)

    monkeypatch.setattr(S3FileStorage, "delete_file", delayed_delete)
    cancel = asyncio.create_task(initialized_client.delete(f"/presign/upload/{upload_id}"))
    try:
        await asyncio.wait_for(entered.wait(), timeout=8)
        confirm = await initialized_client.post(f"/presign/upload/confirm/{upload_id}")
        assert confirm.status_code == 409
    finally:
        release.set()
    assert (await cancel).status_code == 200
    assert (await initialized_client.post(f"/presign/upload/confirm/{upload_id}")).status_code == 404
    assert await FileCodes.all().count() == 0


async def test_expired_abandoned_confirmation_is_cleaned(initialized_client, s3_storage, monkeypatch):
    from apps.base import tasks

    upload_id = await start_upload(initialized_client)
    await PresignUploadSession.filter(upload_id=upload_id).update(
        mode="confirming", expires_at=await get_now() - timedelta(hours=2)
    )

    async def no_refresh():
        pass

    monkeypatch.setattr(tasks, "refresh_settings", no_refresh)
    await tasks.clean_expired_presign_sessions_once()
    assert not await PresignUploadSession.filter(upload_id=upload_id).exists()
    assert not await s3_storage.file_exists(FileUploadService.presign_staging_path(upload_id))


async def test_cancel_abandoned_confirmation_clears_owner(initialized_client, s3_storage):
    upload_id = await start_upload(initialized_client)
    await PresignUploadSession.filter(upload_id=upload_id).update(
        mode="confirming", confirm_owner=uuid.uuid4().hex
    )
    cancelled = await initialized_client.delete(f"/presign/upload/{upload_id}")
    assert cancelled.status_code == 200
    row = await PresignUploadSession.get(upload_id=upload_id)
    assert row.mode == "cancelled" and row.confirm_owner is None
    assert not await s3_storage.file_exists(FileUploadService.presign_staging_path(upload_id))
    assert (await initialized_client.post(f"/presign/upload/confirm/{upload_id}")).status_code == 404
    assert await FileCodes.all().count() == 0


async def test_expiration_sweep_does_not_interrupt_active_confirmation(initialized_client, s3_storage, monkeypatch):
    from apps.base import tasks

    upload_id = await start_upload(initialized_client)
    entered, release = asyncio.Event(), asyncio.Event()
    original = S3FileStorage.promote_presigned_upload

    async def delayed_copy(self, *args, **kwargs):
        entered.set()
        await asyncio.wait_for(release.wait(), timeout=8)
        return await original(self, *args, **kwargs)

    async def no_refresh():
        pass

    monkeypatch.setattr(S3FileStorage, "promote_presigned_upload", delayed_copy)
    monkeypatch.setattr(tasks, "refresh_settings", no_refresh)
    confirm = asyncio.create_task(initialized_client.post(f"/presign/upload/confirm/{upload_id}"))
    try:
        await asyncio.wait_for(entered.wait(), timeout=8)
        await PresignUploadSession.filter(upload_id=upload_id).update(
            expires_at=await get_now() - timedelta(hours=2)
        )
        await tasks.clean_expired_presign_sessions_once()
        assert (await PresignUploadSession.get(upload_id=upload_id)).mode == "confirming"
        assert await s3_storage.file_exists(FileUploadService.presign_staging_path(upload_id))
    finally:
        release.set()
    assert (await confirm).status_code == 200
    assert await FileCodes.all().count() == 1


async def test_record_failure_rolls_back_and_allows_retry(initialized_client, s3_storage, monkeypatch):
    upload_id = await start_upload(initialized_client)
    original = FileUploadService.create_file_record

    async def fail_after_insert(*args, **kwargs):
        await original(*args, **kwargs)
        raise RuntimeError("injected failure before transaction commit")

    monkeypatch.setattr(FileUploadService, "create_file_record", fail_after_insert)
    with pytest.raises(RuntimeError, match="injected failure"):
        await initialized_client.post(f"/presign/upload/confirm/{upload_id}")
    assert await FileCodes.all().count() == 0
    assert (await PresignUploadSession.get(upload_id=upload_id)).mode == "direct"
    monkeypatch.setattr(FileUploadService, "create_file_record", original)
    assert (await initialized_client.post(f"/presign/upload/confirm/{upload_id}")).status_code == 200
    assert await FileCodes.all().count() == 1


async def test_lost_owner_cannot_commit_or_reset_new_owner(initialized_client, s3_storage, monkeypatch):
    upload_id = await start_upload(initialized_client)
    original = S3FileStorage.promote_presigned_upload
    new_owner = uuid.uuid4().hex

    async def replace_owner(self, *args, **kwargs):
        await original(self, *args, **kwargs)
        await PresignUploadSession.filter(upload_id=upload_id).update(confirm_owner=new_owner)

    monkeypatch.setattr(S3FileStorage, "promote_presigned_upload", replace_owner)
    with pytest.raises(RuntimeError, match="confirmation claim lost"):
        await initialized_client.post(f"/presign/upload/confirm/{upload_id}")
    row = await PresignUploadSession.get(upload_id=upload_id)
    assert row.mode == "confirming" and row.confirm_owner == new_owner
    assert await FileCodes.all().count() == 0
    monkeypatch.setattr(S3FileStorage, "promote_presigned_upload", original)
    recovered = await initialized_client.post(f"/presign/upload/confirm/{upload_id}")
    assert recovered.status_code == 200
    assert await FileCodes.all().count() == 1


@pytest.mark.parametrize("mode", ["confirming", "complete"])
async def test_pre_migration_published_session_returns_existing_share(initialized_client, s3_storage, mode):
    upload_id = await start_upload(initialized_client)
    row = await PresignUploadSession.get(upload_id=upload_id)
    directory, filename = row.save_path.rsplit("/", 1)
    record = await FileCodes.create(
        code="oldshare", file_path=directory, uuid_file_name=filename,
        prefix="legacy", suffix=".bin", size=7,
    )
    await PresignUploadSession.filter(id=row.id).update(mode=mode, confirm_owner=None, result_file_id=None)
    response = await initialized_client.post(f"/presign/upload/confirm/{upload_id}")
    assert response.status_code == 200
    assert response.json()["detail"]["code"] == record.code
    assert await FileCodes.all().count() == 1
