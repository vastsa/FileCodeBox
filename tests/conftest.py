"""Pytest fixtures for integration tests (real ASGI chain via httpx).

The legacy unittest suite keeps its own style (helpers.SettingsOverrideMixin);
these fixtures are for new pytest-style tests. Lifespan is intentionally NOT
run: it would init the real file DB and start background tasks. Instead the
``db`` fixture inits an in-memory DB, which the per-request middleware and the
handlers then use normally.
"""
import httpx
import pytest_asyncio

import main
from tests.helpers import close_db, init_memory_db

TEST_ADMIN_PASSWORD = "Integration-Test-12345"


@pytest_asyncio.fixture
async def db(tmp_path, monkeypatch):
    # Never upload to or recursively delete a developer's live data directory.
    for module in ("core.settings", "core.storage.local", "apps.base.tasks", "core.database"):
        monkeypatch.setattr(f"{module}.data_root", tmp_path)
    monkeypatch.setattr("core.database._STARTUP_LOCK_FILE", str(tmp_path / "startup.lock"))
    await init_memory_db()
    try:
        yield
    finally:
        await close_db()


@pytest_asyncio.fixture
async def client(db):
    # Rate limiters are process-global; clear them so tests never trip 429.
    from apps.base.utils import ip_limit

    for limiter in ip_limit.values():
        limiter.ips.clear()
    transport = httpx.ASGITransport(app=main.app)
    async with httpx.AsyncClient(
        transport=transport, base_url="http://test", follow_redirects=True
    ) as c:
        yield c


@pytest_asyncio.fixture
async def initialized_client(client):
    """App with the system set up via POST /setup (admin password known)."""
    from core.settings import settings

    original_user_config = dict(settings.user_config)
    response = await client.post(
        "/setup",
        json={
            "admin_password": TEST_ADMIN_PASSWORD,
            "confirm_password": TEST_ADMIN_PASSWORD,
            "site_name": "integration-tests",
            "expire_style": ["day", "forever", "count"],
        },
        headers={"Accept": "application/json"},
    )
    assert response.status_code == 200, response.text
    # initialize_system wrote config into the in-memory DB; restore the
    # process-global settings snapshot afterwards so other tests see defaults.
    try:
        yield client
    finally:
        settings.user_config = original_user_config
