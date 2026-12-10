"""Regression tests for direct S3 PUT size validation."""
import httpx
import pytest

from apps.base.models import FileCodes, PresignUploadSession
from core.settings import settings
from core.storage.s3 import S3FileStorage
from apps.base.services import FileUploadService
from tests.test_s3_storage_moto import s3_storage as s3_storage


@pytest.mark.asyncio
async def test_direct_upload_rejects_mismatched_size(initialized_client, s3_storage):
    client = initialized_client
    settings.user_config = {**settings.user_config, "upload_size": 1024}
    init_response = await client.post(
        "/presign/upload/init",
        json={"file_name": "quota-research.bin", "file_size": 1,
              "expire_value": 1, "expire_style": "day"},
    )
    assert init_response.status_code == 200, init_response.text
    detail = init_response.json()["detail"]
    assert detail["mode"] == "direct"
    async with httpx.AsyncClient() as http:
        uploaded = await http.put(detail["upload_url"], content=b"A" * 4096)
    if uploaded.status_code in (200, 201, 204):
        # Some S3-compatible test backends do not enforce signed Content-Length.
        async with s3_storage._client() as s3:
            head = await s3.head_object(Bucket=s3_storage.bucket_name, Key=FileUploadService.presign_staging_path(detail["upload_id"]))
        assert head["ContentLength"] == 4096
        confirmed = await client.post(f"/presign/upload/confirm/{detail['upload_id']}")
        assert confirmed.status_code == 400, confirmed.text
        assert (await PresignUploadSession.get(upload_id=detail["upload_id"])).mode == "rejected"
    else:
        # In a stricter S3 implementation, oversized PUT is denied up front.
        assert uploaded.status_code == 403, uploaded.text
        confirmed = await client.post(f"/presign/upload/confirm/{detail['upload_id']}")
        assert confirmed.status_code == 404, confirmed.text
    assert await FileCodes.all().count() == 0


@pytest.mark.asyncio
async def test_missing_object_returns_404_and_other_head_failures_return_503(
    initialized_client, s3_storage, monkeypatch
):
    response = await initialized_client.post(
        "/presign/upload/init",
        json={"file_name": "missing.bin", "file_size": 7,
              "expire_value": 1, "expire_style": "day"},
    )
    upload_id = response.json()["detail"]["upload_id"]
    missing = await initialized_client.post(f"/presign/upload/confirm/{upload_id}")
    assert missing.status_code == 404, missing.text
    assert (await PresignUploadSession.get(upload_id=upload_id)).mode == "direct"

    async def unavailable(*args, **kwargs):
        raise OSError("storage unavailable")

    monkeypatch.setattr(S3FileStorage, "get_file_size", unavailable)
    failed = await initialized_client.post(f"/presign/upload/confirm/{upload_id}")
    assert failed.status_code == 503, failed.text
    assert (await PresignUploadSession.get(upload_id=upload_id)).mode == "direct"
    assert await FileCodes.all().count() == 0


@pytest.mark.asyncio
async def test_direct_upload_accepts_matching_size(initialized_client, s3_storage):
    client = initialized_client
    settings.user_config = {**settings.user_config, "upload_size": 1024}
    init_response = await client.post(
        "/presign/upload/init",
        json={"file_name": "normal.bin", "file_size": 7,
              "expire_value": 1, "expire_style": "day"},
    )
    assert init_response.status_code == 200, init_response.text
    detail = init_response.json()["detail"]
    assert detail["mode"] == "direct"
    async with httpx.AsyncClient() as http:
        uploaded = await http.put(detail["upload_url"], content=b"payload")
    assert uploaded.status_code in (200, 201, 204), uploaded.text
    confirmed = await client.post(f"/presign/upload/confirm/{detail['upload_id']}")
    assert confirmed.status_code == 200, confirmed.text
    records = await FileCodes.all()
    assert len(records) == 1
    assert records[0].size == 7
    assert await s3_storage.get_file_size(records[0].file_path + "/" + records[0].uuid_file_name) == 7
