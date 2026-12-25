"""End-to-end regression coverage for session ownership, integrity and publication."""
import asyncio
import hashlib
from datetime import timedelta
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException

from apps.admin.services import FileService
from apps.base.models import FileCodes, PresignUploadSession, StorageReservation, UploadChunk
from apps.base.utils import get_random_code
from core.utils import get_now
from tests.test_integration_journey import _select, _share_file, _set_db_config


async def _init(client, payload=b"abcd"):
    response = await client.post("/chunk/upload/init/", json={
        "file_name": "doc.bin", "file_size": len(payload), "chunk_size": 4,
        "file_hash": "md5:" + hashlib.md5(payload, usedforsecurity=False).hexdigest(),
    })
    assert response.status_code == 200, response.text
    return response.json()["detail"]


async def _part(client, uid, payload=b"abcd"):
    response = await client.post(f"/chunk/upload/chunk/{uid}/0", files={"chunk": ("0", payload)})
    assert response.status_code == 200, response.text


async def _finish(client, uid, days=1):
    return await client.post(f"/chunk/upload/complete/{uid}", json={"expire_value": days, "expire_style": "day"})


async def test_resume_requires_same_browser(initialized_client):
    client = initialized_client
    uid = (await _init(client))["upload_id"]
    await _part(client, uid)
    assert (await _init(client))["uploaded_chunks"] == [0]
    client.cookies.clear()
    other = await _init(client)
    assert other["upload_id"] != uid
    assert other["uploaded_chunks"] == []


async def test_reject_expiration_before_merge_and_publish_once(initialized_client, tmp_path):
    client = initialized_client
    await _set_db_config("storage_limit", 4)
    uid = (await _init(client))["upload_id"]
    await asyncio.gather(_part(client, uid), _part(client, uid))
    output = tmp_path / (await UploadChunk.get(upload_id=uid, chunk_index=-1)).save_path
    assert (await _finish(client, uid, 8)).status_code == 403
    assert not output.exists()
    results = await asyncio.gather(_finish(client, uid), _finish(client, uid))
    assert sorted(r.status_code for r in results) == [200, 404]
    assert output.read_bytes() == b"abcd"
    assert await FileCodes.filter(upload_id=uid).count() == 1
    assert not await StorageReservation.all().exists()


async def test_wrong_checksum_rolls_back_and_allows_restart(initialized_client, tmp_path):
    client = initialized_client
    await _set_db_config("storage_limit", 4)
    uid = (await _init(client))["upload_id"]
    await _part(client, uid, b"efgh")
    assert (await _finish(client, uid)).status_code == 400
    assert not list(tmp_path.rglob("doc.bin"))
    assert not await FileCodes.all().exists()
    assert (await _init(client))["upload_id"] != uid


async def test_invalid_sizes_and_chunk_count(initialized_client):
    data = {"file_name": "file.bin", "file_size": -1}
    assert (await initialized_client.post("/presign/upload/init", json=data)).status_code == 422
    for size, chunk in ((0, 64), (10001, 1), (1, 17 * 1024**2)):
        response = await initialized_client.post("/chunk/upload/init/", json={
            **data, "file_size": size, "chunk_size": chunk, "file_hash": "test",
        })
        assert response.status_code == 400
    assert not await UploadChunk.all().exists()


async def test_proxy_checks_session_name_and_exact_size(initialized_client):
    for name, size, expected in (("img.png", 4, 403), ("note.txt", 3, 400)):
        response = await initialized_client.post("/presign/upload/init", json={"file_name": name, "file_size": size})
        proxy = response.json()["detail"]["upload_url"]
        upload = await initialized_client.put(proxy, files={"file": ("file.txt", b"text", "text/plain")})
        assert upload.status_code == expected
    assert not await FileCodes.all().exists()


async def test_expired_direct_session_removes_object_on_lookup(initialized_client, tmp_path):
    path = tmp_path / "pending" / "temp.bin"
    path.parent.mkdir()
    path.write_bytes(b"x")
    await PresignUploadSession.create(
        upload_id="stale", file_name=path.name, file_size=1, mode="direct", save_path="pending/temp.bin",
        expires_at=await get_now() - timedelta(minutes=1),
    )
    response = await initialized_client.post("/presign/upload/confirm/stale")
    assert response.status_code == 404
    assert not path.exists()
    assert not await PresignUploadSession.all().exists()


async def test_counted_download_returns_whole_file_then_http_404(initialized_client):
    client = initialized_client
    code = await _share_file(client, "name.bin", b"payload", expire_style="count")
    detail = (await _select(client, code.lower()))["detail"]
    assert detail["remaining_downloads"] == 1
    first = await client.get(detail["download_url"], headers={"Range": "bytes=0-1"})
    assert first.status_code == 200 and first.content == b"payload"
    assert first.headers["accept-ranges"] == "none"
    second = await client.get(detail["download_url"])
    assert second.status_code == second.json()["code"] == 404


async def test_custom_code_takes_priority_and_generation_is_bounded(initialized_client, monkeypatch):
    await FileCodes.create(code="AB123", text="upper")
    await FileCodes.create(code="ab123", text="custom")
    assert (await _select(initialized_client, "ab123"))["detail"]["content"] == "custom"
    assert (await _select(initialized_client, "Ab123"))["detail"]["content"] == "upper"
    await FileCodes.create(code="12345", text="taken")
    monkeypatch.setattr("apps.base.utils.get_random_num", AsyncMock(return_value=12345))
    with pytest.raises(HTTPException) as exc:
        await get_random_code("number")
    assert exc.value.status_code == 503


async def test_admin_pagination_keeps_text_search_and_health_totals(db):
    await FileCodes.bulk_create([FileCodes(code=str(i), size=i, text=f"document {i}") for i in range(260)])
    service = FileService()
    page, total, summary = await service.list_files(2, 10, sort_by="size", sort_order="desc")
    assert total == summary["text_count"] == 260
    assert page[0]["text"] == "document 249"
    page, total, _ = await service.list_files(1, 10, keyword="DOCUMENT 259")
    assert total == 1 and page[0]["code"] == "259"
    assert (await service.build_file_health_summary())["never_retrieved_count"] == 260


async def test_presign_rejects_expiration_before_reserving(initialized_client):
    await _set_db_config("storage_limit", 4)
    response = await initialized_client.post("/presign/upload/init", json={
        "file_name": "doc.bin", "file_size": 4, "expire_value": 8, "expire_style": "day",
    })
    assert response.status_code == 403
    assert not await StorageReservation.all().exists()
    assert not await PresignUploadSession.all().exists()


async def test_zip_mime_rule_does_not_skip_signature_validation(initialized_client):
    await _set_db_config("allowed_file_types", ["application/zip"])
    response = await initialized_client.post("/chunk/upload/init/", json={
        "file_name": "batch.zip", "file_size": 4, "chunk_size": 4, "file_hash": "legacy",
    })
    assert response.status_code == 200
    uid = response.json()["detail"]["upload_id"]
    url = f"/chunk/upload/chunk/{uid}/0"
    assert (await initialized_client.post(url, files={"chunk": ("0", b"text")})).status_code == 403
    await _part(initialized_client, uid, b"PK\x03\x04")
    assert (await _finish(initialized_client, uid)).status_code == 200
