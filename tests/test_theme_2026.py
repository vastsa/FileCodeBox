import pytest

from apps.admin.config_service import ConfigService
from apps.base.config import refresh_settings
from core.settings import settings
from tests.conftest import TEST_ADMIN_PASSWORD


def test_legacy_theme_selection(monkeypatch):
    legacy = {"themes_select": "themes/2024", "themes_choices": [{"key": "themes/custom"}]}
    monkeypatch.setattr(settings, "user_config", legacy)
    config = ConfigService().get_config()
    assert config["themes_select"] == "themes/2024"
    assert {"themes/custom", "themes/2026"} <= {item["key"] for item in config["themes_choices"]}
    assert len(legacy["themes_choices"]) == 1


@pytest.mark.asyncio
async def test_footer_round_trip(initialized_client):
    client = initialized_client
    login = await client.post("/admin/login", json={"password": TEST_ADMIN_PASSWORD})
    headers = {"Authorization": "Bearer " + login.json()["detail"]["token"]}
    assert settings.themes_select == "themes/2026"
    assert settings.footer_content == ""
    for value in ('<a href="https://example.org">About</a>', ""):
        response = await client.patch(
            "/admin/config/update", headers=headers, json={"footer_content": value}
        )
        assert response.status_code == 200, response.text
        await refresh_settings(force=True)
        assert settings.footer_content == value
        public = await client.get("/api/v1/config")
        assert public.json()["detail"]["config"]["footer_content"] == value
