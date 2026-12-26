"""Regression tests for theme asset isolation, single-worker boundary,
non-blocking empty-dir pruning, and reproducible CI frontend pins.
"""
import re
from pathlib import Path

import pytest
from fastapi import HTTPException

from apps.admin.config_service import ConfigService
from apps.base import pages
from apps.base.tasks import _prune_empty_dirs
from core.settings import BASE_DIR, settings
from tests.conftest import TEST_ADMIN_PASSWORD


async def _admin_headers(client) -> dict[str, str]:
    login = await client.post("/admin/login", json={"password": TEST_ADMIN_PASSWORD})
    assert login.status_code == 200, login.text
    return {"Authorization": f"Bearer {login.json()['detail']['token']}"}


@pytest.mark.asyncio
async def test_named_theme_assets_stay_isolated_after_switch(initialized_client, tmp_path, monkeypatch):
    monkeypatch.setattr(pages, "BASE_DIR", tmp_path)
    old_assets = tmp_path / "themes" / "2024" / "assets"
    new_assets = tmp_path / "themes" / "2026" / "assets"
    old_assets.mkdir(parents=True)
    new_assets.mkdir(parents=True)
    (old_assets / "chunk-AbCdEf12.js").write_text("old-js", encoding="utf-8")
    (old_assets / "favicon.svg").write_text("<svg>old</svg>", encoding="utf-8")
    (new_assets / "chunk-XyZ98765.js").write_text("new-js", encoding="utf-8")

    # Simulate active theme already switched to 2026
    monkeypatch.setattr(settings, "themes_select", "themes/2026")

    old_js = await initialized_client.get("/themes/2024/assets/chunk-AbCdEf12.js")
    assert old_js.status_code == 200
    assert old_js.text == "old-js"
    assert "immutable" in old_js.headers["cache-control"]

    old_icon = await initialized_client.get("/themes/2024/assets/favicon.svg")
    assert old_icon.status_code == 200
    assert old_icon.text == "<svg>old</svg>"
    assert old_icon.headers["cache-control"] == "public, max-age=86400"

    new_js = await initialized_client.get("/themes/2026/assets/chunk-XyZ98765.js")
    assert new_js.status_code == 200
    assert new_js.text == "new-js"


def test_named_theme_asset_rejects_traversal_and_unknown_theme(tmp_path, monkeypatch):
    monkeypatch.setattr(pages, "BASE_DIR", tmp_path)
    (tmp_path / "themes" / "2026" / "assets").mkdir(parents=True)
    (tmp_path / "secret.txt").write_text("nope", encoding="utf-8")

    for bad_name in ("", ".", "..", "../", "/etc", "missing"):
        with pytest.raises(HTTPException) as exc:
            pages.resolve_named_theme_file(bad_name, "assets", "index.js")
        assert exc.value.status_code == 404

    with pytest.raises(HTTPException) as exc:
        pages.resolve_named_theme_file("2026", "assets", "..", "..", "..", "secret.txt")
    assert exc.value.status_code == 404


@pytest.mark.asyncio
async def test_single_worker_config_normalized_and_enforced(initialized_client, monkeypatch):
    monkeypatch.setattr(settings, "server_workers", 4)
    assert ConfigService().get_config()["server_workers"] == 1

    headers = await _admin_headers(initialized_client)
    bad = await initialized_client.patch(
        "/admin/config/update", headers=headers, json={"server_workers": 2}
    )
    assert bad.status_code == 400
    assert "单 worker" in bad.json()["detail"]

    ok = await initialized_client.patch(
        "/admin/config/update", headers=headers, json={"server_workers": 1}
    )
    assert ok.status_code == 200, ok.text


def test_prune_empty_dirs_bottom_up(tmp_path):
    base = tmp_path / "share" / "data"
    empty_nested = base / "2026" / "01" / "01"
    non_empty = base / "2026" / "02" / "01"
    empty_nested.mkdir(parents=True)
    non_empty.mkdir(parents=True)
    keep_file = non_empty / "keep.bin"
    keep_file.write_bytes(b"ok")

    _prune_empty_dirs(str(base))

    assert base.is_dir()
    assert not (base / "2026" / "01").exists()
    assert keep_file.is_file()


def test_dockerfile_pins_frontend_shas_and_ci_uses_them():
    dockerfile = (BASE_DIR / "Dockerfile").read_text(encoding="utf-8")
    for arg_name in ("FRONTEND_2026_REF", "FRONTEND_2024_REF", "FRONTEND_2023_REF"):
        match = re.search(rf"^ARG {arg_name}=([0-9a-f]{{40}})$", dockerfile, re.MULTILINE)
        assert match, f"{arg_name} must be pinned to a 40-char commit SHA in Dockerfile"

    assert "VITE_BASE=/themes/2026/" in dockerfile
    assert "WORKERS=" not in dockerfile
    assert "--workers 1" in dockerfile

    workflow = (Path(BASE_DIR) / ".github" / "workflows" / "docker-image.yml").read_text(encoding="utf-8")
    assert "git ls-remote" not in workflow
    assert "Resolve pinned frontend revisions" in workflow


@pytest.mark.asyncio
async def test_spa_fallback_does_not_mask_missing_assets_or_api(initialized_client):
    for path in (
        "/themes/2026/assets/missing-AbCdEf12.js",
        "/assets/missing-AbCdEf12.js",
        "/api/nonexistent",
    ):
        response = await initialized_client.get(path, headers={"Accept": "text/html"})
        assert response.status_code == 404, f"{path} should return 404, got {response.status_code}"
        assert "application/json" in response.headers["content-type"]
        assert response.json()["code"] == 404


@pytest.mark.asyncio
async def test_local_storage_delete_file_is_idempotent(tmp_path, monkeypatch):
    from core.storage import StoredFile
    from core.storage.local import SystemFileStorage

    storage = SystemFileStorage()
    monkeypatch.setattr(storage, "root_path", tmp_path)
    missing = StoredFile(file_path="share/data", uuid_file_name="already-gone.bin")
    await storage.delete_file(missing)

