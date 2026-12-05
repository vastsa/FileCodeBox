"""Deterministic regression for S3 direct confirmation races (Moto only)."""
import asyncio
from datetime import timedelta

import httpx
import pytest

from apps.base.models import FileCodes, PresignUploadSession, StorageReservation
from apps.base.services import FileUploadService
from core.storage.s3 import S3FileStorage
from tests.test_s3_storage_moto import s3_storage  # noqa: F401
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
    original = S3FileStorage.file_exists

    async def delayed_exists(self, key):
        entered.set()
        await asyncio.wait_for(release.wait(), timeout=8)
        return await original(self, key)

    monkeypatch.setattr(S3FileStorage, "file_exists", delayed_exists)
    cancel = asyncio.create_task(initialized_client.delete(f"/presign/upload/{upload_id}"))
    try:
        await asyncio.wait_for(entered.wait(), timeout=8)
        confirm = await initialized_client.post(f"/presign/upload/confirm/{upload_id}")
        assert confirm.status_code == 404
    finally:
        release.set()
    assert (await cancel).status_code == 200
    assert await FileCodes.all().count() == 0


async def test_expired_confirming_session_is_preserved(initialized_client, s3_storage, monkeypatch):
    from apps.base import tasks

    upload_id = await start_upload(initialized_client)
    await PresignUploadSession.filter(upload_id=upload_id).update(
        mode="confirming", expires_at=await get_now() - timedelta(hours=2)
    )

    async def no_refresh():
        pass

    monkeypatch.setattr(tasks, "refresh_settings", no_refresh)
    await tasks.clean_expired_presign_sessions_once()
    assert (await PresignUploadSession.get(upload_id=upload_id)).mode == "confirming"
    assert await s3_storage.file_exists(f"presign/staging/{upload_id}")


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
        assert await s3_storage.file_exists(f"presign/staging/{upload_id}")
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
