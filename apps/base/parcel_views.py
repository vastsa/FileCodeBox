"""Multi-file Parcel endpoints: draft creation, item uploads, completion, and streaming ZIP."""
from __future__ import annotations

import hashlib
import hmac
import secrets
import uuid
from typing import Optional
from urllib.parse import quote

from fastapi import APIRouter, Depends, File, Header, HTTPException, Request, UploadFile
from pydantic import BaseModel, Field
from starlette.responses import StreamingResponse
from tortoise.expressions import F

from apps.base.auth import share_required_login
from apps.base.file_validation import validate_upload_file
from apps.base.models import ParcelItems, Parcels
from apps.base.quota import release_storage, reserve_storage
from apps.base.services import (
    FileUploadService,
    response_from_download,
    validate_file_size,
)
from apps.base.utils import (
    build_file_path,
    get_expire_info,
    ip_limit,
    validate_expiration,
    validate_expire_style,
)
from core.logger import logger
from core.response import APIResponse
from core.settings import settings
from core.storage import (
    FileStorageInterface,
    StoredFile,
    build_attachment_headers,
    storages,
)
from core.utils import get_now, get_select_token, sanitize_filename
from core.webhooks import emit_webhook_event
from core.zip_stream import ZipEntry, stream_zip_entries

parcel_api = APIRouter(prefix="/parcel", tags=["包裹"])

MAX_PARCEL_FILES = 50
MAX_PARCEL_NOTE_BYTES = 32 * 1024
MAX_PARCEL_TITLE_LEN = 120


class ParcelInitRequest(BaseModel):
    title: str = Field(default="", max_length=MAX_PARCEL_TITLE_LEN)
    note: str = Field(default="")
    expire_value: int = Field(default=1, gt=0)
    expire_style: str = Field(default="day")


class ParcelCompleteRequest(BaseModel):
    title: Optional[str] = Field(default=None, max_length=MAX_PARCEL_TITLE_LEN)
    note: Optional[str] = Field(default=None)
    expire_value: Optional[int] = Field(default=None, gt=0)
    expire_style: Optional[str] = Field(default=None)


def _hash_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _verify_draft_token(parcel: Parcels, header_token: str | None) -> None:
    if not parcel.draft_token_hash or not header_token:
        raise HTTPException(status_code=403, detail="包裹上传凭证无效")
    expected = parcel.draft_token_hash
    actual = _hash_token(header_token.strip())
    if not hmac.compare_digest(actual, expected):
        raise HTTPException(status_code=403, detail="包裹上传凭证无效")


def _validate_note(note: str) -> str:
    if len(note.encode("utf-8")) > MAX_PARCEL_NOTE_BYTES:
        raise HTTPException(status_code=400, detail="包裹附言过长（最多 32 KB）")
    return note


def _stored_item_file(item: ParcelItems, code: str = "") -> StoredFile:
    return StoredFile(
        file_path=item.file_path,
        uuid_file_name=item.uuid_file_name,
        code=code,
        prefix=item.prefix,
        suffix=item.suffix,
    )


async def _verify_parcel_pickup_key(code: str, key: str) -> None:
    normalized = code.strip().upper()
    valid_keys = [
        await get_select_token(f"parcel:{normalized}", offset=0),
        await get_select_token(f"parcel:{normalized}", offset=1),
    ]
    if not any(
        hmac.compare_digest(key.encode("utf-8"), candidate.encode("utf-8"))
        for candidate in valid_keys
    ):
        raise HTTPException(status_code=403, detail="下载鉴权失败")


async def _lookup_ready_parcel(code: str) -> Parcels | None:
    raw = str(code or "").strip()
    if not raw:
        return None
    parcel = await Parcels.filter(code=raw, status="ready").first()
    if not parcel and raw.isascii() and raw != raw.upper():
        parcel = await Parcels.filter(code=raw.upper(), status="ready").first()
    return parcel


async def _delete_parcel_record(parcel: Parcels, storage: FileStorageInterface) -> None:
    items = await ParcelItems.filter(parcel_id=parcel.id).all()
    for item in items:
        try:
            await storage.delete_file(_stored_item_file(item, parcel.code))
        except Exception:
            logger.warning(
                "删除包裹文件失败 parcel=%s item=%s",
                parcel.code,
                item.id,
                exc_info=True,
            )
    await ParcelItems.filter(parcel_id=parcel.id).delete()
    await parcel.delete()


@parcel_api.post("/init", dependencies=[Depends(share_required_login)])
async def init_parcel(
    data: ParcelInitRequest,
    ip: str = Depends(ip_limit["upload"]),
):
    validate_expire_style(data.expire_style)
    await validate_expiration(data.expire_value, data.expire_style)
    note = _validate_note(data.note or "")
    title = (data.title or "").strip()[:MAX_PARCEL_TITLE_LEN]

    draft_token = secrets.token_urlsafe(32)
    draft_code = f"draft:{uuid.uuid4().hex}"
    expired_at, expired_count, _, _ = await get_expire_info(
        data.expire_value, data.expire_style
    )

    parcel = await Parcels.create(
        code=draft_code,
        title=title,
        note=note or None,
        total_size=0,
        file_count=0,
        expired_at=expired_at,
        expired_count=expired_count,
        used_count=0,
        status="draft",
        draft_token_hash=_hash_token(draft_token),
    )
    return APIResponse(
        detail={
            "parcel_id": parcel.id,
            "draft_token": draft_token,
            "max_files": MAX_PARCEL_FILES,
        }
    )


@parcel_api.post("/{parcel_id}/item")
async def upload_parcel_item(
    parcel_id: int,
    file: UploadFile = File(...),
    x_parcel_token: Optional[str] = Header(default=None),
):
    parcel = await Parcels.filter(id=parcel_id).first()
    if not parcel:
        raise HTTPException(status_code=404, detail="包裹不存在")
    if parcel.status != "draft":
        raise HTTPException(status_code=409, detail="包裹已封箱，无法继续添加文件")
    _verify_draft_token(parcel, x_parcel_token)

    if parcel.file_count >= MAX_PARCEL_FILES:
        raise HTTPException(
            status_code=400, detail=f"单个包裹最多包含 {MAX_PARCEL_FILES} 个文件"
        )

    file_size = await validate_file_size(file, int(settings.upload_size))
    if parcel.total_size + file_size > int(settings.upload_size):
        max_mb = int(settings.upload_size) / (1024 * 1024)
        raise HTTPException(
            status_code=403, detail=f"包裹总大小超过限制，最大为 {max_mb:.2f} MB"
        )
    await validate_upload_file(file)

    safe_name = await sanitize_filename(
        (file.filename or "file").rsplit("/", 1)[-1].rsplit("\\", 1)[-1]
    )
    path, suffix, prefix, uuid_file_name, save_path = await build_file_path(
        safe_name, uuid.uuid4().hex
    )
    token = f"parcel:{parcel.id}:{uuid.uuid4().hex}"
    await reserve_storage(token, file_size, ttl_seconds=3600)
    storage = FileUploadService._storage()
    try:
        content_type = file.content_type or "application/octet-stream"
        await storage.save_file(file.file, save_path, content_type)
        # Re-check cumulative limit atomically before finalizing item row
        updated = await Parcels.filter(
            id=parcel.id,
            status="draft",
            file_count__lt=MAX_PARCEL_FILES,
            total_size__lte=int(settings.upload_size) - file_size,
        ).update(
            file_count=F("file_count") + 1,
            total_size=F("total_size") + file_size,
        )
        if not updated:
            await storage.delete_file(
                StoredFile(file_path=path, uuid_file_name=uuid_file_name)
            )
            raise HTTPException(status_code=409, detail="包裹已达文件数量或容量上限")
        item = await ParcelItems.create(
            parcel_id=parcel.id,
            file_name=safe_name,
            prefix=prefix,
            suffix=suffix,
            uuid_file_name=uuid_file_name,
            file_path=path,
            size=file_size,
            content_type=content_type,
            sort_order=parcel.file_count,
        )
        await parcel.refresh_from_db()
    except HTTPException:
        raise
    except Exception:
        try:
            await storage.delete_file(
                StoredFile(file_path=path, uuid_file_name=uuid_file_name)
            )
        except Exception:
            logger.warning("包裹文件回滚删除失败 parcel_id=%s", parcel.id, exc_info=True)
        raise
    finally:
        await release_storage(token)

    return APIResponse(
        detail={
            "item_id": item.id,
            "name": item.file_name,
            "size": item.size,
            "file_count": parcel.file_count,
            "total_size": parcel.total_size,
        }
    )


@parcel_api.post("/{parcel_id}/complete")
async def complete_parcel(
    parcel_id: int,
    data: ParcelCompleteRequest,
    request: Request,
    x_parcel_token: Optional[str] = Header(default=None),
    ip: str = Depends(ip_limit["upload"]),
):
    parcel = await Parcels.filter(id=parcel_id).first()
    if not parcel:
        raise HTTPException(status_code=404, detail="包裹不存在")
    if parcel.status != "draft":
        raise HTTPException(status_code=409, detail="包裹已完成，请勿重复提交")
    _verify_draft_token(parcel, x_parcel_token)

    if parcel.file_count < 1:
        raise HTTPException(status_code=400, detail="请至少上传一个文件")

    if data.note is not None:
        parcel.note = _validate_note(data.note) or None
    if data.title is not None:
        parcel.title = data.title.strip()[:MAX_PARCEL_TITLE_LEN]

    if data.expire_style is not None or data.expire_value is not None:
        style = data.expire_style or "day"
        value = data.expire_value or 1
        validate_expire_style(style)
        expired_at, expired_count, _, code = await get_expire_info(value, style)
        parcel.expired_at = expired_at
        parcel.expired_count = expired_count
    else:
        _, _, _, code = await get_expire_info(1, "day")

    parcel.code = code
    parcel.status = "ready"
    parcel.draft_token_hash = None
    await parcel.save()

    ip_limit["upload"].add_ip(ip)
    emit_webhook_event(
        "share.created",
        {
            "code": parcel.code,
            "name": parcel.title or f"{parcel.file_count} files",
            "kind": "parcel",
            "file_count": parcel.file_count,
            "size": parcel.total_size,
            "expired_at": (
                parcel.expired_at.isoformat() if parcel.expired_at is not None else None
            ),
            "expired_count": parcel.expired_count,
        },
    )
    return APIResponse(
        detail={
            "code": parcel.code,
            "title": parcel.title,
            "file_count": parcel.file_count,
            "size": parcel.total_size,
        }
    )


@parcel_api.delete("/{parcel_id}")
async def cancel_draft_parcel(
    parcel_id: int,
    x_parcel_token: Optional[str] = Header(default=None),
):
    parcel = await Parcels.filter(id=parcel_id).first()
    if not parcel:
        raise HTTPException(status_code=404, detail="包裹不存在")
    if parcel.status != "draft":
        raise HTTPException(status_code=409, detail="已发布的包裹不能通过上传凭证删除")
    _verify_draft_token(parcel, x_parcel_token)

    storage: FileStorageInterface = storages[settings.file_storage]()
    await _delete_parcel_record(parcel, storage)
    return APIResponse(detail={"ok": True})


@parcel_api.get("/{code}/item/{item_id}")
async def download_parcel_item(
    code: str,
    item_id: int,
    key: str,
    ip: str = Depends(ip_limit["error"]),
):
    parcel = await _lookup_ready_parcel(code)
    if not parcel:
        ip_limit["error"].add_ip(ip)
        raise HTTPException(status_code=404, detail="包裹不存在")
    await _verify_parcel_pickup_key(parcel.code, key)

    if parcel.expired_at is not None and parcel.expired_count < 0:
        if parcel.expired_at < await get_now():
            raise HTTPException(status_code=404, detail="包裹已过期")

    item = await ParcelItems.filter(id=item_id, parcel_id=parcel.id).first()
    if not item:
        raise HTTPException(status_code=404, detail="文件不存在")

    storage: FileStorageInterface = storages[settings.file_storage]()
    download = await storage.get_file_response(_stored_item_file(item, parcel.code))
    resp = response_from_download(download, allow_ranges=parcel.expired_count < 0)
    resp.headers["X-Content-Type-Options"] = "nosniff"
    resp.headers["Cache-Control"] = "no-store"
    if "content-disposition" not in {k.lower() for k in resp.headers}:
        for k, v in build_attachment_headers(item.file_name).items():
            resp.headers[k] = v
    return resp


@parcel_api.get("/{code}/zip")
async def download_parcel_zip(
    code: str,
    key: str,
    ip: str = Depends(ip_limit["error"]),
):
    parcel = await _lookup_ready_parcel(code)
    if not parcel:
        ip_limit["error"].add_ip(ip)
        raise HTTPException(status_code=404, detail="包裹不存在")
    await _verify_parcel_pickup_key(parcel.code, key)

    if parcel.expired_at is not None and parcel.expired_count < 0:
        if parcel.expired_at < await get_now():
            raise HTTPException(status_code=404, detail="包裹已过期")

    items = await ParcelItems.filter(parcel_id=parcel.id).order_by("sort_order", "id").all()
    storage: FileStorageInterface = storages[settings.file_storage]()
    entries: list[ZipEntry] = []
    if parcel.note:
        entries.append(ZipEntry(arcname="note.txt", text_bytes=parcel.note.encode("utf-8")))
    for item in items:
        dl = await storage.get_file_response(_stored_item_file(item, parcel.code))
        entries.append(ZipEntry(arcname=item.file_name, download=dl))

    zip_name = f"{parcel.title or parcel.code}.zip"
    headers = build_attachment_headers(zip_name)
    headers["X-Content-Type-Options"] = "nosniff"
    headers["Cache-Control"] = "no-store"
    return StreamingResponse(
        stream_zip_entries(entries),
        media_type="application/zip",
        headers=headers,
    )


def build_parcel_select_payload(
    parcel: Parcels, items: list[ParcelItems], key: str
) -> dict:
    encoded_code = quote(parcel.code, safe="")
    encoded_key = quote(key, safe="")
    remaining = parcel.expired_count if parcel.expired_count > 0 else None
    return {
        "code": parcel.code,
        "name": parcel.title or f"{parcel.file_count} 个文件",
        "title": parcel.title,
        "note": parcel.note,
        "type": "parcel",
        "is_text": False,
        "is_parcel": True,
        "file_count": parcel.file_count,
        "size": parcel.total_size,
        "created_at": parcel.created_at,
        "expired_at": parcel.expired_at,
        "expired_count": parcel.expired_count,
        "used_count": parcel.used_count,
        "remaining_downloads": remaining,
        "content": None,
        "text": None,
        "download_url": f"/parcel/{encoded_code}/zip?key={encoded_key}",
        "zip_url": f"/parcel/{encoded_code}/zip?key={encoded_key}",
        "items": [
            {
                "id": item.id,
                "name": item.file_name,
                "size": item.size,
                "content_type": item.content_type,
                "download_url": f"/parcel/{encoded_code}/item/{item.id}?key={encoded_key}",
            }
            for item in items
        ],
    }
