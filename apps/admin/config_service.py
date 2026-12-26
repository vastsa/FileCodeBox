"""System config write path and compatibility export of the shared JSON write lock."""
import asyncio

from fastapi import HTTPException

from core.settings import (
    ADMIN_SESSION_EXPIRE_MAX,
    ADMIN_SESSION_EXPIRE_MIN,
    settings,
)
from apps.base.config import keyvalue_write_lock, refresh_settings, validate_upload_limits
from core.security import (
    INTERNAL_CONFIG_KEYS,
    OUTBOUND_ENDPOINT_CONFIG_KEYS,
    WEBHOOK_EVENTS,
    WEBHOOK_FORMATS,
    generate_jwt_secret,
    validate_admin_password,
    validate_outbound_endpoint,
    validate_outbound_hostname,
    validate_webhook_url,
)
from apps.base.models import KeyValue
from core.storage import storages
from core.utils import hash_password, validate_background_url


class ConfigService:
    INT_FIELDS = {
        "admin_session_expire",
        "enable_chunk",
        "error_count",
        "error_minute",
        "login_count",
        "login_minute",
        "max_save_seconds",
        "onedrive_proxy",
        "open_upload",
        "mcp_require_token",
        "mcp_allow_pickup",
        "p2p_enabled",
        "port",
        "s3_proxy",
        "server_port",
        "server_workers",
        "show_admin_addr",
        "storage_limit",
        "upload_count",
        "upload_minute",
        "upload_size",
        "webdav_proxy",
        "webhook_allow_private",
        "webhook_enabled",
    }
    FLOAT_FIELDS = {"opacity"}

    def get_config(self):
        config = dict(settings.items())
        # 旧站点保存了当时的主题列表。补齐内置主题，不覆盖自定义项和当前选择。
        choices = list(config.get("themes_choices") or [])
        known = {item.get("key") for item in choices if isinstance(item, dict)}
        for theme in settings.default_config["themes_choices"]:
            if theme["key"] not in known:
                choices.append(theme)
        config["themes_choices"] = choices
        config["server_workers"] = 1
        config["admin_token"] = ""
        config["webhook_has_secret"] = bool(config.get("webhook_secret"))
        config["webhook_secret"] = ""
        for key in INTERNAL_CONFIG_KEYS:
            config.pop(key, None)
        return config

    async def update_config(self, data: dict):
        webhook_clear_secret = bool(data.get("webhook_clear_secret"))
        update_data = {
            key: value
            for key, value in data.items()
            if key in settings.default_config
            and key not in INTERNAL_CONFIG_KEYS
            and key != "themes_choices"
            and not (value == "" and key in self.INT_FIELDS | self.FLOAT_FIELDS)
        }

        if webhook_clear_secret:
            update_data["webhook_secret"] = ""
        elif "webhook_secret" in update_data:
            raw_secret = update_data["webhook_secret"]
            if not isinstance(raw_secret, str):
                raise HTTPException(status_code=400, detail="webhook_secret 配置值格式错误")
            cleaned_secret = raw_secret.strip()
            if cleaned_secret == "":
                # 空串代表前端保留已有密钥的占位行为。
                update_data.pop("webhook_secret", None)
            elif len(cleaned_secret) > 256:
                raise HTTPException(status_code=400, detail="webhook_secret 长度不能超过 256")
            else:
                update_data["webhook_secret"] = cleaned_secret

        if "webhook_format" in update_data:
            fmt = str(update_data["webhook_format"] or "").strip().lower()
            if fmt not in WEBHOOK_FORMATS:
                raise HTTPException(status_code=400, detail="webhook_format 配置值无效")
            update_data["webhook_format"] = fmt

        if "webhook_events" in update_data:
            raw_events = update_data["webhook_events"]
            if not isinstance(raw_events, list) or not all(
                isinstance(item, str) for item in raw_events
            ):
                raise HTTPException(status_code=400, detail="webhook_events 必须是事件名称列表")
            deduped: list[str] = []
            for item in raw_events:
                if item not in WEBHOOK_EVENTS:
                    raise HTTPException(status_code=400, detail=f"未知 Webhook 事件：{item}")
                if item not in deduped:
                    deduped.append(item)
            update_data["webhook_events"] = deduped

        if "p2p_ice_servers" in update_data:
            raw_ice = update_data["p2p_ice_servers"]
            if not isinstance(raw_ice, list) or not all(
                isinstance(item, str) for item in raw_ice
            ):
                raise HTTPException(status_code=400, detail="p2p_ice_servers 必须是字符串列表")
            cleaned_ice: list[str] = []
            for item in raw_ice:
                entry = item.strip()
                if not entry:
                    continue
                if any(ch.isspace() or ord(ch) < 32 for ch in entry):
                    raise HTTPException(status_code=400, detail=f"ICE 地址格式无效：{entry}")
                lower = entry.lower()
                if not lower.startswith(("stun:", "stuns:", "turn:", "turns:")):
                    raise HTTPException(
                        status_code=400,
                        detail=f"ICE 地址必须以 stun:/stuns:/turn:/turns: 开头：{entry}",
                    )
                if entry not in cleaned_ice:
                    cleaned_ice.append(entry)
            if len(cleaned_ice) > 10:
                raise HTTPException(status_code=400, detail="p2p_ice_servers 最多支持 10 个地址")
            update_data["p2p_ice_servers"] = cleaned_ice

        if "footer_content" in update_data and not isinstance(update_data["footer_content"], str):
            raise HTTPException(status_code=400, detail="footer_content 配置值格式错误")

        if "file_storage" in update_data:
            backend = update_data["file_storage"]
            if not isinstance(backend, str) or backend not in storages:
                raise HTTPException(status_code=400, detail="file_storage 存储类型无效")

        # 空串是配置读取接口返回的密码占位符；其他输入必须是新明文密码。
        password = update_data.pop("admin_token", "")
        try:
            if password != "":
                password = validate_admin_password(password)
            validate_upload_limits(update_data)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

        for key, value in update_data.items():
            try:
                if key in self.INT_FIELDS:
                    update_data[key] = int(value)
                elif key in self.FLOAT_FIELDS:
                    update_data[key] = float(value)
            except (TypeError, ValueError, OverflowError):
                raise HTTPException(status_code=400, detail=f"{key} 配置值格式错误")

        if "server_workers" in update_data and update_data["server_workers"] != 1:
            raise HTTPException(
                status_code=400,
                detail="当前架构仅支持单 worker 模式（server_workers 固定为 1）",
            )

        session_expire = update_data.get("admin_session_expire")
        if session_expire is not None and (
            not ADMIN_SESSION_EXPIRE_MIN <= session_expire <= ADMIN_SESSION_EXPIRE_MAX
            or session_expire % ADMIN_SESSION_EXPIRE_MIN != 0
        ):
            raise HTTPException(
                status_code=400,
                detail="admin_session_expire 必须是 1 到 365 个整天",
            )

        if update_data.get("storage_limit", 0) < 0:
            raise HTTPException(
                status_code=400,
                detail="storage_limit 不能小于 0",
            )

        if password:
            update_data["admin_token"] = await asyncio.to_thread(hash_password, password)
            update_data["jwt_secret"] = generate_jwt_secret()

        # 不从有 TTL 的运行时缓存取写入基线。锁内读库、比对变化、合并、刷新。
        async with keyvalue_write_lock:
            record = await KeyValue.filter(key="settings").first()
            current_config = {
                **settings.default_config,
                **(record.value if record and record.value else {}),
            }
            next_config = {**current_config, **update_data}
            await self._validate_changed_urls(current_config, next_config)
            await KeyValue.update_or_create(key="settings", defaults={"value": next_config})
            await refresh_settings(force=True)

    @staticmethod
    async def _validate_changed_urls(current_config: dict, next_config: dict) -> None:
        # 只校验"发生变化"的值：升级前存入的旧格式 background（相对路径、含空格
        # 或括号）在旧版本是合法的，若每次保存都重新校验，存量部署会连无关设置项
        # 都保存不了（一律 400）。渲染侧仍然 html 转义，而任何修改都必须通过校验。
        current_background = str(current_config.get("background") or "")
        candidate_background = str(next_config.get("background") or "")
        if candidate_background != current_background:
            try:
                validate_background_url(candidate_background)
            except ValueError as exc:
                raise HTTPException(status_code=400, detail=str(exc))

        # 只校验"发生变化"的值：企业内网 minio/webdav 是正当场景，存量部署历史
        # 合法写入的内网 endpoint 若每次保存都重新校验，会连无关设置都保存不了
        # （background 曾有同款回归，上游 #528 修复过——本处沿用同一语义）。
        # s3_hostname 是裸主机名（存储层按 https://{hostname} 拼接），单独分档校验。
        for endpoint_key in OUTBOUND_ENDPOINT_CONFIG_KEYS:
            if endpoint_key not in next_config:
                continue
            candidate = str(next_config[endpoint_key] or "")
            current = str(current_config.get(endpoint_key) or "")
            if candidate == current:
                continue
            validator = (
                validate_outbound_hostname
                if endpoint_key == "s3_hostname"
                else validate_outbound_endpoint
            )
            try:
                # 写回规范化值（validator 去除首尾空白）：校验通过但入库脏值
                # 会让存储层在连接期才报错，应在校验点归一。
                next_config[endpoint_key] = await asyncio.to_thread(validator, candidate)
            except ValueError as exc:
                raise HTTPException(status_code=400, detail=str(exc))

        current_wh_url = str(current_config.get("webhook_url") or "")
        candidate_wh_url = str(next_config.get("webhook_url") or "")
        current_wh_enabled = bool(int(current_config.get("webhook_enabled", 0) or 0))
        next_wh_enabled = bool(int(next_config.get("webhook_enabled", 0) or 0))
        current_allow_priv = bool(int(current_config.get("webhook_allow_private", 0) or 0))
        next_allow_priv = bool(int(next_config.get("webhook_allow_private", 0) or 0))

        if next_wh_enabled and not candidate_wh_url.strip():
            raise HTTPException(status_code=400, detail="启用 Webhook 时必须填写回调地址")

        should_validate_webhook = (
            candidate_wh_url != current_wh_url
            or (next_wh_enabled and not current_wh_enabled)
            or (current_allow_priv and not next_allow_priv)
        )
        if should_validate_webhook and candidate_wh_url.strip():
            try:
                next_config["webhook_url"] = await asyncio.to_thread(
                    validate_webhook_url,
                    candidate_wh_url,
                    allow_private=next_allow_priv,
                )
            except ValueError as exc:
                raise HTTPException(status_code=400, detail=str(exc))
        elif candidate_wh_url != current_wh_url:
            next_config["webhook_url"] = candidate_wh_url.strip()
