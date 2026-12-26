"""Tests for Phase 3 (MCP 2.0) and Phase 4 (Zero-Knowledge E2EE & Burn-After-Reading)."""
from __future__ import annotations

import asyncio
import base64
import json

import pytest

from apps.base.migrations import migrations_010
from apps.base.models import FileCodes
from core.settings import settings
from tests.conftest import TEST_ADMIN_PASSWORD

_SAMPLE_ENC_META = json.dumps(
    {
        "v": 1,
        "alg": "AES-256-GCM",
        "kdf": "none",
        "chunk_size": 4194304,
        "meta_iv": "AAAAAAAAAAAAAAAA",
        "meta_ct": "BBBB",
        "base_nonce": "CCCCCCCCCCCCCCCC",
        "chunks": 1,
    }
)


async def _admin_headers(client) -> dict[str, str]:
    login = await client.post("/admin/login", json={"password": TEST_ADMIN_PASSWORD})
    assert login.status_code == 200, login.text
    return {"Authorization": f"Bearer {login.json()['detail']['token']}"}


async def _mcp_call(client, name: str, arguments: dict, headers: dict | None = None):
    return await client.post(
        "/mcp",
        headers=headers or {},
        json={
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": name, "arguments": arguments},
        },
    )


# ─────────────────────── MCP 2.0 Tests ───────────────────────


@pytest.mark.asyncio
async def test_mcp2_pickup_code_text_file_parcel_and_e2ee_refusal(initialized_client, monkeypatch):
    # Share text & pick it up via MCP
    created = await _mcp_call(initialized_client, "share_text", {"text": "agent hello"})
    assert created.status_code == 200
    code = created.json()["result"]["structuredContent"]["code"]

    picked = await _mcp_call(initialized_client, "pickup_code", {"code": code})
    assert picked.status_code == 200
    sc = picked.json()["result"]["structuredContent"]
    assert sc["type"] == "text"
    assert sc["content"] == "agent hello"

    # Disabled toggle rejects pickup_code
    monkeypatch.setattr(settings, "mcp_allow_pickup", 0)
    blocked = await _mcp_call(initialized_client, "pickup_code", {"code": code})
    assert blocked.status_code == 403
    monkeypatch.setattr(settings, "mcp_allow_pickup", 1)

    # Share file & pick up with text preview + base64
    f_b64 = base64.b64encode(b"print('hi')\n").decode("ascii")
    f_res = await _mcp_call(
        initialized_client,
        "share_file",
        {"filename": "hi.py", "content_base64": f_b64, "content_type": "text/plain"},
    )
    f_code = f_res.json()["result"]["structuredContent"]["code"]
    f_pick = await _mcp_call(
        initialized_client,
        "pickup_code",
        {"code": f_code, "include_binary_base64": True},
    )
    f_sc = f_pick.json()["result"]["structuredContent"]
    assert f_sc["type"] == "file"
    assert "print('hi')" in f_sc["text_preview"]
    assert f_sc["content_base64"] == f_b64

    # Share parcel & pick up via MCP
    p_res = await _mcp_call(
        initialized_client,
        "share_parcel",
        {
            "title": "Report",
            "note": "Summary attached",
            "items": [
                {"filename": "report.md", "text": "# Hello"},
                {"filename": "data.csv", "text": "a,b\n1,2"},
            ],
        },
    )
    assert p_res.status_code == 200
    p_code = p_res.json()["result"]["structuredContent"]["code"]
    p_pick = await _mcp_call(initialized_client, "pickup_code", {"code": p_code})
    p_sc = p_pick.json()["result"]["structuredContent"]
    assert p_sc["type"] == "parcel"
    assert p_sc["file_count"] == 2
    assert p_sc["note"] == "Summary attached"

    # E2EE share refused without returning ciphertext or consuming usage
    enc_res = await initialized_client.post(
        "/share/text/",
        data={
            "text": "BASE64_CIPHERTEXT_ONLY",
            "expire_value": 1,
            "expire_style": "count",
            "is_encrypted": "true",
            "enc_meta": _SAMPLE_ENC_META,
        },
    )
    assert enc_res.status_code == 200, enc_res.text
    enc_code = enc_res.json()["detail"]["code"]
    enc_pick = await _mcp_call(initialized_client, "pickup_code", {"code": enc_code})
    enc_sc = enc_pick.json()["result"]["structuredContent"]
    assert enc_sc["is_encrypted"] is True
    assert "BASE64_CIPHERTEXT_ONLY" not in json.dumps(enc_sc)
    row = await FileCodes.filter(code=enc_code).first()
    assert row is not None and row.used_count == 0


@pytest.mark.asyncio
async def test_mcp2_hitl_drop_slot_long_poll_wakeup(initialized_client):
    slot_res = await _mcp_call(
        initialized_client,
        "create_drop_slot",
        {"title": "Need crash log", "max_files": 1, "expire_minutes": 15},
    )
    assert slot_res.status_code == 200
    slot = slot_res.json()["result"]["structuredContent"]
    drop_code = slot["drop_code"]
    manage_token = slot["manage_token"]

    async def _delayed_drop():
        await asyncio.sleep(0.15)
        r = await initialized_client.post(
            f"/collect/{drop_code}/submit",
            data={"text": "Traceback: demo", "sender_note": "User"},
        )
        assert r.status_code == 200

    wait_task = asyncio.create_task(
        _mcp_call(
            initialized_client,
            "check_drop_slot",
            {"manage_token": manage_token, "wait_seconds": 5},
        )
    )
    drop_task = asyncio.create_task(_delayed_drop())
    check_res, _ = await asyncio.gather(wait_task, drop_task)

    assert check_res.status_code == 200
    sc = check_res.json()["result"]["structuredContent"]
    assert sc["submitted_count"] == 1
    assert sc["submissions"][0]["text"] == "Traceback: demo"


@pytest.mark.asyncio
async def test_mcp2_upload_ticket_single_use_and_private_mode(initialized_client, monkeypatch):
    monkeypatch.setattr(settings, "open_upload", 0)
    headers = await _admin_headers(initialized_client)

    ticket_res = await _mcp_call(
        initialized_client,
        "create_upload_ticket",
        {"filename": "big.txt", "expire_value": 1, "expire_style": "day"},
        headers=headers,
    )
    assert ticket_res.status_code == 200
    sc = ticket_res.json()["result"]["structuredContent"]
    upload_path = f"/mcp/upload/{sc['ticket']}"

    # Upload works WITHOUT admin Bearer header thanks to single-use ticket
    up = await initialized_client.put(upload_path, content=b"streamed via ticket")
    assert up.status_code == 200, up.text
    code = up.json()["code"]

    # Replay fails with 404
    replay = await initialized_client.put(upload_path, content=b"replay")
    assert replay.status_code == 404

    # Verify uploaded content readable
    raw = await initialized_client.get(f"/raw/{code}")
    assert raw.status_code == 200 and raw.text == "streamed via ticket"
    monkeypatch.setattr(settings, "open_upload", 1)


# ─────────────────────── E2EE & Burn-After-Reading Tests ───────────────────────


@pytest.mark.asyncio
async def test_e2ee_validation_admin_block_and_burn_after_reading(initialized_client):
    # Idempotent migration 010
    await migrations_010.migrate()
    await migrations_010.migrate()

    # Invalid enc_meta rejected
    bad_meta = await initialized_client.post(
        "/share/text/",
        data={
            "text": "cipher",
            "expire_value": 1,
            "expire_style": "day",
            "is_encrypted": "true",
            "enc_meta": '{"v":99}',
        },
    )
    assert bad_meta.status_code == 400

    # E2EE + burn_after_view text share
    t_res = await initialized_client.post(
        "/share/text/",
        data={
            "text": "OPAQUE_CIPHERTEXT_TEXT",
            "expire_value": 7,
            "expire_style": "day",
            "is_encrypted": "true",
            "enc_meta": _SAMPLE_ENC_META,
            "burn_after_view": "true",
        },
    )
    assert t_res.status_code == 200, t_res.text
    t_code = t_res.json()["detail"]["code"]
    t_row = await FileCodes.filter(code=t_code).first()
    assert t_row is not None
    assert t_row.is_encrypted is True
    assert t_row.burn_after_view is True
    assert t_row.expired_count == 1

    # Admin preview refuses encrypted content
    headers = await _admin_headers(initialized_client)
    prev = await initialized_client.get(f"/admin/file/preview?id={t_row.id}", headers=headers)
    assert prev.status_code == 400

    # Select returns ciphertext with no-store AND immediately burns DB row
    sel = await initialized_client.post("/share/select/", json={"code": t_code})
    assert sel.status_code == 200
    assert sel.headers["cache-control"] == "no-store"
    assert sel.json()["detail"]["content"] == "OPAQUE_CIPHERTEXT_TEXT"
    assert await FileCodes.filter(code=t_code).exists() is False

    # E2EE + burn_after_view file share masks filename on server
    f_res = await initialized_client.post(
        "/share/file/",
        data={
            "expire_value": 7,
            "expire_style": "day",
            "is_encrypted": "true",
            "enc_meta": _SAMPLE_ENC_META,
            "burn_after_view": "true",
        },
        files={"file": ("top-secret-passport.pdf", b"\xde\xad\xbe\xef" * 10, "application/pdf")},
    )
    assert f_res.status_code == 200, f_res.text
    f_code = f_res.json()["detail"]["code"]
    f_row = await FileCodes.filter(code=f_code).first()
    assert f_row is not None
    assert "passport" not in (f_row.prefix + f_row.suffix)
    assert f_row.uuid_file_name == "encrypted.fcbenc"

    # Select returns proxy download URL with no-store
    f_sel = await initialized_client.post("/share/select/", json={"code": f_code})
    assert f_sel.status_code == 200
    assert f_sel.headers["cache-control"] == "no-store"
    dl_url = f_sel.json()["detail"]["download_url"]
    assert dl_url.startswith("/share/download?")

    # Download streams ciphertext with no-store and burns row via background task
    dl_res = await initialized_client.get(dl_url)
    assert dl_res.status_code == 200
    assert dl_res.headers["cache-control"] == "no-store"
    assert dl_res.headers["x-content-type-options"] == "nosniff"
    assert dl_res.content == b"\xde\xad\xbe\xef" * 10
    assert await FileCodes.filter(code=f_code).exists() is False
