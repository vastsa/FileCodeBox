"""Comprehensive tests for Phase 2: Multi-file Parcels, streaming ZIP, and Collect Boxes."""
from __future__ import annotations

import asyncio
import datetime
import io
import json
import socket
import zipfile

import aiohttp
import pytest
from tortoise import connections

from apps.base.migrations import migrations_009
from apps.base.models import CollectBoxes, CollectSubmissions, ParcelItems, Parcels
from apps.base.quota import get_storage_usage
from apps.base.tasks import _cleanup_expired_collect_boxes, _cleanup_expired_parcels
from core import webhooks
from core.settings import settings
from core.storage import StoredDownload, storages
from core.utils import get_now
from core.zip_stream import ZipEntry, sanitize_zip_arcname, stream_zip_entries
from tests.conftest import TEST_ADMIN_PASSWORD


async def _admin_headers(client) -> dict[str, str]:
    login = await client.post("/admin/login", json={"password": TEST_ADMIN_PASSWORD})
    assert login.status_code == 200, login.text
    return {"Authorization": f"Bearer {login.json()['detail']['token']}"}


async def _collect_async_bytes(gen) -> bytes:
    buf = bytearray()
    async for chunk in gen:
        buf.extend(chunk)
    return bytes(buf)


# ─────────────────────── Streaming ZIP ───────────────────────


@pytest.mark.asyncio
async def test_streaming_zip_unicode_dedup_and_zip_slip_guard(tmp_path):
    assert sanitize_zip_arcname("../../etc/passwd") == "etc/passwd"
    assert sanitize_zip_arcname("..\\..\\windows\\system32\\evil.exe") == "windows/system32/evil.exe"
    assert sanitize_zip_arcname("/abs/path/file.txt") == "abs/path/file.txt"
    assert sanitize_zip_arcname("C:\\Users\\a\\doc.pdf") == "Users/a/doc.pdf"
    assert sanitize_zip_arcname("../../../") == "file"

    disk_file = tmp_path / "disk.bin"
    disk_bytes = b"binary-payload-" * 5000
    disk_file.write_bytes(disk_bytes)

    entries = [
        ZipEntry(arcname="报告.txt", text_bytes="中文内容测试".encode("utf-8")),
        ZipEntry(arcname="报告.txt", text_bytes=b"duplicate"),
        ZipEntry(arcname="../../escape/disk.bin", download=StoredDownload(filename="disk.bin", path=str(disk_file), headers={})),
        ZipEntry(arcname="mem.txt", download=StoredDownload(filename="mem.txt", content=b"from-memory", headers={})),
    ]
    archive = await _collect_async_bytes(stream_zip_entries(entries))
    with zipfile.ZipFile(io.BytesIO(archive), "r") as zf:
        assert zf.testzip() is None
        names = zf.namelist()
        assert "报告.txt" in names
        assert "报告 (1).txt" in names
        assert "escape/disk.bin" in names
        assert "mem.txt" in names
        for name in names:
            assert not name.startswith("/")
            assert ".." not in name.split("/")
        assert zf.read("报告.txt").decode("utf-8") == "中文内容测试"
        assert zf.read("报告 (1).txt") == b"duplicate"
        assert zf.read("escape/disk.bin") == disk_bytes
        assert zf.read("mem.txt") == b"from-memory"


# ─────────────────────── Multi-File Parcels ───────────────────────


@pytest.mark.asyncio
async def test_parcel_full_lifecycle_anti_idor_and_streaming_zip(initialized_client):
    init = await initialized_client.post(
        "/parcel/init",
        json={"title": "设计交付", "note": "请先看 README", "expire_value": 1, "expire_style": "day"},
    )
    assert init.status_code == 200, init.text
    parcel_id = init.json()["detail"]["parcel_id"]
    token = init.json()["detail"]["draft_token"]

    # Wrong token rejected (anti-IDOR)
    bad = await initialized_client.post(
        f"/parcel/{parcel_id}/item",
        headers={"X-Parcel-Token": "wrong-token"},
        files={"file": ("a.txt", b"hello", "text/plain")},
    )
    assert bad.status_code == 403

    # Upload 2 files
    up1 = await initialized_client.post(
        f"/parcel/{parcel_id}/item",
        headers={"X-Parcel-Token": token},
        files={"file": ("alpha.txt", b"alpha-content", "text/plain")},
    )
    assert up1.status_code == 200, up1.text
    up2 = await initialized_client.post(
        f"/parcel/{parcel_id}/item",
        headers={"X-Parcel-Token": token},
        files={"file": ("beta.txt", b"beta-content", "text/plain")},
    )
    assert up2.status_code == 200, up2.text

    # Complete parcel
    done = await initialized_client.post(
        f"/parcel/{parcel_id}/complete",
        headers={"X-Parcel-Token": token},
        json={"title": "设计交付", "note": "请先看 README", "expire_value": 1, "expire_style": "count"},
    )
    assert done.status_code == 200, done.text
    code = done.json()["detail"]["code"]

    # Cannot delete published parcel with draft token
    del_pub = await initialized_client.delete(
        f"/parcel/{parcel_id}", headers={"X-Parcel-Token": token}
    )
    assert del_pub.status_code == 409

    # Metadata check does NOT consume usage
    meta = await initialized_client.get(f"/share/metadata/?code={code}")
    assert meta.status_code == 200
    assert meta.json()["detail"]["type"] == "parcel"
    assert meta.json()["detail"]["used_count"] == 0

    # Pickup consumes the 1 allowed count, returns item URLs & zip URL
    sel = await initialized_client.post("/share/select/", json={"code": code})
    assert sel.status_code == 200, sel.text
    detail = sel.json()["detail"]
    assert detail["type"] == "parcel"
    assert detail["note"] == "请先看 README"
    assert len(detail["items"]) == 2

    # Second pickup fails because count=1 was consumed
    sel2 = await initialized_client.post("/share/select/", json={"code": code})
    assert sel2.json()["code"] == 404

    # Both single item and streaming ZIP remain downloadable within the valid token window
    item_dl = await initialized_client.get(detail["items"][0]["download_url"])
    assert item_dl.status_code == 200
    assert item_dl.content == b"alpha-content"
    assert item_dl.headers["x-content-type-options"] == "nosniff"
    assert item_dl.headers["cache-control"] == "no-store"

    zip_dl = await initialized_client.get(detail["zip_url"])
    assert zip_dl.status_code == 200
    assert zip_dl.headers["content-type"].startswith("application/zip")
    with zipfile.ZipFile(io.BytesIO(zip_dl.content), "r") as zf:
        assert zf.testzip() is None
        assert set(zf.namelist()) == {"note.txt", "alpha.txt", "beta.txt"}
        assert zf.read("note.txt").decode("utf-8") == "请先看 README"
        assert zf.read("alpha.txt") == b"alpha-content"
        assert zf.read("beta.txt") == b"beta-content"

    # Tampered key rejected
    tampered = await initialized_client.get(f"/parcel/{code}/zip?key=invalid")
    assert tampered.status_code == 403


@pytest.mark.asyncio
async def test_parcel_cumulative_limit_and_draft_cancel(initialized_client, monkeypatch):
    monkeypatch.setattr(settings, "upload_size", 20)
    init = await initialized_client.post("/parcel/init", json={"expire_value": 1, "expire_style": "day"})
    pid = init.json()["detail"]["parcel_id"]
    token = init.json()["detail"]["draft_token"]

    ok1 = await initialized_client.post(
        f"/parcel/{pid}/item",
        headers={"X-Parcel-Token": token},
        files={"file": ("a.txt", b"123456789012", "text/plain")},
    )
    assert ok1.status_code == 200

    over = await initialized_client.post(
        f"/parcel/{pid}/item",
        headers={"X-Parcel-Token": token},
        files={"file": ("b.txt", b"123456789012", "text/plain")},
    )
    assert over.status_code == 403

    cancel = await initialized_client.delete(f"/parcel/{pid}", headers={"X-Parcel-Token": token})
    assert cancel.status_code == 200
    assert await Parcels.filter(id=pid).exists() is False
    assert await ParcelItems.filter(parcel_id=pid).count() == 0


# ─────────────────────── Reverse Collect Boxes ───────────────────────


class _FakeContent:
    def __init__(self, body: bytes):
        self._body = body

    async def read(self, n: int = -1) -> bytes:
        return self._body if n < 0 else self._body[:n]


class _FakeResponse:
    def __init__(self, status: int = 200):
        self.status = status
        self.content = _FakeContent(b"ok")

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False


class _FakeSession:
    def __init__(self, captured: list[dict], **kwargs):
        self._captured = captured

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False

    def post(self, url, *, data=None, headers=None, allow_redirects=True):
        self._captured.append({"url": url, "data": data, "headers": dict(headers or {})})
        return _FakeResponse(200)


@pytest.mark.asyncio
async def test_collect_box_isolation_webhook_toggle_and_delete(initialized_client, monkeypatch):
    captured: list[dict] = []

    def _fake_dns(host, port, *args, **kwargs):
        if host == "hooks.example.com":
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 0))]
        raise socket.gaierror("not mocked")

    monkeypatch.setattr(socket, "getaddrinfo", _fake_dns)
    monkeypatch.setattr(aiohttp, "ClientSession", lambda **kw: _FakeSession(captured, **kw))
    monkeypatch.setattr(settings, "webhook_enabled", 1)
    monkeypatch.setattr(settings, "webhook_url", "https://hooks.example.com/fcb")
    monkeypatch.setattr(settings, "webhook_format", "json")
    monkeypatch.setattr(settings, "webhook_events", ["collect.submitted"])

    created = await initialized_client.post(
        "/collect/create",
        json={
            "title": "收集报错日志",
            "description": "请上传 .txt 日志",
            "max_files": 5,
            "allowed_exts": [".txt"],
            "expire_value": 1,
            "expire_style": "day",
        },
    )
    assert created.status_code == 200, created.text
    drop_code = created.json()["detail"]["drop_code"]
    manage_token = created.json()["detail"]["manage_token"]

    # Unified pickup routes drop_code to public collect_box card ONLY (no submissions)
    sel = await initialized_client.post("/share/select/", json={"code": drop_code})
    assert sel.status_code == 200
    assert sel.json()["detail"]["type"] == "collect_box"
    assert "submissions" not in sel.json()["detail"]

    # Public info endpoint is strictly write-isolated
    pub_info = await initialized_client.get(f"/collect/{drop_code}")
    assert pub_info.status_code == 200
    assert "submissions" not in pub_info.json()["detail"]
    assert "manage_token" not in pub_info.json()["detail"]

    # Disallowed extension rejected by box policy
    bad_ext = await initialized_client.post(
        f"/collect/{drop_code}/submit",
        files={"file": ("evil.bin", b"\x00\x01\x02", "application/octet-stream")},
    )
    assert bad_ext.status_code == 403

    # Submit file & secret text
    sub_file = await initialized_client.post(
        f"/collect/{drop_code}/submit",
        files={"file": ("app.txt", b"log-line-1", "text/plain")},
        data={"sender_note": "Alice"},
    )
    assert sub_file.status_code == 200, sub_file.text

    secret_text = "CONFIDENTIAL_COLLECT_TEXT_BODY"
    sub_text = await initialized_client.post(
        f"/collect/{drop_code}/submit",
        data={"text": secret_text, "sender_note": "Bob"},
    )
    assert sub_text.status_code == 200, sub_text.text

    if webhooks._pending_tasks:
        await asyncio.gather(*list(webhooks._pending_tasks))
    assert len(captured) == 2
    for req in captured:
        payload = json.loads(req["data"].decode("utf-8"))
        assert payload["event"] == "collect.submitted"
        assert secret_text.encode("utf-8") not in req["data"]

    # Invalid manage token returns 404
    bad_mgr = await initialized_client.get(
        "/collect/manage/info", headers={"X-Collect-Token": "nope"}
    )
    assert bad_mgr.status_code == 404

    # Owner view lists both submissions
    mgr = await initialized_client.get(
        "/collect/manage/info", headers={"X-Collect-Token": manage_token}
    )
    assert mgr.status_code == 200
    assert mgr.headers["cache-control"] == "no-store"
    subs = mgr.json()["detail"]["submissions"]
    assert len(subs) == 2

    # Owner ZIP download contains both submissions
    z = await initialized_client.get(mgr.json()["detail"]["zip_url"])
    assert z.status_code == 200
    with zipfile.ZipFile(io.BytesIO(z.content), "r") as zf:
        assert zf.testzip() is None
        assert len(zf.namelist()) == 2

    # Closing box blocks further submissions
    tog = await initialized_client.post(
        "/collect/manage/toggle",
        headers={"X-Collect-Token": manage_token},
        json={"is_closed": True},
    )
    assert tog.status_code == 200
    assert tog.json()["detail"]["is_closed"] is True
    blocked = await initialized_client.post(
        f"/collect/{drop_code}/submit", data={"text": "too late"}
    )
    assert blocked.status_code == 409

    # Storage quota accounts for collect submissions
    usage = await get_storage_usage()
    assert usage["used"] >= len(b"log-line-1") + len(secret_text.encode("utf-8"))

    # Owner delete removes DB records
    rm = await initialized_client.delete(
        "/collect/manage", headers={"X-Collect-Token": manage_token}
    )
    assert rm.status_code == 200
    assert await CollectBoxes.filter(drop_code=drop_code).exists() is False
    assert await CollectSubmissions.all().count() == 0


@pytest.mark.asyncio
async def test_collect_box_atomic_max_files_race(initialized_client):
    created = await initialized_client.post(
        "/collect/create",
        json={"title": "限1份", "max_files": 1, "expire_value": 1, "expire_style": "day"},
    )
    drop_code = created.json()["detail"]["drop_code"]

    responses = await asyncio.gather(
        initialized_client.post(f"/collect/{drop_code}/submit", data={"text": "one"}),
        initialized_client.post(f"/collect/{drop_code}/submit", data={"text": "two"}),
        initialized_client.post(f"/collect/{drop_code}/submit", data={"text": "three"}),
    )
    statuses = sorted(r.status_code for r in responses)
    assert statuses == [200, 409, 409]


# ─────────────────────── Cleanup, Admin & Migration ───────────────────────


@pytest.mark.asyncio
async def test_cleanup_admin_moderation_and_migration_idempotent(initialized_client):
    # Migration runs idempotently
    await migrations_009.migrate()
    await migrations_009.migrate()

    # Create expired ready parcel and stale draft parcel
    past = await get_now() - datetime.timedelta(hours=2)
    p_exp = await Parcels.create(
        code="PEXP1", title="old", status="ready", expired_at=past, expired_count=-1, file_count=0, total_size=0
    )
    p_draft = await Parcels.create(
        code="draft:stale", title="stale", status="draft", expired_at=None, expired_count=-1, file_count=0, total_size=0
    )
    conn = connections.get("default")
    await conn.execute_query(
        "UPDATE parcels SET created_at = ? WHERE id = ?",
        [(await get_now() - datetime.timedelta(hours=48)).isoformat(" "), p_draft.id],
    )
    b_exp = await CollectBoxes.create(
        drop_code="BEXP1", manage_token_hash="h" * 64, title="old-box", expires_at=past
    )

    storage = storages[settings.file_storage]()
    await _cleanup_expired_parcels(storage)
    await _cleanup_expired_collect_boxes(storage)
    assert await Parcels.filter(id=p_exp.id).exists() is False
    assert await Parcels.filter(id=p_draft.id).exists() is False
    assert await CollectBoxes.filter(id=b_exp.id).exists() is False

    # Admin moderation endpoints
    p_live = await Parcels.create(
        code="PLIVE", title="live", status="ready", expired_at=None, expired_count=-1, file_count=0, total_size=0
    )
    b_live = await CollectBoxes.create(
        drop_code="BLIVE", manage_token_hash="m" * 64, title="live-box", expires_at=None
    )
    headers = await _admin_headers(initialized_client)

    pl = await initialized_client.get("/admin/parcel/list", headers=headers)
    assert pl.status_code == 200
    assert any(row["code"] == "PLIVE" for row in pl.json()["detail"]["data"])

    cl = await initialized_client.get("/admin/collect/list", headers=headers)
    assert cl.status_code == 200
    assert all("manage_token_hash" not in row for row in cl.json()["detail"]["data"])
    assert any(row["drop_code"] == "BLIVE" for row in cl.json()["detail"]["data"])

    tog = await initialized_client.post("/admin/collect/toggle", headers=headers, json={"id": b_live.id})
    assert tog.status_code == 200 and tog.json()["detail"]["is_closed"] is True

    dp = await initialized_client.request("DELETE", "/admin/parcel/delete", headers=headers, json={"id": p_live.id})
    assert dp.status_code == 200
    dc = await initialized_client.request("DELETE", "/admin/collect/delete", headers=headers, json={"id": b_live.id})
    assert dc.status_code == 200
    assert await Parcels.filter(id=p_live.id).exists() is False
    assert await CollectBoxes.filter(id=b_live.id).exists() is False
