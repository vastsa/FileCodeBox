"""Security regression: signed PUT URL must not overwrite a confirmed file."""
import httpx
import pytest
from apps.base.models import PresignUploadSession, FileCodes
from core.settings import settings
from tests.test_s3_storage_moto import s3_storage  # noqa: F401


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
    final_key = session.save_path
    staged_key = f"presign/staging/{upload_id}"
    assert staged_key != final_key
    async with httpx.AsyncClient() as http:
        first = await http.put(detail["upload_url"], content=original)
        assert first.status_code in (200, 201, 204), first.text
        confirm = await client.post(f"/presign/upload/confirm/{upload_id}")
        assert confirm.status_code == 200, confirm.text
        replay = await http.put(detail["upload_url"], content=replacement)
    assert replay.status_code in (200, 201, 204, 403, 404), replay.text
    async with s3_storage._client() as s3:
        obj = await s3.get_object(Bucket=s3_storage.bucket_name, Key=final_key)
        stored = await obj["Body"].read()
    print(f"replay HTTP: {replay.status_code}; confirmed bytes: {stored!r}")
    assert stored == original
    records = await FileCodes.all()
    assert len(records) == 1 and records[0].size == len(original)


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
    assert not await s3_storage.file_exists(f"presign/staging/{upload_id}")
    assert not await s3_storage.file_exists(session.save_path)
