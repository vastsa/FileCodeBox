"""Shared test helpers: settings-override mixin and in-memory Tortoise setup.

Kept unittest-friendly (the legacy suite is unittest-based); pytest fixtures
live in conftest.py and build on top of these helpers.
"""
from tortoise import Tortoise

from core.settings import settings

def memory_db_config() -> dict:
    """Return a fresh dict each call; Tortoise mutates the first connections dict in place."""
    return {
        "connections": {
            "default": {
                "engine": "tortoise.backends.sqlite",
                "credentials": {"file_path": ":memory:"},
            }
        },
        "apps": {
            "models": {
                "models": ["apps.base.models"],
                "default_connection": "default",
            }
        },
        "use_tz": False,
        "timezone": "Asia/Shanghai",
    }


class SettingsOverrideMixin:
    """Snapshot settings.user_config in setUp and restore it in tearDown."""

    def setUp(self):
        self._original_user_config = dict(settings.user_config)

    def tearDown(self):
        settings.user_config = self._original_user_config


async def init_memory_db():
    """Init Tortoise against an in-memory DB and create all schemas."""
    # 每个测试都是全新 DB，必须同步失效进程级配置 TTL 缓存，
    # 否则上一个测试的缓存会让 middleware 误判初始化状态。
    import apps.base.config as config_module

    config_module._config_cached_until = 0.0
    await Tortoise.init(config=memory_db_config())
    await Tortoise.generate_schemas()


async def close_db():
    await Tortoise.close_connections()
