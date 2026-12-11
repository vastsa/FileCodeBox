"""Chunked upload limits apply to actual file bytes, including the tail."""
import hashlib

import pytest

from apps.base.models import FileCodes, StorageReservation

from tests.test_integration_journey import _download, _select, _set_db_config

MIB = 1024 * 1024


async def _init(client, body, size):
    return await client.post(
        "/chunk/upload/init/",
        data={
            "file_name": "report.txt",
            "chunk_size": 5 * MIB,
            "file_size": size,
            "file_hash": hashlib.sha256(body).hexdigest(),
        },
    )


@pytest.mark.usefixtures("initialized_client")
@pytest.mark.parametrize("size_mb", [11, 12])
async def test_short_final_part_upload_resume_and_download_at_limit(client, size_mb):
    await _set_db_config("upload_size", 12 * MIB)
    await _set_db_config("enable_chunk", 1)
    await _set_db_config("storage_limit", 12 * MIB)
    parts = [b"a" * (5 * MIB), b"b" * (5 * MIB), b"c" * ((size_mb - 10) * MIB)]
    body = b"".join(parts)
    response = await _init(client, body, len(body))
    assert response.status_code == 200, response.text
    upload_id = response.json()["detail"]["upload_id"]

    async def send_part(index):
        response = await client.post(
            f"/chunk/upload/chunk/{upload_id}/{index}",
            files={"chunk": ("part", parts[index], "application/octet-stream")},
        )
        assert response.status_code == 200, response.text

    # Receive the short final part first, then resume with the other two.
    await send_part(2)
    response = await _init(client, body, len(body))
    assert response.status_code == 200, response.text
    detail = response.json()["detail"]
    assert detail["upload_id"] == upload_id
    assert detail["uploaded_chunks"] == [2]
    token = f"chunk:{upload_id}"
    assert await StorageReservation.filter(token=token, size=len(body)).exists()
    await send_part(0)
    await send_part(1)

    response = await client.post(
        f"/chunk/upload/complete/{upload_id}",
        data={"expire_value": "1", "expire_style": "day"},
    )
    assert response.status_code == 200, response.text
    code = response.json()["detail"]["code"]
    assert not await StorageReservation.filter(token=token).exists()
    assert await FileCodes.filter(code=code, size=len(body)).exists()
    detail = (await _select(client, code))["detail"]
    response = await _download(client, detail["download_url"])
    assert response.content == body


@pytest.mark.usefixtures("initialized_client")
async def test_file_one_byte_over_limit_is_rejected(client):
    await _set_db_config("upload_size", 12 * MIB)
    body = b"x" * (12 * MIB + 1)
    response = await _init(client, body, len(body))
    assert response.status_code == 403, response.text
