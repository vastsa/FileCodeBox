import pytest

from core.settings import settings


@pytest.fixture
def share_client(initialized_client, monkeypatch):
    monkeypatch.setitem(settings.user_config, "expire_style", ["day", "hour"])
    return initialized_client


@pytest.mark.parametrize(
    ("max_seconds", "expire_value", "expire_style", "expected_detail"),
    [
        (0, 8, "day", "最长保存时间：7天，可换用其他方式"),
        (36 * 3600, 37, "hour", "最长保存时间：1天12小时，可换用其他方式"),
    ],
)
async def test_share_rejects_expiration_above_limit(
    share_client, monkeypatch, max_seconds, expire_value, expire_style, expected_detail
):
    monkeypatch.setitem(settings.user_config, "max_save_seconds", max_seconds)
    response = await share_client.post(
        "/share/text/",
        data={"text": "expiration limit", "expire_value": expire_value, "expire_style": expire_style},
    )
    assert response.status_code == 403, response.text
    assert response.json()["detail"] == expected_detail


@pytest.mark.parametrize(
    ("max_seconds", "expire_value", "expire_style"),
    [(0, 7, "day"), (36 * 3600, 36, "hour")],
)
async def test_share_accepts_expiration_at_limit(
    share_client, monkeypatch, max_seconds, expire_value, expire_style
):
    monkeypatch.setitem(settings.user_config, "max_save_seconds", max_seconds)
    response = await share_client.post(
        "/share/text/",
        data={"text": "expiration limit", "expire_value": expire_value, "expire_style": expire_style},
    )
    assert response.status_code == 200, response.text
