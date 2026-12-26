"""Tests for Phase 1: CLI/curl upload & raw pickup + SSRF-hardened webhooks."""
from __future__ import annotations

import hashlib
import hmac
import json
import socket

import aiohttp
import pytest

from apps.base.models import FileCodes
from core import security, webhooks
from core.settings import settings
from tests.conftest import TEST_ADMIN_PASSWORD


async def _admin_headers(client) -> dict[str, str]:
    login = await client.post("/admin/login", json={"password": TEST_ADMIN_PASSWORD})
    assert login.status_code == 200, login.text
    return {"Authorization": f"Bearer {login.json()['detail']['token']}"}


# ─────────────────────── CLI Upload & Raw Pickup ───────────────────────


@pytest.mark.asyncio
async def test_cli_put_upload_formats_and_raw_pickup(initialized_client):
    # curl User-Agent gets crisp plain-text response
    res = await initialized_client.put(
        "/upload/hello.txt",
        content=b"hello from curl\n",
        headers={"User-Agent": "curl/8.7.1", "Content-Type": "text/plain"},
    )
    assert res.status_code == 200, res.text
    assert res.headers["content-type"].startswith("text/plain")
    lines = dict(line.split(":", 1) for line in res.text.strip().splitlines())
    code = lines["Code"].strip()
    assert code
    assert f"/raw/{code}" in lines["Raw"]
    assert "curl -fJLO" in lines["Get"]

    # Raw pickup returns file with attachment + nosniff
    raw = await initialized_client.get(f"/raw/{code}")
    assert raw.status_code == 200
    assert raw.content == b"hello from curl\n"
    assert raw.headers["x-content-type-options"] == "nosniff"
    assert "attachment" in raw.headers.get("content-disposition", "").lower()

    # Accept: application/json returns structured APIResponse
    json_res = await initialized_client.put(
        "/upload/note.txt",
        content=b"json format test",
        headers={"User-Agent": "curl/8.7.1", "Accept": "application/json"},
    )
    assert json_res.status_code == 200, json_res.text
    detail = json_res.json()["detail"]
    assert detail["code"]
    assert detail["kind"] == "file"
    assert detail["raw_url"].endswith(f"/raw/{detail['code']}")

    # Explicit ?format=code returns bare code + newline
    code_res = await initialized_client.put(
        "/upload/bare.txt?format=code",
        content=b"bare code",
        headers={"User-Agent": "Mozilla/5.0"},
    )
    assert code_res.status_code == 200
    bare_code = code_res.text.strip()
    assert bare_code and "\n" not in bare_code


@pytest.mark.asyncio
async def test_cli_post_stdin_text_binary_and_multipart(initialized_client):
    # UTF-8 raw stdin without filename becomes a text share
    text_res = await initialized_client.post(
        "/upload?format=json",
        content="你好，终端管道测试".encode("utf-8"),
        headers={"Content-Type": "text/plain"},
    )
    assert text_res.status_code == 200, text_res.text
    t_detail = text_res.json()["detail"]
    assert t_detail["kind"] == "text"
    raw_text = await initialized_client.get(f"/raw/{t_detail['code']}")
    assert raw_text.status_code == 200
    assert raw_text.text == "你好，终端管道测试"
    assert raw_text.headers["x-content-type-options"] == "nosniff"
    assert raw_text.headers["cache-control"] == "no-store"
    assert raw_text.headers["content-type"].startswith("text/plain")

    # Binary bytes with NUL become a file share
    bin_res = await initialized_client.post(
        "/upload?format=json",
        content=b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR",
        headers={"Content-Type": "application/octet-stream"},
    )
    assert bin_res.status_code == 200, bin_res.text
    assert bin_res.json()["detail"]["kind"] == "file"

    # Multipart file & text forms
    mp_file = await initialized_client.post(
        "/upload?format=json",
        files={"file": ("report.txt", b"multipart content", "text/plain")},
    )
    assert mp_file.status_code == 200, mp_file.text
    assert mp_file.json()["detail"]["kind"] == "file"

    mp_text = await initialized_client.post(
        "/upload?format=json",
        data={"text": "multipart text note"},
    )
    assert mp_text.status_code == 200, mp_text.text
    assert mp_text.json()["detail"]["kind"] == "text"


@pytest.mark.asyncio
async def test_cli_raw_count_decrement_and_exhaustion(initialized_client):
    res = await initialized_client.post(
        "/upload?format=json",
        content=b"one-time secret",
        headers={
            "Content-Type": "text/plain",
            "X-FCB-Expire-Style": "count",
            "X-FCB-Expire-Value": "1",
        },
    )
    assert res.status_code == 200, res.text
    code = res.json()["detail"]["code"]

    first = await initialized_client.get(f"/raw/{code}", headers={"User-Agent": "curl/8.7.1"})
    assert first.status_code == 200
    assert first.text == "one-time secret"

    second = await initialized_client.get(f"/raw/{code}", headers={"User-Agent": "curl/8.7.1"})
    assert second.status_code == 404
    assert second.headers["content-type"].startswith("text/plain")


@pytest.mark.asyncio
async def test_cli_security_auth_size_type_traversal_and_no_spa_fallback(
    initialized_client, monkeypatch
):
    # URL-encoded path traversal filename and header must be sanitized to leaf name
    trav = await initialized_client.put(
        "/upload/%2e%2e%2f%2e%2e%2fetc%2fpasswd.txt?format=json",
        content=b"safe payload",
    )
    assert trav.status_code == 200, trav.text
    row = await FileCodes.filter(code=trav.json()["detail"]["code"]).first()
    assert row is not None
    assert ".." not in row.prefix
    assert "/" not in row.prefix
    assert row.prefix == "passwd"

    trav_hdr = await initialized_client.put(
        "/upload?format=json",
        content=b"safe header payload",
        headers={"X-FCB-Filename": "../../secret/notes.txt"},
    )
    assert trav_hdr.status_code == 200, trav_hdr.text
    row2 = await FileCodes.filter(code=trav_hdr.json()["detail"]["code"]).first()
    assert row2 is not None
    assert row2.prefix == "notes"

    # Oversized body returns 413
    monkeypatch.setattr(settings, "upload_size", 32)
    too_big = await initialized_client.put("/upload/big.bin", content=b"x" * 64)
    assert too_big.status_code == 413
    monkeypatch.setattr(settings, "upload_size", 10 * 1024 * 1024)

    # Disallowed extension rejected
    monkeypatch.setattr(settings, "allowed_file_types", [".txt"])
    bad_ext = await initialized_client.put("/upload/evil.exe", content=b"MZ\x90\x00")
    assert bad_ext.status_code in (400, 403, 415)
    monkeypatch.setattr(settings, "allowed_file_types", ["*"])

    # Empty body rejected
    empty = await initialized_client.put("/upload/empty.txt", content=b"")
    assert empty.status_code == 400

    # open_upload=0 blocks guest and allows admin Bearer token
    monkeypatch.setattr(settings, "open_upload", 0)
    denied = await initialized_client.put("/upload/a.txt", content=b"nope")
    assert denied.status_code == 403
    headers = await _admin_headers(initialized_client)
    allowed = await initialized_client.put(
        "/upload/a.txt?format=json", content=b"ok", headers=headers
    )
    assert allowed.status_code == 200, allowed.text
    monkeypatch.setattr(settings, "open_upload", 1)

    # Missing /raw/* and /upload/* must NOT fall back to SPA HTML even with Accept: text/html
    raw_missing = await initialized_client.get("/raw/DOESNOTEXIST", headers={"Accept": "text/html"})
    assert raw_missing.status_code == 404
    assert "text/html" not in raw_missing.headers.get("content-type", "")

    upload_get = await initialized_client.get("/upload/sub/missing", headers={"Accept": "text/html"})
    assert upload_get.status_code in (404, 405)
    assert "text/html" not in upload_get.headers.get("content-type", "")

    from apps.base import pages

    assert pages._is_non_spa_path("/upload/file.bin") is True
    assert pages._is_non_spa_path("/raw/ABC12") is True


# ─────────────────────── Webhook SSRF & Security ───────────────────────


@pytest.mark.parametrize(
    "bad_url",
    [
        "http://127.0.0.1/hook",
        "http://localhost:8080/hook",
        "http://169.254.169.254/latest/meta-data/",
        "http://10.0.0.1/hook",
        "http://192.168.1.10/hook",
        "http://172.16.0.1/hook",
        "http://[::1]/hook",
        "http://myservice.internal/hook",
        "http://printer.local/hook",
        "file:///etc/passwd",
        "ftp://example.com/hook",
        "https://user:pass@example.com/hook",
        "https://example.com/has space",
    ],
)
def test_validate_webhook_url_blocks_ssrf_and_bad_schemes(bad_url):
    with pytest.raises(ValueError):
        security.validate_webhook_url(bad_url, allow_private=False)


def test_validate_webhook_url_private_opt_in_and_dns_fail_closed(monkeypatch):
    # Private IP allowed only when explicitly opted in
    assert (
        security.validate_webhook_url("http://192.168.1.20:8080/hook", allow_private=True)
        == "http://192.168.1.20:8080/hook"
    )
    # Credentials still blocked even with allow_private=True
    with pytest.raises(ValueError):
        security.validate_webhook_url("http://user:pw@192.168.1.20/hook", allow_private=True)

    # DNS failure fails closed when resolve_dns=True
    def _fail(*args, **kwargs):
        raise socket.gaierror("boom")

    monkeypatch.setattr(socket, "getaddrinfo", _fail)
    with pytest.raises(ValueError):
        security.validate_webhook_url(
            "https://unresolvable.example/hook", allow_private=False, resolve_dns=True
        )


def test_detect_webhook_format_and_signature():
    assert webhooks.detect_webhook_format("https://open.feishu.cn/open-apis/bot/v2/hook/abc") == "feishu"
    assert webhooks.detect_webhook_format("https://oapi.dingtalk.com/robot/send?access_token=x") == "dingtalk"
    assert webhooks.detect_webhook_format("https://api.day.app/devicekey") == "bark"
    assert webhooks.detect_webhook_format("https://hooks.example.com/fcb") == "json"
    assert webhooks.detect_webhook_format("https://hooks.example.com/fcb", "bark") == "bark"

    sig = webhooks.sign_webhook_payload("topsecret", "1700000000", b'{"a":1}')
    expected = "sha256=" + hmac.new(
        b"topsecret", b'1700000000.{"a":1}', hashlib.sha256
    ).hexdigest()
    assert sig == expected


@pytest.mark.asyncio
async def test_webhook_config_secret_redaction_and_validation(initialized_client, monkeypatch):
    # Deterministic public DNS resolution so offline/fake-IP environments don't flake.
    def _fake_getaddrinfo(host, port, *args, **kwargs):
        if host == "hooks.example.com":
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 0))]
        raise socket.gaierror("not mocked")

    monkeypatch.setattr(socket, "getaddrinfo", _fake_getaddrinfo)
    headers = await _admin_headers(initialized_client)

    # Enabling webhook without URL fails
    no_url = await initialized_client.patch(
        "/admin/config/update", headers=headers, json={"webhook_enabled": 1}
    )
    assert no_url.status_code == 400

    # SSRF URL rejected on save
    bad_url = await initialized_client.patch(
        "/admin/config/update",
        headers=headers,
        json={"webhook_url": "http://127.0.0.1:9999/hook"},
    )
    assert bad_url.status_code == 400

    # Invalid format / event rejected
    bad_fmt = await initialized_client.patch(
        "/admin/config/update", headers=headers, json={"webhook_format": "xml"}
    )
    assert bad_fmt.status_code == 400
    bad_ev = await initialized_client.patch(
        "/admin/config/update", headers=headers, json={"webhook_events": ["unknown.ev"]}
    )
    assert bad_ev.status_code == 400

    # Save valid config + secret
    save = await initialized_client.patch(
        "/admin/config/update",
        headers=headers,
        json={
            "webhook_enabled": 1,
            "webhook_url": "https://hooks.example.com/fcb",
            "webhook_format": "json",
            "webhook_events": ["share.created", "share.picked"],
            "webhook_secret": "s3cr3t-value",
        },
    )
    assert save.status_code == 200, save.text

    # Secret must be redacted on read
    cfg = (await initialized_client.get("/admin/config/get", headers=headers)).json()["detail"]
    assert cfg["webhook_secret"] == ""
    assert cfg["webhook_has_secret"] is True

    # Saving blank secret preserves existing secret
    await initialized_client.patch(
        "/admin/config/update",
        headers=headers,
        json={"webhook_secret": "", "webhook_format": "auto"},
    )
    assert settings.webhook_secret == "s3cr3t-value"

    # Turning off allow_private re-validates existing private URL
    await initialized_client.patch(
        "/admin/config/update",
        headers=headers,
        json={"webhook_allow_private": 1, "webhook_url": "http://10.20.30.40/hook"},
    )
    tighten = await initialized_client.patch(
        "/admin/config/update",
        headers=headers,
        json={"webhook_allow_private": 0},
    )
    assert tighten.status_code == 400

    # Explicit clear wipes stored secret
    await initialized_client.patch(
        "/admin/config/update",
        headers=headers,
        json={"webhook_clear_secret": True},
    )
    assert settings.webhook_secret == ""
    cfg2 = (await initialized_client.get("/admin/config/get", headers=headers)).json()["detail"]
    assert cfg2["webhook_has_secret"] is False


class _FakeContent:
    def __init__(self, body: bytes):
        self._body = body

    async def read(self, n: int = -1) -> bytes:
        return self._body if n < 0 else self._body[:n]


class _FakeResponse:
    def __init__(self, status: int, body: bytes = b"ok"):
        self.status = status
        self.content = _FakeContent(body)

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False


class _FakeSession:
    def __init__(self, captured: list[dict], status: int = 200, body: bytes = b"ok", **kwargs):
        self._captured = captured
        self._status = status
        self._body = body

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False

    def post(self, url, *, data=None, headers=None, allow_redirects=True):
        self._captured.append(
            {
                "url": url,
                "data": data,
                "headers": dict(headers or {}),
                "allow_redirects": allow_redirects,
            }
        )
        return _FakeResponse(self._status, self._body)


@pytest.mark.asyncio
async def test_webhook_delivery_signing_no_redirect_and_events(
    initialized_client, monkeypatch
):
    captured: list[dict] = []

    def _fake_getaddrinfo(host, port, *args, **kwargs):
        if host == "hooks.example.com":
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 0))]
        raise socket.gaierror("not mocked")

    monkeypatch.setattr(socket, "getaddrinfo", _fake_getaddrinfo)
    monkeypatch.setattr(
        aiohttp,
        "ClientSession",
        lambda **kwargs: _FakeSession(captured, status=200, **kwargs),
    )

    # Test endpoint uses HMAC signature and disables redirects
    headers = await _admin_headers(initialized_client)
    test_resp = await initialized_client.post(
        "/admin/webhook/test",
        headers=headers,
        json={
            "url": "https://hooks.example.com/fcb",
            "format": "json",
            "secret": "my-hmac-key",
        },
    )
    assert test_resp.status_code == 200, test_resp.text
    assert test_resp.json()["detail"]["ok"] is True
    assert len(captured) == 1
    req = captured[0]
    assert req["allow_redirects"] is False
    expected_sig = webhooks.sign_webhook_payload(
        "my-hmac-key", req["headers"]["X-FCB-Timestamp"], req["data"]
    )
    assert req["headers"]["X-FCB-Signature"] == expected_sig

    # SSRF URL rejected by /admin/webhook/test
    ssrf_test = await initialized_client.post(
        "/admin/webhook/test",
        headers=headers,
        json={"url": "http://169.254.169.254/latest/meta-data/"},
    )
    assert ssrf_test.status_code == 400

    # Real share.created & share.picked events must NEVER leak text body
    captured.clear()
    monkeypatch.setattr(settings, "webhook_enabled", 1)
    monkeypatch.setattr(settings, "webhook_url", "https://hooks.example.com/fcb")
    monkeypatch.setattr(settings, "webhook_format", "json")
    monkeypatch.setattr(settings, "webhook_events", ["share.created", "share.picked"])
    monkeypatch.setattr(settings, "webhook_secret", "event-secret")

    secret_text = "SUPER_SECRET_PASSWORD_DO_NOT_LEAK"
    share_res = await initialized_client.post(
        "/share/text/",
        data={"text": secret_text, "expire_value": 1, "expire_style": "day"},
    )
    assert share_res.status_code == 200, share_res.text
    code = share_res.json()["detail"]["code"]

    pick_res = await initialized_client.get(f"/raw/{code}")
    assert pick_res.status_code == 200
    assert pick_res.text == secret_text

    # Wait for background webhook tasks to complete
    if webhooks._pending_tasks:
        import asyncio

        await asyncio.gather(*list(webhooks._pending_tasks))

    events = [json.loads(item["data"].decode("utf-8")) for item in captured]
    event_names = [ev["event"] for ev in events]
    assert "share.created" in event_names
    assert "share.picked" in event_names
    for item in captured:
        assert secret_text.encode("utf-8") not in item["data"]
        assert item["allow_redirects"] is False
