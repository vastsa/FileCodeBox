import hashlib
import secrets
from datetime import timedelta

from fastapi import HTTPException
from tortoise.expressions import F

from apps.base.models import UploadGrant
from core.utils import get_now

UPLOAD_GRANT_HEADER = "X-Upload-Grant"
UPLOAD_GRANT_HINT_LENGTH = 4
UPLOAD_GRANT_TTL_MIN = 60
UPLOAD_GRANT_TTL_MAX = 30 * 24 * 3600
_INVALID_GRANT_DETAIL = "临时授权码无效"


# 16 字节随机码难以穷举，直接存 SHA-256 即可，不必像管理员密码那样用 scrypt
def _hash_code(code: str) -> str:
    return hashlib.sha256(code.encode()).hexdigest()


async def create_upload_grant(expires_in: int, max_uses: int, note: str) -> tuple[UploadGrant, str]:
    code = secrets.token_urlsafe(16)
    grant = await UploadGrant.create(
        code_hash=_hash_code(code),
        code_hint=f"{code[:UPLOAD_GRANT_HINT_LENGTH]}...{code[-UPLOAD_GRANT_HINT_LENGTH:]}",
        note=note,
        expires_at=await get_now() + timedelta(seconds=expires_in),
        max_uses=max_uses,
    )
    return grant, code


async def get_active_upload_grant(code: str) -> UploadGrant:
    grant = await UploadGrant.filter(code_hash=_hash_code(code.strip())).first()
    if grant is None or not await grant.is_active():
        raise HTTPException(status_code=403, detail=_INVALID_GRANT_DETAIL)
    return grant


async def consume_upload_grant(grant: UploadGrant | None) -> None:
    if grant is None:
        return
    updated = await UploadGrant.filter(
        id=grant.id,
        used_count__lt=F("max_uses"),
        expires_at__gt=await get_now(),
    ).update(used_count=F("used_count") + 1)
    if not updated:
        raise HTTPException(status_code=403, detail=_INVALID_GRANT_DETAIL)
