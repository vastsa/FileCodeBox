"""Reverse Collect Box endpoints: create, write-isolated drop submit, and owner management."""
from __future__ import annotations

import hashlib
import hmac
import os
import secrets
import uuid
from typing import Optional
from urllib.parse import quote

from fastapi import APIRouter, Depends, File, Form, Header, HTTPException, Query, UploadFile
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field
from starlette.responses import StreamingResponse
from tortoise.expressions import F, Q

from apps.base.auth import share_required_login
from apps.base.collect_events import notify_box_submission
from apps.base.file_validation import validate_file_type, validate_upload_file
from apps.base.models import CollectBoxes, CollectSubmissions
from apps.base.quota import release_storage, reserve_storage
from apps.base.services import (
    FileUploadService,
    response_from_download,
    validate_file_size,
)
from apps.base.utils import (
    build_file_path,
    get_random_code,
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
from core.utils import get_now, sanitize_filename
from core.webhooks import emit_webhook_event
from core.zip_stream import ZipEntry, stream_zip_entries

collect_api = APIRouter(prefix="/collect", tags=["收件箱"])

MAX_COLLECT_FILES = 100
MAX_COLLECT_DESC_LEN = 2000
MAX_SENDER_NOTE_LEN = 200
TEXT_SUBMISSION_MAX_BYTES = 222 * 1024
_ALLOWED_BOX_EXPIRE_STYLES = {"day", "hour", "minute", "forever"}


class CollectCreateRequest(BaseModel):
    title: str = Field(..., min_length=1, max_length=120)
    description: str = Field(default="", max_length=MAX_COLLECT_DESC_LEN)
    max_files: int = Field(default=20, ge=1, le=MAX_COLLECT_FILES)
    max_file_size: int = Field(default=0, ge=0)
    allowed_exts: list[str] = Field(default_factory=lambda: ["*"])
    expire_value: int = Field(default=1, gt=0)
    expire_style: str = Field(default="day")


class CollectToggleRequest(BaseModel):
    is_closed: Optional[bool] = None


def _hash_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _normalize_exts(exts: list[str] | None) -> list[str]:
    if not exts:
        return ["*"]
    cleaned: list[str] = []
    for raw in exts:
        item = str(raw or "").strip().lower()
        if not item:
            continue
        if item == "*":
            return ["*"]
        if item not in cleaned:
            cleaned.append(item[:32])
    return cleaned or ["*"]


def _check_box_allowed_ext(filename: str, content_type: str, allowed_exts: list[str]) -> None:
    if not allowed_exts or "*" in allowed_exts:
        return
    ext = os.path.splitext(filename)[1].lower()
    mime = (content_type or "").split(";", 1)[0].strip().lower()
    for rule in allowed_exts:
        r = str(rule).strip().lower()
        if not r:
            continue
        if r.endswith("/*") and mime.startswith(r[:-1]):
            return
        if r.startswith(".") and ext == r:
            return
        if not r.startswith(".") and ext == f".{r}":
            return
    raise HTTPException(
        status_code=403,
        detail=f"该收件箱仅接收以下类型：{', '.join(allowed_exts)}",
    )


async def _lookup_box_by_code(drop_code: str) -> CollectBoxes | None:
    raw = str(drop_code or "").strip()
    if not raw:
        return None
    box = await CollectBoxes.filter(drop_code=raw).first()
    if not box and raw.isascii() and raw != raw.upper():
        box = await CollectBoxes.filter(drop_code=raw.upper()).first()
    return box


def _public_box_info(box: CollectBoxes) -> dict:
    """Strictly write-isolated public metadata (never exposes submissions)."""
    return {
        "drop_code": box.drop_code,
        "title": box.title,
        "description": box.description,
        "max_files": box.max_files,
        "submitted_count": box.submitted_count,
        "remaining_slots": max(0, box.max_files - box.submitted_count),
        "max_file_size": box.max_file_size,
        "allowed_exts": box.allowed_exts if isinstance(box.allowed_exts, list) else ["*"],
        "expires_at": box.expires_at,
        "is_closed": bool(box.is_closed),
    }


async def _resolve_managed_box(
    x_collect_token: str | None,
    token_query: str | None = None,
) -> tuple[CollectBoxes, str]:
    raw_token = (x_collect_token or token_query or "").strip()
    if not raw_token:
        raise HTTPException(status_code=404, detail="收件箱不存在")
    token_hash = _hash_token(raw_token)
    box = await CollectBoxes.filter(manage_token_hash=token_hash).first()
    if not box or not hmac.compare_digest(box.manage_token_hash, token_hash):
        raise HTTPException(status_code=404, detail="收件箱不存在")
    return box, raw_token


def _stored_submission_file(sub: CollectSubmissions, code: str = "") -> StoredFile:
    return StoredFile(
        file_path=sub.file_path,
        uuid_file_name=sub.uuid_file_name,
        code=code,
        prefix=sub.prefix,
        suffix=sub.suffix,
    )


async def _delete_box_record(box: CollectBoxes, storage: FileStorageInterface) -> None:
    submissions = await CollectSubmissions.filter(box_id=box.id).all()
    for sub in submissions:
        if sub.text is not None or not sub.file_path or not sub.uuid_file_name:
            continue
        try:
            await storage.delete_file(_stored_submission_file(sub, box.drop_code))
        except Exception:
            logger.warning(
                "删除收件箱文件失败 box=%s sub=%s",
                box.drop_code,
                sub.id,
                exc_info=True,
            )
    await CollectSubmissions.filter(box_id=box.id).delete()
    await box.delete()


@collect_api.post("/create", dependencies=[Depends(share_required_login)])
async def create_collect_box(
    data: CollectCreateRequest,
    ip: str = Depends(ip_limit["upload"]),
):
    title = data.title.strip()
    if not title:
        raise HTTPException(status_code=400, detail="收件箱标题不能为空")
    if data.expire_style not in _ALLOWED_BOX_EXPIRE_STYLES:
        raise HTTPException(status_code=400, detail="收件箱过期方式仅支持 day / hour / minute / forever")
    validate_expire_style(data.expire_style)
    seconds = await validate_expiration(data.expire_value, data.expire_style)

    site_limit = int(settings.upload_size)
    if data.max_file_size > site_limit:
        max_mb = site_limit / (1024 * 1024)
        raise HTTPException(
            status_code=400, detail=f"单文件上限不能超过站点限制（{max_mb:.2f} MB）"
        )

    now = await get_now()
    import datetime

    expires_at = (
        now + datetime.timedelta(seconds=seconds) if seconds is not None else None
    )
    drop_code = await get_random_code()
    manage_token = secrets.token_urlsafe(32)
    allowed_exts = _normalize_exts(data.allowed_exts)

    box = await CollectBoxes.create(
        drop_code=drop_code,
        manage_token_hash=_hash_token(manage_token),
        title=title,
        description=(data.description or "").strip(),
        max_files=data.max_files,
        max_file_size=data.max_file_size,
        allowed_exts=allowed_exts,
        submitted_count=0,
        total_size=0,
        expires_at=expires_at,
        is_closed=False,
    )
    ip_limit["upload"].add_ip(ip)
    return APIResponse(
        detail={
            "id": box.id,
            "manage_token": manage_token,
            **_public_box_info(box),
        }
    )


@collect_api.get("/manage/info")
async def manage_box_info(
    x_collect_token: Optional[str] = Header(default=None),
):
    box, raw_token = await _resolve_managed_box(x_collect_token)
    submissions = (
        await CollectSubmissions.filter(box_id=box.id).order_by("-created_at", "-id").all()
    )
    encoded_token = quote(raw_token, safe="")
    payload = {
        **_public_box_info(box),
        "total_size": box.total_size,
        "created_at": box.created_at,
        "zip_url": f"/collect/manage/zip?token={encoded_token}",
        "submissions": [
            {
                "id": sub.id,
                "name": sub.file_name or "Text",
                "kind": "text" if sub.text is not None else "file",
                "size": sub.size,
                "content_type": sub.content_type,
                "sender_note": sub.sender_note,
                "text": sub.text,
                "created_at": sub.created_at,
                "download_url": (
                    None
                    if sub.text is not None
                    else f"/collect/manage/item/{sub.id}?token={encoded_token}"
                ),
            }
            for sub in submissions
        ],
    }
    return JSONResponse(
        APIResponse(detail=payload).model_dump(mode="json"),
        headers={"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"},
    )


@collect_api.get("/manage/item/{submission_id}")
async def manage_download_item(
    submission_id: int,
    token: Optional[str] = Query(default=None),
    x_collect_token: Optional[str] = Header(default=None),
):
    box, _ = await _resolve_managed_box(x_collect_token, token)
    sub = await CollectSubmissions.filter(id=submission_id, box_id=box.id).first()
    if not sub:
        raise HTTPException(status_code=404, detail="投递记录不存在")
    if sub.text is not None:
        from fastapi.responses import Response

        return Response(
            content=sub.text,
            media_type="text/plain; charset=utf-8",
            headers={
                "X-Content-Type-Options": "nosniff",
                "Cache-Control": "no-store",
                "Referrer-Policy": "no-referrer",
            },
        )
    storage: FileStorageInterface = storages[settings.file_storage]()
    dl = await storage.get_file_response(_stored_submission_file(sub, box.drop_code))
    resp = response_from_download(dl, allow_ranges=True)
    resp.headers["X-Content-Type-Options"] = "nosniff"
    resp.headers["Cache-Control"] = "no-store"
    resp.headers["Referrer-Policy"] = "no-referrer"
    if "content-disposition" not in {k.lower() for k in resp.headers}:
        for k, v in build_attachment_headers(sub.file_name or "download").items():
            resp.headers[k] = v
    return resp


@collect_api.get("/manage/zip")
async def manage_download_zip(
    token: Optional[str] = Query(default=None),
    x_collect_token: Optional[str] = Header(default=None),
):
    box, _ = await _resolve_managed_box(x_collect_token, token)
    submissions = await CollectSubmissions.filter(box_id=box.id).order_by("id").all()
    storage: FileStorageInterface = storages[settings.file_storage]()
    entries: list[ZipEntry] = []
    for sub in submissions:
        if sub.text is not None:
            arcname = f"note-{sub.id}.txt"
            entries.append(ZipEntry(arcname=arcname, text_bytes=sub.text.encode("utf-8")))
        else:
            dl = await storage.get_file_response(_stored_submission_file(sub, box.drop_code))
            entries.append(ZipEntry(arcname=sub.file_name or f"file-{sub.id}", download=dl))

    headers = build_attachment_headers(f"{box.title or box.drop_code}.zip")
    headers["X-Content-Type-Options"] = "nosniff"
    headers["Cache-Control"] = "no-store"
    headers["Referrer-Policy"] = "no-referrer"
    return StreamingResponse(
        stream_zip_entries(entries),
        media_type="application/zip",
        headers=headers,
    )


@collect_api.post("/manage/toggle")
async def manage_toggle_box(
    data: CollectToggleRequest,
    x_collect_token: Optional[str] = Header(default=None),
):
    box, _ = await _resolve_managed_box(x_collect_token)
    box.is_closed = (not box.is_closed) if data.is_closed is None else bool(data.is_closed)
    await box.save(update_fields=["is_closed"])
    return APIResponse(detail={"is_closed": box.is_closed})


@collect_api.delete("/manage")
async def manage_delete_box(
    x_collect_token: Optional[str] = Header(default=None),
):
    box, _ = await _resolve_managed_box(x_collect_token)
    storage: FileStorageInterface = storages[settings.file_storage]()
    await _delete_box_record(box, storage)
    return APIResponse(detail={"ok": True})


@collect_api.get("/{drop_code}")
async def get_collect_box_public(
    drop_code: str,
    ip: str = Depends(ip_limit["metadata"]),
):
    box = await _lookup_box_by_code(drop_code)
    if not box or await box.is_expired():
        ip_limit["metadata"].add_ip(ip)
        raise HTTPException(status_code=404, detail="收件箱不存在或已过期")
    return APIResponse(detail=_public_box_info(box))


@collect_api.post("/{drop_code}/submit")
async def submit_to_collect_box(
    drop_code: str,
    file: Optional[UploadFile] = File(default=None),
    text: Optional[str] = Form(default=None),
    sender_note: str = Form(default=""),
    ip: str = Depends(ip_limit["upload"]),
):
    box = await _lookup_box_by_code(drop_code)
    if not box or await box.is_expired():
        raise HTTPException(status_code=404, detail="收件箱不存在或已过期")
    if box.is_closed:
        raise HTTPException(status_code=409, detail="该收件箱已封箱，停止接收新投递")

    note = (sender_note or "").strip()[:MAX_SENDER_NOTE_LEN]
    has_file = file is not None and bool(file.filename)
    has_text = text is not None and text.strip() != ""
    if has_file == has_text:
        raise HTTPException(status_code=400, detail="请提交单个文件或一段文本")

    effective_max_size = (
        min(int(box.max_file_size), int(settings.upload_size))
        if int(box.max_file_size or 0) > 0
        else int(settings.upload_size)
    )
    allowed_exts = box.allowed_exts if isinstance(box.allowed_exts, list) else ["*"]

    # Validate inputs before reserving a slot
    safe_name = ""
    file_size = 0
    content_type = "text/plain"
    if has_file:
        assert file is not None
        safe_name = await sanitize_filename(
            (file.filename or "file").rsplit("/", 1)[-1].rsplit("\\", 1)[-1]
        )
        content_type = file.content_type or "application/octet-stream"
        _check_box_allowed_ext(safe_name, content_type, allowed_exts)
        validate_file_type(safe_name, content_type)
        file_size = await validate_file_size(file, effective_max_size)
        await validate_upload_file(file)
    else:
        assert text is not None
        file_size = len(text.encode("utf-8"))
        if file_size > TEXT_SUBMISSION_MAX_BYTES:
            raise HTTPException(status_code=413, detail="文本内容过多，请改用文件提交")

    # Atomically reserve one slot against race conditions
    now = await get_now()
    slot_updated = await CollectBoxes.filter(
        Q(id=box.id)
        & Q(is_closed=False)
        & Q(submitted_count__lt=box.max_files)
        & (Q(expires_at__isnull=True) | Q(expires_at__gt=now))
    ).update(submitted_count=F("submitted_count") + 1)
    if not slot_updated:
        raise HTTPException(status_code=409, detail="该收件箱已满或已关闭")

    quota_token = f"collect:{box.id}:{uuid.uuid4().hex}"
    saved_path: str | None = None
    saved_uuid: str | None = None
    storage = FileUploadService._storage()
    try:
        await reserve_storage(quota_token, file_size, ttl_seconds=3600)
        if has_file:
            assert file is not None
            path, suffix, prefix, uuid_file_name, save_path = await build_file_path(
                safe_name, uuid.uuid4().hex
            )
            await storage.save_file(file.file, save_path, content_type)
            saved_path = path
            saved_uuid = uuid_file_name
            await CollectSubmissions.create(
                box_id=box.id,
                file_name=safe_name,
                prefix=prefix,
                suffix=suffix,
                uuid_file_name=uuid_file_name,
                file_path=path,
                text=None,
                size=file_size,
                content_type=content_type,
                sender_note=note,
            )
            display_name = safe_name
            kind = "file"
        else:
            assert text is not None
            await CollectSubmissions.create(
                box_id=box.id,
                file_name="Text",
                prefix="Text",
                suffix=".txt",
                text=text,
                size=file_size,
                content_type="text/plain",
                sender_note=note,
            )
            display_name = "Text"
            kind = "text"

        await CollectBoxes.filter(id=box.id).update(total_size=F("total_size") + file_size)
        await box.refresh_from_db()
    except Exception:
        if saved_path and saved_uuid:
            try:
                await storage.delete_file(
                    StoredFile(file_path=saved_path, uuid_file_name=saved_uuid)
                )
            except Exception:
                logger.warning("收件箱文件回滚失败 box=%s", box.drop_code, exc_info=True)
        await CollectBoxes.filter(id=box.id, submitted_count__gt=0).update(
            submitted_count=F("submitted_count") - 1
        )
        raise
    finally:
        await release_storage(quota_token)

    ip_limit["upload"].add_ip(ip)
    notify_box_submission(box.id)
    emit_webhook_event(
        "collect.submitted",
        {
            "code": box.drop_code,
            "title": box.title,
            "name": display_name,
            "kind": kind,
            "size": file_size,
            "submitted_count": box.submitted_count,
            "max_files": box.max_files,
        },
    )
    return APIResponse(
        detail={
            "ok": True,
            "name": display_name,
            "size": file_size,
            "submitted_count": box.submitted_count,
            "remaining_slots": max(0, box.max_files - box.submitted_count),
        }
    )
