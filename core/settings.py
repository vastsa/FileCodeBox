import os
from pathlib import Path
from typing import Annotated, Literal

from pydantic import BaseModel, Field, ValidationError

ADMIN_SESSION_EXPIRE_DEFAULT = 30 * 24 * 60 * 60
ADMIN_SESSION_EXPIRE_MIN = 24 * 60 * 60
ADMIN_SESSION_EXPIRE_MAX = 365 * 24 * 60 * 60

BASE_DIR = Path(__file__).resolve().parent.parent
data_root = BASE_DIR / "data"

if not data_root.exists():
    data_root.mkdir(parents=True, exist_ok=True)


Flag = Annotated[int, Field(ge=0, le=1)]
Count = Annotated[int, Field(ge=1, le=2**31 - 1)]
Expiry = Literal["day", "hour", "minute", "forever", "count"]


class ServerConfig(BaseModel):
    server_host: str = Field(default="0.0.0.0", min_length=1)
    server_port: int = Field(default=12345, ge=1, le=65535)
    server_workers: int = 1


class StorageConfig(BaseModel):
    file_storage: str = "local"
    storage_path: str = ""
    storage_limit: int = Field(default=0, ge=0, le=2**53 - 1)
    s3_access_key_id: str = ""
    s3_secret_access_key: str = ""
    s3_bucket_name: str = ""
    s3_endpoint_url: str = ""
    s3_region_name: str = "auto"
    s3_signature_version: Literal["s3v2", "s3v4"] = "s3v2"
    s3_hostname: str = ""
    s3_addressing_style: Literal["auto", "path", "virtual"] = "auto"
    s3_proxy: Flag = 0
    aws_session_token: str = ""
    onedrive_domain: str = ""
    onedrive_client_id: str = ""
    onedrive_username: str = ""
    onedrive_password: str = ""
    onedrive_root_path: str = "filebox_storage"
    onedrive_proxy: Flag = 0
    webdav_root_path: str = "filebox_storage"
    webdav_proxy: Flag = 0
    webdav_url: str = ""
    webdav_password: str = ""
    webdav_username: str = ""
    opendal_scheme: str = "s3"


class SecurityConfig(BaseModel):
    admin_token: str = ""
    jwt_secret: str = ""
    admin_session_expire: int = Field(
        default=ADMIN_SESSION_EXPIRE_DEFAULT, ge=ADMIN_SESSION_EXPIRE_MIN,
        le=ADMIN_SESSION_EXPIRE_MAX, multiple_of=ADMIN_SESSION_EXPIRE_MIN,
    )
    error_minute: Count = 1
    error_count: Count = 10
    login_count: Count = 5
    login_minute: Count = 15
    show_admin_addr: Flag = 0
    trusted_proxies: list[str] = []


class SharingConfig(BaseModel):
    open_upload: Flag = 1
    upload_size: int = Field(default=1024 * 1024 * 10, ge=1, le=2**53 - 1)
    allowed_file_types: list[str] = ["*"]
    expire_style: list[Expiry] = Field(default=["day", "hour", "minute", "forever", "count"], min_length=1)
    code_generate_type: Literal["number", "secret"] = "secret"
    upload_minute: Count = 1
    upload_count: Count = 10
    enable_chunk: Flag = 0
    chunk_expire_hours: Count = 24
    max_save_seconds: int = Field(default=0, ge=0)


class IntegrationConfig(BaseModel):
    mcp_require_token: Flag = 0
    mcp_allow_pickup: Flag = 1
    webhook_enabled: Flag = 0
    webhook_url: str = ""
    webhook_format: str = "auto"
    webhook_events: list[str] = ["share.created", "share.picked"]
    webhook_secret: str = ""
    webhook_allow_private: Flag = 0
    p2p_enabled: Flag = 1
    p2p_ice_servers: list[str] = [
        "stun:stun.l.google.com:19302",
        "stun:stun.cloudflare.com:3478",
    ]


class SiteConfig(BaseModel):
    name: str = "文件快递柜 - FileCodeBox"
    description: str = "开箱即用的文件快传系统"
    notify_title: str = "系统通知"
    notify_content: str = '欢迎使用 FileCodeBox，本程序开源于 <a href="https://github.com/vastsa/FileCodeBox" target="_blank">Github</a> ，欢迎Star和Fork。'
    footer_content: str = ""
    page_explain: str = "请勿上传或分享违法内容。根据《中华人民共和国网络安全法》、《中华人民共和国刑法》、《中华人民共和国治安管理处罚法》等相关规定。 传播或存储违法、违规内容，会受到相关处罚，严重者将承担刑事责任。本站坚决配合相关部门，确保网络内容的安全，和谐，打造绿色网络环境。"
    keywords: str = "FileCodeBox, 文件快递柜, 口令传送箱, 匿名口令分享文本, 文件"
    robots_text: str = "User-agent: *\nDisallow: /"
    opacity: float = Field(default=0.9, ge=0, le=1, allow_inf_nan=False)
    background: str = ""
    themes_select: str = "themes/2026"
    themes_choices: list[dict[str, str]] = [
        {
            "name": "2023",
            "key": "themes/2023",
            "author": "Lan",
            "version": "1.0",
        },
        {
            "name": "2024",
            "key": "themes/2024",
            "author": "Lan",
            "version": "1.0",
        },
        {
            "name": "2026",
            "key": "themes/2026",
            "author": "Lan",
            "version": "1.0",
        },
    ]


class SystemConfig(SiteConfig, SharingConfig, StorageConfig, SecurityConfig, IntegrationConfig, ServerConfig):
    """按业务定义字段，持久化及接口保持扁平结构。"""


DEFAULT_CONFIG = SystemConfig().model_dump()
SERVER_CONFIG = ServerConfig.model_validate({
    key: os.environ[env] for key, env in (("server_host", "HOST"), ("server_port", "PORT"))
    if env in os.environ
}).model_dump()


def validate_config_patch(data: dict) -> dict:
    try:
        return SystemConfig.model_validate(data).model_dump(exclude_unset=True)
    except ValidationError as exc:
        # 不把 Pydantic 原始输入（可能包含凭据）放进 HTTP 错误响应。
        error = exc.errors(include_input=False)[0]
        raise ValueError(f"{error['loc'][0]} 配置值格式或范围错误") from None


class Settings:
    def __init__(self, defaults=None):
        self.default_config = defaults or {}
        self.user_config = {}

    def __getattr__(self, attr):
        if attr in self.user_config:
            return self.user_config[attr]
        if attr in self.default_config:
            return self.default_config[attr]
        raise AttributeError(
            f"'{self.__class__.__name__}' object has no attribute '{attr}'"
        )

    def __setattr__(self, key, value):
        if key in ["default_config", "user_config"]:
            super().__setattr__(key, value)
        else:
            self.user_config[key] = value

    def __delattr__(self, key):
        if key in ["default_config", "user_config"]:
            super().__delattr__(key)
        elif key in self.user_config:
            del self.user_config[key]
        elif key not in self.default_config:
            raise AttributeError(
                f"'{self.__class__.__name__}' object has no attribute '{key}'"
            )

    def unknown_keys(self, config: dict) -> list[str]:
        """Keys in `config` that DEFAULT_CONFIG does not define.

        Unknown keys silently fall through __getattr__ and crash later at the
        usage site; callers (refresh_settings) surface them at load time.
        """
        return sorted(k for k in config if k not in self.default_config)

    def items(self):
        return {**self.default_config, **self.user_config}.items()


settings = Settings(DEFAULT_CONFIG)
