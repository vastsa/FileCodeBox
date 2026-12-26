import datetime
import os
import uuid
from urllib.parse import unquote

from fastapi import UploadFile, HTTPException
from typing import Optional, Tuple

from apps.base.dependencies import IPRateLimit
from apps.base.models import CollectBoxes, FileCodes, Parcels
from apps.base.p2p import p2p_manager
from core.settings import settings
from core.utils import (
    get_random_num,
    get_random_string,
    max_save_times_desc,
    sanitize_filename,
    get_now,
)


def validate_expire_style(expire_style: str) -> str:
    """校验过期方式是否在管理员配置的白名单内。"""
    if expire_style not in settings.expire_style:
        raise HTTPException(status_code=400, detail="过期时间类型错误")
    return expire_style


async def build_file_path(
    file_name: str, file_uuid: str
) -> Tuple[str, str, str, str, str]:
    """Single source of storage path generation (date dir + UUID), shared by
    regular, chunked, and presigned uploads.

    Always use get_now() (UTC+8); do not switch to server-local time.
    """
    today = await get_now()
    storage_path = settings.storage_path.strip("/")
    filename = await sanitize_filename(unquote(file_name or ""))
    base_path = f"share/data/{today.strftime('%Y/%m/%d')}/{file_uuid}"
    path = f"{storage_path}/{base_path}" if storage_path else base_path
    prefix, suffix = os.path.splitext(filename)
    save_path = f"{path}/{prefix}{suffix}"
    return path, suffix, prefix, filename, save_path


async def get_file_path_name(file: UploadFile) -> Tuple[str, str, str, str, str]:
    return await build_file_path(file.filename or "", uuid.uuid4().hex)


async def get_chunk_file_path_name(
    file_name: str, upload_id: str
) -> Tuple[str, str, str, str, str]:
    return await build_file_path(file_name, upload_id)


async def validate_expiration(expire_value: int, expire_style: str) -> int | None:
    """Validate limits without generating a code or starting the expiry clock."""
    if not 0 < expire_value <= 2**31 - 1:
        raise HTTPException(400, "过期值必须是有效正整数")
    if expire_style == "forever":
        return None
    units = {"day": 86400, "hour": 3600, "minute": 60}
    seconds = units[expire_style] * expire_value if expire_style in units else 86400
    limit = settings.max_save_seconds if settings.max_save_seconds > 0 else 7 * 86400
    if seconds > limit:
        limit_zh, _ = await max_save_times_desc(limit)
        raise HTTPException(status_code=403, detail=f"{limit_zh}，可换用其他方式")
    return seconds


async def get_expire_info(
    expire_value: int, expire_style: str
) -> Tuple[Optional[datetime.datetime], int, int, str]:
    seconds = await validate_expiration(expire_value, expire_style)
    try:
        expired_at = await get_now() + datetime.timedelta(seconds=seconds) if seconds is not None else None
    except OverflowError as exc:
        raise HTTPException(400, "过期时间超出支持范围") from exc
    expired_count = expire_value if expire_style == "count" else -1
    return expired_at, expired_count, 0, await get_random_code()


def get_code_generate_type() -> str:
    code_generate_type = getattr(settings, "code_generate_type", "secret")
    if code_generate_type in {"secret", "string"}:
        return "secret"
    return "number"


async def get_random_code(style: str | None = None) -> str:
    code_style = style or get_code_generate_type()
    if code_style == "num":
        code_style = "number"
    if code_style == "string":
        code_style = "secret"

    for _ in range(100):
        code = (
            await get_random_num()
            if code_style == "number"
            else await get_random_string()
        )
        if (
            not await FileCodes.filter(code=code).exists()
            and not await Parcels.filter(code=code).exists()
            and not await CollectBoxes.filter(drop_code=code).exists()
            and not p2p_manager.has_code(code)
        ):
            return str(code)
    raise HTTPException(status_code=503, detail="暂无可用提取码，请稍后重试或联系管理员")


ip_limit = {
    "error": IPRateLimit(count=settings.error_count, minutes=settings.error_minute),
    "metadata": IPRateLimit(count=settings.error_count, minutes=settings.error_minute),
    "upload": IPRateLimit(count=settings.upload_count, minutes=settings.upload_minute),
    "login": IPRateLimit(count=settings.login_count, minutes=settings.login_minute),
}
