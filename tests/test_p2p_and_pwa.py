"""Tests for Phase 5: P2P SSE+POST signaling, fallback, ICE validation, and PWA Share Target."""
from __future__ import annotations

import json
import time

import pytest

from apps.base import pages
from apps.base.p2p import MAX_SIGNAL_BYTES, MAX_SIGNALS_PER_ROOM, p2p_manager
from core.settings import settings
from tests.conftest import TEST_ADMIN_PASSWORD


async def _admin_headers(client) -> dict[str, str]:
    login = await client.post("/admin/login", json={"password": TEST_ADMIN_PASSWORD})
    assert login.status_code == 200, login.text
    return {"Authorization": f"Bearer {login.json()['detail']['token']}"}


@pytest.fixture(autouse=True)
def _clean_p2p_rooms():
    p2p_manager.clear_all()
    yield
    p2p_manager.clear_all()


@pytest.mark.asyncio
async def test_p2p_room_lifecycle_auth_signals_and_fallback(initialized_client, monkeypatch):
    # Disabled toggle rejects room creation
    monkeypatch.setattr(settings, "p2p_enabled", 0)
    disabled = await initialized_client.post(
        "/p2p/room", json={"files": [{"name": "a.bin", "size": 12}]}
    )
    assert disabled.status_code == 403
    monkeypatch.setattr(settings, "p2p_enabled", 1)

    # open_upload=0 blocks guest and allows admin
    monkeypatch.setattr(settings, "open_upload", 0)
    guest = await initialized_client.post(
        "/p2p/room", json={"files": [{"name": "a.bin", "size": 12}]}
    )
    assert guest.status_code == 403
    monkeypatch.setattr(settings, "open_upload", 1)

    # Create room with traversal filename (must be sanitized)
    created = await initialized_client.post(
        "/p2p/room",
        json={"files": [{"name": "../../etc/secret.pdf", "size": 1024, "type": "application/pdf"}]},
    )
    assert created.status_code == 200, created.text
    info = created.json()["detail"]
    code = info["code"]
    sender_token = info["sender_token"]
    assert isinstance(info["ice_servers"], list)

    room = p2p_manager.get_room(code)
    assert room is not None
    assert ".." not in room.files[0]["name"]
    assert "/" not in room.files[0]["name"]

    # Unified pickup / metadata recognizes P2P room
    meta = await initialized_client.get(f"/share/metadata/?code={code}")
    assert meta.status_code == 200
    assert meta.json()["detail"]["type"] == "p2p"

    sel = await initialized_client.post("/share/select/", json={"code": code})
    assert sel.status_code == 200
    assert sel.json()["detail"]["type"] == "p2p"
    assert sel.json()["detail"]["p2p_state"] == "waiting"

    # Receiver joins
    joined = await initialized_client.post(f"/p2p/room/{code.lower()}/join")
    assert joined.status_code == 200, joined.text
    recv_token = joined.json()["detail"]["receiver_token"]
    assert joined.json()["detail"]["mode"] == "p2p"

    # Sender received peer_joined event
    sender_ev = room.sender_queue.get_nowait()
    assert sender_ev["type"] == "peer_joined"

    # Concurrent second receiver gets 409
    second = await initialized_client.post(f"/p2p/room/{code}/join")
    assert second.status_code == 409

    # Wrong token rejected
    bad_sig = await initialized_client.post(
        f"/p2p/room/{code}/signal",
        headers={"X-P2P-Token": "invalid"},
        json={"type": "offer", "payload": {"sdp": "x"}},
    )
    assert bad_sig.status_code == 403

    # Receiver cannot call sender-only fallback or delete
    bad_fb = await initialized_client.post(
        f"/p2p/room/{code}/fallback",
        headers={"X-P2P-Token": recv_token},
        json={"fallback_code": "NOPE"},
    )
    assert bad_fb.status_code == 403
    bad_del = await initialized_client.delete(
        f"/p2p/room/{code}", headers={"X-P2P-Token": recv_token}
    )
    assert bad_del.status_code == 403

    # Valid signal forwards strictly to opposite peer
    sig_ok = await initialized_client.post(
        f"/p2p/room/{code}/signal",
        headers={"X-P2P-Token": sender_token},
        json={"type": "offer", "payload": {"sdp": "fake-offer"}},
    )
    assert sig_ok.status_code == 200
    recv_ev = room.receiver_queue.get_nowait()
    assert recv_ev["type"] == "offer"
    assert recv_ev["from"] == "sender"
    assert recv_ev["payload"]["sdp"] == "fake-offer"

    # Oversized signal returns 413
    huge = await initialized_client.post(
        f"/p2p/room/{code}/signal",
        headers={"X-P2P-Token": sender_token},
        json={"type": "ice", "payload": {"pad": "x" * (MAX_SIGNAL_BYTES + 100)}},
    )
    assert huge.status_code == 413

    # Fallback rejects nonexistent code
    no_fb = await initialized_client.post(
        f"/p2p/room/{code}/fallback",
        headers={"X-P2P-Token": sender_token},
        json={"fallback_code": "MISSING999"},
    )
    assert no_fb.status_code == 404

    # Real fallback share notifies receiver & turns room join into fallback redirect
    stashed = await initialized_client.post(
        "/share/text/",
        data={"text": "fallback payload", "expire_value": 1, "expire_style": "day"},
    )
    fb_code = stashed.json()["detail"]["code"]
    fb = await initialized_client.post(
        f"/p2p/room/{code}/fallback",
        headers={"X-P2P-Token": sender_token},
        json={"fallback_code": fb_code},
    )
    assert fb.status_code == 200
    fb_ev = room.receiver_queue.get_nowait()
    assert fb_ev["type"] == "fallback_ready"
    assert fb_ev["fallback_code"] == fb_code

    rejoin = await initialized_client.post(f"/p2p/room/{code}/join")
    assert rejoin.status_code == 200
    assert rejoin.json()["detail"]["mode"] == "fallback"
    assert rejoin.json()["detail"]["fallback_code"] == fb_code

    # Sender closes room cleanly
    closed = await initialized_client.delete(
        f"/p2p/room/{code}", headers={"X-P2P-Token": sender_token}
    )
    assert closed.status_code == 200
    assert p2p_manager.get_room(code) is None


@pytest.mark.asyncio
async def test_p2p_signal_flood_limit_and_expiry_cleanup(initialized_client):
    created = await initialized_client.post(
        "/p2p/room", json={"files": [{"name": "flood.bin", "size": 1}]}
    )
    code = created.json()["detail"]["code"]
    token = created.json()["detail"]["sender_token"]

    room = p2p_manager.get_room(code)
    assert room is not None
    room.signal_count = MAX_SIGNALS_PER_ROOM

    flood = await initialized_client.post(
        f"/p2p/room/{code}/signal",
        headers={"X-P2P-Token": token},
        json={"type": "ice", "payload": {}},
    )
    assert flood.status_code == 429

    # Expiry cleanup removes stale rooms
    room.expires_at = time.monotonic() - 1
    assert p2p_manager.cleanup_expired() == 1
    assert p2p_manager.get_room(code) is None


@pytest.mark.asyncio
async def test_p2p_ice_server_validation(initialized_client):
    headers = await _admin_headers(initialized_client)
    bad = await initialized_client.patch(
        "/admin/config/update",
        headers=headers,
        json={"p2p_ice_servers": ["http://evil.example.com"]},
    )
    assert bad.status_code == 400

    ok = await initialized_client.patch(
        "/admin/config/update",
        headers=headers,
        json={"p2p_ice_servers": ["stun:stun.example.com:3478", "turns:turn.example.com:5349"]},
    )
    assert ok.status_code == 200, ok.text


@pytest.mark.asyncio
async def test_pwa_manifest_sw_and_share_target_routes(initialized_client, tmp_path, monkeypatch):
    manifest_res = await initialized_client.get("/manifest.webmanifest")
    assert manifest_res.status_code == 200
    assert "application/manifest+json" in manifest_res.headers["content-type"]
    data = json.loads(manifest_res.text)
    assert data["start_url"] == "/"
    assert data["share_target"]["action"] == "/share-target"
    assert data["share_target"]["method"] == "POST"

    # SW served from active theme root with Service-Worker-Allowed header
    monkeypatch.setattr(pages, "BASE_DIR", tmp_path)
    theme_dir = tmp_path / "themes" / "2026"
    theme_dir.mkdir(parents=True)
    (theme_dir / "sw.js").write_text("self.addEventListener('install', () => {});", encoding="utf-8")
    monkeypatch.setattr(settings, "themes_select", "themes/2026")

    sw_res = await initialized_client.get("/sw.js")
    assert sw_res.status_code == 200
    assert "javascript" in sw_res.headers["content-type"]
    assert sw_res.headers["service-worker-allowed"] == "/"
    assert sw_res.headers["cache-control"] == "no-cache"

    # Share target fallback redirects cleanly to /#/send
    st_res = await initialized_client.post("/share-target", follow_redirects=False)
    assert st_res.status_code == 303
    assert st_res.headers["location"] == "/#/send"

    # Unknown /p2p/* path never falls back to SPA HTML
    missing = await initialized_client.get("/p2p/unknown", headers={"Accept": "text/html"})
    assert missing.status_code == 404
    assert "text/html" not in missing.headers.get("content-type", "")
