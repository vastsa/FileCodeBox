import asyncio
import datetime
import io

import pytest

from apps.base.models import UploadGrant
from tests.test_integration_journey import _login, _set_db_config

GRANT_HEADER = "X-Upload-Grant"
TEXT_FORM = {"text": "via grant", "expire_value": "1", "expire_style": "day"}


async def _admin_headers(client) -> dict:
    return {"Authorization": f"Bearer {await _login(client)}"}


async def _create_grant(client, **body) -> dict:
    response = await client.post("/admin/upload-grants", json=body, headers=await _admin_headers(client))
    assert response.status_code == 200, response.text
    return response.json()["detail"]


async def _share_text(client, code: str):
    return await client.post("/share/text/", data=TEXT_FORM, headers={GRANT_HEADER: code})


@pytest.mark.usefixtures("initialized_client")
class TestUploadGrantAdmin:
    async def test_admin_endpoints_require_admin(self, client):
        assert (await client.get("/admin/upload-grants")).status_code == 401
        assert (await client.post("/admin/upload-grants", json={})).status_code == 401
        assert (await client.delete("/admin/upload-grants/1")).status_code == 401

    async def test_code_returned_once_and_only_hash_stored(self, client):
        created = await _create_grant(client, expires_in=3600, max_uses=2, note="for alice")
        code = created["code"]
        assert created["code_hint"] == f"{code[:4]}...{code[-4:]}"
        assert created["max_uses"] == 2 and created["used_count"] == 0 and created["is_active"]

        response = await client.get("/admin/upload-grants", headers=await _admin_headers(client))
        assert response.status_code == 200, response.text
        [item] = response.json()["detail"]
        assert "code" not in item
        assert item["note"] == "for alice"
        record = await UploadGrant.get(id=created["id"])
        assert code not in record.code_hash

    async def test_rejects_out_of_range_ttl(self, client):
        headers = await _admin_headers(client)
        for expires_in in (59, 30 * 24 * 3600 + 1):
            response = await client.post("/admin/upload-grants", json={"expires_in": expires_in}, headers=headers)
            assert response.status_code == 422, response.text
        response = await client.post("/admin/upload-grants", json={"max_uses": 0}, headers=headers)
        assert response.status_code == 422, response.text

    async def test_delete_missing_grant_returns_404(self, client):
        response = await client.delete("/admin/upload-grants/999", headers=await _admin_headers(client))
        assert response.status_code == 404, response.text


@pytest.mark.usefixtures("initialized_client")
class TestUploadGrantGate:
    @pytest.fixture(autouse=True)
    async def _guest_upload_off(self, initialized_client):
        await _set_db_config("open_upload", 0)

    async def test_unknown_grant_rejected(self, client):
        assert (await _share_text(client, "not-a-real-code")).status_code == 403

    async def test_grant_exhausts_after_max_uses(self, client):
        grant = await _create_grant(client, max_uses=1)
        assert (await _share_text(client, grant["code"])).status_code == 200
        assert (await _share_text(client, grant["code"])).status_code == 403
        assert (await UploadGrant.get(id=grant["id"])).used_count == 1

    async def test_expired_grant_rejected(self, client):
        grant = await _create_grant(client, max_uses=5)
        await UploadGrant.filter(id=grant["id"]).update(
            expires_at=datetime.datetime.now() - datetime.timedelta(minutes=1)
        )
        assert (await _share_text(client, grant["code"])).status_code == 403

    async def test_revoked_grant_rejected(self, client):
        grant = await _create_grant(client, max_uses=5)
        response = await client.delete(f"/admin/upload-grants/{grant['id']}", headers=await _admin_headers(client))
        assert response.status_code == 200, response.text
        assert (await _share_text(client, grant["code"])).status_code == 403

    async def test_grant_wins_over_stale_bearer(self, client):
        grant = await _create_grant(client)
        response = await client.post(
            "/share/text/",
            data=TEXT_FORM,
            headers={GRANT_HEADER: grant["code"], "Authorization": "Bearer expired.token.value"},
        )
        assert response.status_code == 200, response.text

    async def test_concurrent_uses_never_exceed_max(self, client):
        grant = await _create_grant(client, max_uses=2)
        responses = await asyncio.gather(*(_share_text(client, grant["code"]) for _ in range(6)))
        assert sorted(r.status_code for r in responses) == [200, 200, 403, 403, 403, 403]
        assert (await UploadGrant.get(id=grant["id"])).used_count == 2

    async def test_chunk_upload_consumes_once(self, client):
        grant = await _create_grant(client, max_uses=1)
        headers = {GRANT_HEADER: grant["code"]}
        payload = b"g" * 64
        response = await client.post(
            "/chunk/upload/init/",
            json={"file_name": "g.bin", "chunk_size": 64, "file_size": 64, "file_hash": "0" * 64},
            headers=headers,
        )
        assert response.status_code == 200, response.text
        upload_id = response.json()["detail"]["upload_id"]
        response = await client.post(
            f"/chunk/upload/chunk/{upload_id}/0",
            files={"chunk": ("part0", io.BytesIO(payload), "application/octet-stream")},
            headers=headers,
        )
        assert response.status_code == 200, response.text
        response = await client.get(f"/chunk/upload/status/{upload_id}", headers=headers)
        assert response.status_code == 200, response.text
        assert (await UploadGrant.get(id=grant["id"])).used_count == 0

        response = await client.post(
            f"/chunk/upload/complete/{upload_id}",
            data={"expire_value": "1", "expire_style": "day"},
            headers=headers,
        )
        assert response.status_code == 200, response.text
        assert (await UploadGrant.get(id=grant["id"])).used_count == 1

    async def test_presign_proxy_upload_consumes_once(self, client):
        grant = await _create_grant(client, max_uses=1)
        headers = {GRANT_HEADER: grant["code"]}
        payload = b"p" * 32
        response = await client.post(
            "/presign/upload/init",
            json={"file_name": "p.bin", "file_size": len(payload), "expire_value": 1, "expire_style": "day"},
            headers=headers,
        )
        assert response.status_code == 200, response.text
        upload_id = response.json()["detail"]["upload_id"]
        assert (await UploadGrant.get(id=grant["id"])).used_count == 0

        response = await client.put(
            f"/presign/upload/proxy/{upload_id}",
            files={"file": ("p.bin", io.BytesIO(payload), "application/octet-stream")},
            headers=headers,
        )
        assert response.status_code == 200, response.text
        assert (await UploadGrant.get(id=grant["id"])).used_count == 1


@pytest.mark.usefixtures("initialized_client")
async def test_grant_not_consumed_when_guest_upload_on(client):
    grant = await _create_grant(client, max_uses=1)
    await _set_db_config("open_upload", 1)
    assert (await _share_text(client, grant["code"])).status_code == 200
    assert (await UploadGrant.get(id=grant["id"])).used_count == 0
