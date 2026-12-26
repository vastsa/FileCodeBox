import base64
import hashlib
import hmac
import re
import uuid
from datetime import timedelta
from urllib.parse import unquote

from typing import Optional, Tuple, Union

from fastapi import APIRouter, Form, Request, UploadFile, File, Depends, HTTPException
from pydantic import BaseModel, ValidationError
from starlette import status
from starlette.background import BackgroundTask
from starlette.responses import JSONResponse, Response
from tortoise.expressions import Case, F, Q, When

from apps.base.auth import share_required_login
from apps.base.collect_views import _lookup_box_by_code, _public_box_info
from apps.base.models import FileCodes, ParcelItems, Parcels, UploadChunk, PresignUploadSession
from apps.base.p2p import _public_p2p_summary, p2p_manager
from apps.base.parcel_views import _lookup_ready_parcel, build_parcel_select_payload
from apps.base.quota import release_storage, reserve_storage
from apps.base.local_share import is_local_ref, should_skip_storage_delete
from apps.base.services import (
    PRESIGN_SESSION_EXPIRES,
    FileUploadService,
    get_stored_download,
    response_from_download,
    stored_file_of,
    validate_enc_meta,
    validate_file_size,
)
from apps.base.upload_sessions import retire_presign, serialized_upload, upload_guard
from core.storage import build_attachment_headers
from core.logger import logger
from apps.base.schemas import (
    SelectFileModel,
    InitChunkUploadModel,
    CompleteUploadModel,
    PresignUploadInitRequest,
)
from apps.base.file_validation import validate_file_type, validate_upload_file, validate_header_bytes
from apps.base.utils import (
    ip_limit,
    get_chunk_file_path_name,
    validate_expire_style,
    validate_expiration,
)
from core.response import APIResponse
from core.settings import settings
from core.storage import storages, FileStorageInterface
from core.webhooks import emit_webhook_event
from core.utils import (
    chunk_byte_count,
    get_file_url as get_proxy_file_url,
    get_select_token,
    get_now,
    sanitize_filename,
)

share_api = APIRouter(prefix="/share", tags=["分享"])


# ============ 公共服务层 ============


def normalize_share_code(code: str) -> str:
    return str(code or "").strip()


@share_api.post("/text/", dependencies=[Depends(share_required_login)])
async def share_text(
    text: str = Form(...),
    expire_value: int = Form(default=1, gt=0),
    expire_style: str = Form(default="day"),
    is_encrypted: bool = Form(default=False),
    enc_meta: Optional[str] = Form(default=None),
    burn_after_view: bool = Form(default=False),
    ip: str = Depends(ip_limit["upload"]),
):
    validate_expire_style(expire_style)
    text_size = len(text.encode("utf-8"))
    max_txt_size = 320 * 1024 if is_encrypted else 222 * 1024
    if text_size > max_txt_size:
        raise HTTPException(status_code=403, detail="内容过多,建议采用文件形式")

    validated_meta = validate_enc_meta(enc_meta) if is_encrypted else None
    code = await FileUploadService.create_text_share(
        text,
        expire_value,
        expire_style,
        is_encrypted=is_encrypted,
        enc_meta=validated_meta,
        burn_after_view=burn_after_view,
    )
    ip_limit["upload"].add_ip(ip)
    return APIResponse(detail={"code": code})


@share_api.post("/file/", dependencies=[Depends(share_required_login)])
async def share_file(
    expire_value: int = Form(default=1, gt=0),
    expire_style: str = Form(default="day"),
    is_encrypted: bool = Form(default=False),
    enc_meta: Optional[str] = Form(default=None),
    burn_after_view: bool = Form(default=False),
    file: UploadFile = File(...),
    ip: str = Depends(ip_limit["upload"]),
):
    file_size = await validate_file_size(file, settings.upload_size)
    validated_meta = validate_enc_meta(enc_meta) if is_encrypted else None
    if not is_encrypted:
        await validate_upload_file(file)
    validate_expire_style(expire_style)
    detail = await FileUploadService.create_file_share(
        file,
        size=file_size,
        expire_value=expire_value,
        expire_style=expire_style,
        is_encrypted=is_encrypted,
        enc_meta=validated_meta,
        burn_after_view=burn_after_view,
    )
    ip_limit["upload"].add_ip(ip)
    return APIResponse(detail=detail)


async def _burn_file_code_record(
    file_code: FileCodes, file_storage: FileStorageInterface
) -> None:
    try:
        if file_code.text is None and not should_skip_storage_delete(file_code):
            await file_storage.delete_file(stored_file_of(file_code))
    except Exception:
        logger.warning("阅后即焚物理文件删除失败 code=%s", file_code.code, exc_info=True)
    try:
        await file_code.delete()
    except Exception:
        logger.warning("阅后即焚记录删除失败 code=%s", file_code.code, exc_info=True)


async def get_code_file_by_code(
    code: str, check: bool = True
) -> Tuple[bool, Union[FileCodes, str]]:
    normalized_code = normalize_share_code(code)
    if not normalized_code:
        return False, "文件不存在"
    file_code = await FileCodes.filter(code=normalized_code).first()
    if not file_code and normalized_code.isascii() and normalized_code != normalized_code.upper():
        file_code = await FileCodes.filter(code=normalized_code.upper()).first()
    if not file_code:
        return False, "文件不存在"
    if await file_code.is_expired() and check:
        return False, "文件已过期"
    return True, file_code


async def consume_file_usage(file_code: FileCodes) -> bool:
    """原子校验分享状态并记录一次实际领取。"""
    now = await get_now()
    eligible = (
        Q(expired_count__gt=0)
        | Q(expired_count__lt=0, expired_at__gt=now)
        | Q(expired_count__lt=0, expired_at=None)
    )
    updated = await FileCodes.filter(Q(id=file_code.id) & eligible).update(
        expired_count=Case(
            When(expired_count__gt=0, then=F("expired_count") - 1),
            default=F("expired_count"),
        ),
        used_count=F("used_count") + 1,
    )
    if not updated:
        return False
    await file_code.refresh_from_db()
    is_text = file_code.text is not None
    remaining_downloads = (
        file_code.expired_count if file_code.expired_count > 0 else None
    )
    emit_webhook_event(
        "share.picked",
        {
            "code": file_code.code,
            "name": f"{file_code.prefix}{file_code.suffix}",
            "kind": "text" if is_text else "file",
            "size": file_code.size,
            "used_count": file_code.used_count,
            "remaining_downloads": remaining_downloads,
            "expired_at": (
                file_code.expired_at.isoformat()
                if file_code.expired_at is not None
                else None
            ),
        },
    )
    return True


def build_file_metadata(file_code: FileCodes) -> dict:
    is_text = file_code.text is not None
    remaining_downloads = (
        file_code.expired_count if file_code.expired_count > 0 else None
    )
    return {
        "code": file_code.code,
        "name": file_code.prefix + file_code.suffix,
        "size": file_code.size,
        "type": "text" if is_text else "file",
        "is_text": is_text,
        "is_encrypted": bool(file_code.is_encrypted),
        "enc_meta": file_code.enc_meta if file_code.is_encrypted else None,
        "burn_after_view": bool(file_code.burn_after_view),
        "created_at": file_code.created_at,
        "expired_at": file_code.expired_at,
        "expired_count": file_code.expired_count,
        "used_count": file_code.used_count,
        "remaining_downloads": remaining_downloads,
    }


async def build_select_detail(
    file_code: FileCodes, file_storage: FileStorageInterface
) -> dict:
    metadata = build_file_metadata(file_code)
    if file_code.text is not None:
        download_url = None
    elif (
        file_code.expired_count >= 0
        or is_local_ref(file_code)
        or file_code.is_encrypted
        or file_code.burn_after_view
    ):
        # 次数限制、NAS 引用、E2EE 与阅后即焚均须走代理下载，确保 no-store 与即时销毁。
        download_url = await get_proxy_file_url(file_code.code)
    else:
        download_url = await file_storage.get_file_url(stored_file_of(file_code))
    content = file_code.text if file_code.text is not None else None
    return {
        **metadata,
        "text": content if content is not None else download_url,
        "content": content,
        "download_url": download_url,
    }


@share_api.get("/metadata/")
async def get_file_metadata(code: str, ip: str = Depends(ip_limit["metadata"])):
    return await _resolve_metadata(code, ip)


@share_api.post("/metadata/")
async def post_file_metadata(
    data: SelectFileModel, ip: str = Depends(ip_limit["metadata"])
):
    return await _resolve_metadata(data.code, ip)


async def _resolve_metadata(code: str, ip: str):
    has, file_code = await get_code_file_by_code(code)
    if has:
        assert isinstance(file_code, FileCodes)
        ip_limit["metadata"].add_ip(ip)
        return APIResponse(detail=build_file_metadata(file_code))

    parcel = await _lookup_ready_parcel(code)
    if parcel and not await parcel.is_expired():
        ip_limit["metadata"].add_ip(ip)
        remaining = parcel.expired_count if parcel.expired_count > 0 else None
        return APIResponse(
            detail={
                "code": parcel.code,
                "name": parcel.title or f"{parcel.file_count} 个文件",
                "title": parcel.title,
                "size": parcel.total_size,
                "type": "parcel",
                "is_text": False,
                "is_parcel": True,
                "file_count": parcel.file_count,
                "created_at": parcel.created_at,
                "expired_at": parcel.expired_at,
                "expired_count": parcel.expired_count,
                "used_count": parcel.used_count,
                "remaining_downloads": remaining,
            }
        )

    box = await _lookup_box_by_code(code)
    if box and not await box.is_expired():
        ip_limit["metadata"].add_ip(ip)
        return APIResponse(
            detail={
                "code": box.drop_code,
                "type": "collect_box",
                **_public_box_info(box),
            }
        )

    p2p_room = p2p_manager.get_room(code)
    if p2p_room:
        ip_limit["metadata"].add_ip(ip)
        return APIResponse(detail=_public_p2p_summary(p2p_room))

    ip_limit["metadata"].add_ip(ip)
    return APIResponse(code=404, detail=file_code)




@share_api.get("/select/")
async def get_code_file(code: str, ip: str = Depends(ip_limit["error"])):
    file_storage: FileStorageInterface = storages[settings.file_storage]()
    has, file_code = await get_code_file_by_code(code)
    if not has:
        ip_limit["error"].add_ip(ip)
        return JSONResponse(APIResponse(code=404, detail=file_code).model_dump(), status_code=404)

    assert isinstance(file_code, FileCodes)
    if not await consume_file_usage(file_code):
        return JSONResponse(APIResponse(code=404, detail="文件已过期").model_dump(), status_code=404)
    if file_code.text is not None:
        filename = f"{file_code.prefix or 'Text'}{file_code.suffix or '.txt'}"
        return Response(
            content=file_code.text,
            media_type="text/plain",
            headers=build_attachment_headers(filename),
        )
    return response_from_download(
        await get_stored_download(file_code, file_storage), allow_ranges=file_code.expired_count < 0
    )


async def _consume_parcel_usage(parcel: Parcels) -> bool:
    now = await get_now()
    eligible = (
        Q(expired_count__gt=0)
        | Q(expired_count__lt=0, expired_at__gt=now)
        | Q(expired_count__lt=0, expired_at=None)
    )
    updated = await Parcels.filter(Q(id=parcel.id, status="ready") & eligible).update(
        expired_count=Case(
            When(expired_count__gt=0, then=F("expired_count") - 1),
            default=F("expired_count"),
        ),
        used_count=F("used_count") + 1,
    )
    if not updated:
        return False
    await parcel.refresh_from_db()
    remaining = parcel.expired_count if parcel.expired_count > 0 else None
    emit_webhook_event(
        "share.picked",
        {
            "code": parcel.code,
            "name": parcel.title or f"{parcel.file_count} files",
            "kind": "parcel",
            "file_count": parcel.file_count,
            "size": parcel.total_size,
            "used_count": parcel.used_count,
            "remaining_downloads": remaining,
            "expired_at": (
                parcel.expired_at.isoformat() if parcel.expired_at is not None else None
            ),
        },
    )
    return True


@share_api.post("/select/")
async def select_file(data: SelectFileModel, ip: str = Depends(ip_limit["error"])):
    file_storage: FileStorageInterface = storages[settings.file_storage]()
    has, file_code = await get_code_file_by_code(data.code)
    if not has:
        # Check multi-file parcels
        parcel = await _lookup_ready_parcel(data.code)
        if parcel:
            if await parcel.is_expired():
                ip_limit["error"].add_ip(ip)
                return APIResponse(code=404, detail="包裹已过期")
            if not await _consume_parcel_usage(parcel):
                return APIResponse(code=404, detail="包裹已过期")
            items = (
                await ParcelItems.filter(parcel_id=parcel.id)
                .order_by("sort_order", "id")
                .all()
            )
            key = await get_select_token(f"parcel:{parcel.code.upper()}", offset=0)
            return APIResponse(detail=build_parcel_select_payload(parcel, items, key))

        # Check reverse collect boxes (strictly public metadata only)
        box = await _lookup_box_by_code(data.code)
        if box and not await box.is_expired():
            return APIResponse(
                detail={
                    "code": box.drop_code,
                    "name": box.title,
                    "size": 0,
                    "type": "collect_box",
                    "is_text": False,
                    "content": None,
                    "download_url": None,
                    "created_at": box.created_at,
                    "expired_at": box.expires_at,
                    "expired_count": -1,
                    "used_count": box.submitted_count,
                    "remaining_downloads": None,
                    **_public_box_info(box),
                }
            )

        # Check active P2P direct transfer rooms
        p2p_room = p2p_manager.get_room(data.code)
        if p2p_room:
            return APIResponse(
                detail={
                    **_public_p2p_summary(p2p_room),
                    "content": None,
                    "download_url": None,
                    "created_at": None,
                    "expired_at": None,
                    "expired_count": -1,
                    "used_count": 0,
                    "remaining_downloads": None,
                }
            )

        ip_limit["error"].add_ip(ip)
        return APIResponse(code=404, detail=file_code)

    assert isinstance(file_code, FileCodes)
    detail = await build_select_detail(file_code, file_storage)
    download_url = detail.get("download_url")
    consumes_on_download = isinstance(download_url, str) and download_url.startswith(
        "/share/download?"
    )
    if not consumes_on_download and not await consume_file_usage(file_code):
        return APIResponse(code=404, detail="文件已过期")
    if not consumes_on_download:
        detail.update(build_file_metadata(file_code))
    if file_code.burn_after_view and file_code.text is not None:
        await _burn_file_code_record(file_code, file_storage)
        return JSONResponse(
            APIResponse(detail=detail).model_dump(mode="json"),
            headers={"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"},
        )
    if file_code.is_encrypted or file_code.burn_after_view:
        return JSONResponse(
            APIResponse(detail=detail).model_dump(mode="json"),
            headers={"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"},
        )
    return APIResponse(detail=detail)


@share_api.get("/download")
async def download_file(key: str, code: str, ip: str = Depends(ip_limit["error"])):
    file_storage: FileStorageInterface = storages[settings.file_storage]()
    normalized_code = normalize_share_code(code)
    # 同时接受当前窗口与上一窗口 token，避免时间窗边界竞态导致偶发 403。
    # 逐个常量时间比较（hmac.compare_digest），避免 set 成员判断的时序侧信道。
    valid_keys = [
        await get_select_token(normalized_code, offset=0),
        await get_select_token(normalized_code, offset=1),
    ]
    if not any(
        hmac.compare_digest(key.encode(), candidate.encode())
        for candidate in valid_keys
    ):
        ip_limit["error"].add_ip(ip)
        raise HTTPException(status_code=403, detail="下载鉴权失败")
    has, file_code = await get_code_file_by_code(normalized_code)
    if not has:
        return JSONResponse(APIResponse(code=404, detail=file_code).model_dump(), status_code=404)
    assert isinstance(file_code, FileCodes)
    if not await consume_file_usage(file_code):
        return JSONResponse(APIResponse(code=404, detail="文件已过期").model_dump(), status_code=404)
    if file_code.text is not None:
        resp: Response = JSONResponse(
            APIResponse(detail=file_code.text).model_dump(mode="json"),
            headers={"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"}
            if (file_code.is_encrypted or file_code.burn_after_view)
            else None,
        )
        if file_code.burn_after_view:
            await _burn_file_code_record(file_code, file_storage)
        return resp
    download_resp = response_from_download(
        await get_stored_download(file_code, file_storage),
        allow_ranges=file_code.expired_count < 0 and not file_code.burn_after_view,
    )
    if file_code.is_encrypted or file_code.burn_after_view:
        download_resp.headers["Cache-Control"] = "no-store"
        download_resp.headers["X-Content-Type-Options"] = "nosniff"
    if file_code.burn_after_view:
        existing_bg = getattr(download_resp, "background", None)

        async def _burn_after_send():
            if existing_bg is not None:
                await existing_bg()
            await _burn_file_code_record(file_code, file_storage)

        download_resp.background = BackgroundTask(_burn_after_send)
    return download_resp


chunk_api = APIRouter(prefix="/chunk", tags=["切片"])


async def parse_body_model(request: Request, model_class: type[BaseModel]):
    content_type = request.headers.get("content-type", "").lower()
    try:
        if "application/x-www-form-urlencoded" in content_type or "multipart/form-data" in content_type:
            payload = dict(await request.form())
        else:
            payload = await request.json()
        return model_class.model_validate(payload)
    except ValidationError as e:
        raise HTTPException(status_code=422, detail=e.errors())
    except Exception:
        raise HTTPException(status_code=400, detail="请求体格式错误")


async def parse_init_chunk_upload(request: Request) -> InitChunkUploadModel:
    return await parse_body_model(request, InitChunkUploadModel)


async def parse_complete_upload(request: Request) -> CompleteUploadModel:
    return await parse_body_model(request, CompleteUploadModel)


@chunk_api.post("/upload/init/", dependencies=[Depends(share_required_login)])
async def start_chunk_upload(
    request: Request, response: Response, data: InitChunkUploadModel = Depends(parse_init_chunk_upload)
):
    # A public file fingerprint is not proof of ownership. Only return a
    # previous session to a browser that already possesses its random ID.
    fingerprint = hashlib.sha256(f"{data.file_name}:{data.file_hash}".encode()).hexdigest()[:24]
    cookie = f"fcb_resume_{fingerprint}"
    # Bound the cookie header even after many different uploads in a day.
    others = [name for name in request.cookies if re.fullmatch(r"fcb_resume_[a-f0-9]{24}", name) and name != cookie]
    for stale in others[:-15]:
        response.delete_cookie(stale, path=request.url.path)
    previous = request.cookies.get(cookie)
    if previous:
        async with upload_guard(previous):
            result = await init_chunk_upload(data, previous)
    else:
        result = await init_chunk_upload(data)
    response.set_cookie(
        cookie, result.detail["upload_id"], httponly=True, samesite="strict",
        secure=request.url.scheme == "https", path=request.url.path,
        max_age=max(1, int(settings.chunk_expire_hours)) * 3600,
    )
    return result


MAX_CHUNK_BYTES = 16 * 1024 * 1024
MAX_CHUNKS = 10000


async def init_chunk_upload(data: InitChunkUploadModel, previous: str | None = None):
    safe_file_name = await sanitize_filename(unquote(data.file_name or ""))
    validate_file_type(safe_file_name)
    if data.file_size <= 0 or not 0 < data.chunk_size <= MAX_CHUNK_BYTES:
        raise HTTPException(400, "无效的文件大小或分片大小")
    if data.file_size > settings.upload_size:
        max_size_mb = settings.upload_size / (1024 * 1024)
        raise HTTPException(
            status_code=403, detail=f"文件大小超过限制，最大为 {max_size_mb:.2f} MB"
        )

    total_chunks = (data.file_size + data.chunk_size - 1) // data.chunk_size
    if total_chunks > MAX_CHUNKS:
        raise HTTPException(400, "分片数量超过上限，请增大分片大小")

    # Only resume identifiers that can be checked against the merged bytes.
    checksum = data.file_hash
    if re.fullmatch(r"[0-9a-f]{64}", checksum):
        checksum = "sha256:" + base64.b64encode(bytes.fromhex(checksum)).decode()
    elif not re.fullmatch(r"md5:[0-9a-f]{32}", checksum):
        previous = None  # Legacy sample fingerprints cannot safely skip parts.
        checksum = "legacy"
    if previous:
        existing = await UploadChunk.filter(
            upload_id=previous, chunk_index=-1, completed=False,
            chunk_hash__in=[data.file_hash, checksum], file_size=data.file_size,
            file_name=safe_file_name, save_path__isnull=False,
        ).first()
        if existing and existing.save_path and existing.chunk_size <= MAX_CHUNK_BYTES:
            await reserve_storage(
                f"chunk:{previous}", existing.file_size,
                ttl_seconds=max(1, int(settings.chunk_expire_hours)) * 3600,
            )
            # Legacy SHA-shaped values could be samples. On resume the full
            # content must match, even for clients using the old wire format.
            existing.chunk_hash = checksum
            existing.created_at = await get_now()
            await existing.save(update_fields=["chunk_hash", "created_at"])
            uploaded = await UploadChunk.filter(
                upload_id=previous, completed=True, chunk_index__gte=0
            ).values_list("chunk_index", flat=True)
            return APIResponse(detail={
                "existed": False, "upload_id": previous, "chunk_size": existing.chunk_size,
                "total_chunks": existing.total_chunks, "uploaded_chunks": list(uploaded),
            })

    # 创建新的上传会话
    upload_id = uuid.uuid4().hex
    reservation_token = f"chunk:{upload_id}"
    chunk_expire_seconds = max(1, int(getattr(settings, "chunk_expire_hours", 24))) * 3600
    await reserve_storage(
        reservation_token, data.file_size, ttl_seconds=chunk_expire_seconds
    )
    _, _, _, safe_file_name, save_path = await get_chunk_file_path_name(
        data.file_name, upload_id
    )
    try:
        await UploadChunk.create(
            upload_id=upload_id,
            chunk_index=-1,
            total_chunks=total_chunks,
            file_size=data.file_size,
            chunk_size=data.chunk_size,
            chunk_hash=data.file_hash if checksum.startswith("sha256:") else checksum,
            file_name=safe_file_name,
            save_path=save_path,
        )
    except Exception:
        await release_storage(reservation_token)
        raise
    return APIResponse(
        detail={
            "existed": False,
            "upload_id": upload_id,
            "chunk_size": data.chunk_size,
            "total_chunks": total_chunks,
            "uploaded_chunks": [],
        }
    )


@chunk_api.post(
    "/upload/chunk/{upload_id}/{chunk_index}",
    dependencies=[Depends(share_required_login)],
)
@serialized_upload
async def upload_chunk(
    upload_id: str,
    chunk_index: int,
    chunk: UploadFile = File(...),
):
    # 获取上传会话信息
    chunk_info = await UploadChunk.filter(upload_id=upload_id, chunk_index=-1).first()
    if not chunk_info:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="上传会话不存在")
    if chunk_info.completed:
        raise HTTPException(409, "上传会话已完成，仅待清理")
    if not 0 < chunk_info.chunk_size <= MAX_CHUNK_BYTES or chunk_info.total_chunks > MAX_CHUNKS:
        raise HTTPException(400, "分片配置超限，请重新上传")
    if chunk_info.file_size > settings.upload_size:
        max_size_mb = settings.upload_size / (1024 * 1024)
        raise HTTPException(
            status_code=403, detail=f"文件大小超过限制，最大为 {max_size_mb:.2f} MB"
        )

    await reserve_storage(
        f"chunk:{upload_id}",
        chunk_info.file_size,
        ttl_seconds=max(1, int(getattr(settings, "chunk_expire_hours", 24))) * 3600,
    )

    # 检查分片索引有效性
    if chunk_index < 0 or chunk_index >= chunk_info.total_chunks:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, detail="无效的分片索引")

    # 检查是否已上传（支持断点续传）
    existing_chunk = await UploadChunk.filter(
        upload_id=upload_id, chunk_index=chunk_index, completed=True
    ).first()
    if existing_chunk:
        return APIResponse(
            detail={"chunk_hash": existing_chunk.chunk_hash, "skipped": True}
        )

    expected_size = chunk_byte_count(chunk_info.file_size, chunk_info.chunk_size, chunk_index)
    # 校验当前分片的准确长度，最后一片可以短于约定的分片大小。
    chunk_data = await chunk.read(expected_size + 1)
    if len(chunk_data) != expected_size:
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST,
            detail=f"分片大小不符: 期望 {expected_size}",
        )
    if chunk_index == 0:
        validate_header_bytes(chunk_info.file_name, None, chunk_data[:64])

    chunk_hash = hashlib.sha256(chunk_data).hexdigest()

    save_path = chunk_info.save_path

    # 保存分片到存储
    storage = storages[settings.file_storage]()
    try:
        await storage.save_chunk(
            upload_id, chunk_index, chunk_data, chunk_hash, save_path
        )
    except Exception as e:
        raise HTTPException(
            status.HTTP_500_INTERNAL_SERVER_ERROR, detail=f"分片保存失败: {str(e)}"
        )

    # 更新或创建分片记录（保存成功后再记录）
    await UploadChunk.update_or_create(
        upload_id=upload_id,
        chunk_index=chunk_index,
        defaults={
            "chunk_hash": chunk_hash,
            "completed": True,
            "file_size": chunk_info.file_size,
            "total_chunks": chunk_info.total_chunks,
            "chunk_size": chunk_info.chunk_size,
            "file_name": chunk_info.file_name,
            "save_path": chunk_info.save_path,
        },
    )
    return APIResponse(detail={"chunk_hash": chunk_hash})


@chunk_api.delete("/upload/{upload_id}", dependencies=[Depends(share_required_login)])
@serialized_upload
async def cancel_upload(upload_id: str):
    """取消上传并清理临时文件"""
    chunk_info = await UploadChunk.filter(upload_id=upload_id, chunk_index=-1).first()
    if not chunk_info:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="上传会话不存在")

    save_path = chunk_info.save_path

    # 清理存储中的临时文件
    storage = storages[settings.file_storage]()
    if save_path:
        try:
            await storage.clean_chunks(upload_id, save_path)
        except Exception:
            logger.warning("取消分片上传：清理分片文件失败 upload_id=%s", upload_id, exc_info=True)
            raise HTTPException(503, "分片清理失败，请稍后重试")

    # 清理数据库记录
    await UploadChunk.filter(upload_id=upload_id).delete()
    await release_storage(f"chunk:{upload_id}")

    return APIResponse(detail={"message": "上传已取消"})


@chunk_api.get(
    "/upload/status/{upload_id}", dependencies=[Depends(share_required_login)]
)
async def get_upload_status(upload_id: str):
    """获取上传状态"""
    chunk_info = await UploadChunk.filter(upload_id=upload_id, chunk_index=-1).first()
    if not chunk_info:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="上传会话不存在")

    # 获取已上传的分片列表
    uploaded_chunks = await UploadChunk.filter(
        upload_id=upload_id, completed=True, chunk_index__gte=0
    ).values_list("chunk_index", flat=True)

    return APIResponse(
        detail={
            "upload_id": upload_id,
            "file_name": chunk_info.file_name,
            "file_size": chunk_info.file_size,
            "chunk_size": chunk_info.chunk_size,
            "total_chunks": chunk_info.total_chunks,
            "uploaded_chunks": list(uploaded_chunks),
            "progress": len(uploaded_chunks) / max(1, chunk_info.total_chunks) * 100,
        }
    )


@chunk_api.post(
    "/upload/complete/{upload_id}", dependencies=[Depends(share_required_login)]
)
@serialized_upload
async def complete_upload(
    upload_id: str,
    data: CompleteUploadModel = Depends(parse_complete_upload),
    ip: str = Depends(ip_limit["upload"]),
):
    # 获取上传基本信息
    chunk_info = await UploadChunk.filter(upload_id=upload_id, chunk_index=-1).first()
    if not chunk_info:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="上传会话不存在")
    if chunk_info.completed:
        raise HTTPException(409, "上传会话已完成，仅待清理")
    if not 0 < chunk_info.chunk_size <= MAX_CHUNK_BYTES or not 0 < chunk_info.total_chunks <= MAX_CHUNKS:
        raise HTTPException(400, "分片配置超限，请重新上传")
    validate_expire_style(data.expire_style)
    detail = await FileUploadService.complete_chunked_upload(
        upload_id, chunk_info, data.expire_value, data.expire_style
    )
    ip_limit["upload"].add_ip(ip)
    return APIResponse(detail=detail)


# ============ 预签名上传API ============
presign_api = APIRouter(prefix="/presign", tags=["预签名上传"])


def build_proxy_upload_urls(upload_id: str) -> dict:
    proxy_upload_url = f"/presign/upload/proxy/{upload_id}"
    return {
        "proxy_upload_url": proxy_upload_url,
        "legacy_proxy_upload_url": f"/api{proxy_upload_url}",
    }


async def _get_valid_session(
    upload_id: str, expected_mode: Optional[str] = None
) -> PresignUploadSession:
    """获取并验证会话"""
    session = await PresignUploadSession.filter(upload_id=upload_id).first()
    if not session or session.mode == "cleanup":
        raise HTTPException(404, "上传会话不存在")
    if await session.is_expired():
        await retire_presign(session, storages[settings.file_storage]())
        raise HTTPException(404, "上传会话已过期")
    if expected_mode and session.mode != expected_mode:
        raise HTTPException(400, f"此会话不支持{expected_mode}模式")
    return session


@presign_api.post("/upload/init", dependencies=[Depends(share_required_login)])
async def presign_upload_init(
    data: PresignUploadInitRequest, ip: str = Depends(ip_limit["upload"])
):
    """初始化预签名上传，S3返回直传URL，其他存储返回代理URL"""
    validate_file_type(await sanitize_filename(unquote(data.file_name)))
    if data.file_size > settings.upload_size:
        raise HTTPException(
            403,
            f"文件大小超过限制，最大为 {settings.upload_size / (1024 * 1024):.2f} MB",
        )
    validate_expire_style(data.expire_style)
    await validate_expiration(data.expire_value, data.expire_style)

    upload_id = uuid.uuid4().hex
    reservation_token = f"presign:{upload_id}"
    await reserve_storage(
        reservation_token, data.file_size, ttl_seconds=PRESIGN_SESSION_EXPIRES
    )
    try:
        path, _, _, filename, save_path = await FileUploadService.generate_file_path(
            data.file_name, upload_id
        )
        storage: FileStorageInterface = storages[settings.file_storage]()
        presigned_url = await storage.generate_presigned_upload_url(
            save_path, PRESIGN_SESSION_EXPIRES, file_size=data.file_size
        )
        mode = "direct" if presigned_url else "proxy"
        proxy_urls = build_proxy_upload_urls(upload_id)
        upload_url = presigned_url or proxy_urls["proxy_upload_url"]
        await PresignUploadSession.create(
            upload_id=upload_id,
            file_name=filename,
            file_size=data.file_size,
            save_path=save_path,
            mode=mode,
            expire_value=data.expire_value,
            expire_style=data.expire_style,
            expires_at=await get_now() + timedelta(seconds=PRESIGN_SESSION_EXPIRES),
        )
    except Exception:
        await release_storage(reservation_token)
        raise

    ip_limit["upload"].add_ip(ip)
    detail = {
        "upload_id": upload_id,
        "upload_url": upload_url,
        "mode": mode,
        "expires_in": PRESIGN_SESSION_EXPIRES,
    }
    if mode == "proxy":
        detail.update(proxy_urls)

    return APIResponse(
        detail=detail
    )


@presign_api.put(
    "/upload/proxy/{upload_id}", dependencies=[Depends(share_required_login)]
)
@serialized_upload
async def presign_upload_proxy(
    upload_id: str, file: UploadFile = File(...), ip: str = Depends(ip_limit["upload"])
):
    """代理模式上传，服务器转存到存储后端"""
    session = await _get_valid_session(upload_id, expected_mode="proxy")
    code = await FileUploadService.commit_proxy_upload(session, file)
    ip_limit["upload"].add_ip(ip)
    return APIResponse(detail={"code": code, "name": session.file_name})


@presign_api.post(
    "/upload/confirm/{upload_id}", dependencies=[Depends(share_required_login)]
)
@serialized_upload
async def presign_upload_confirm(upload_id: str, ip: str = Depends(ip_limit["upload"])):
    """直传确认，客户端完成S3直传后调用获取分享码"""
    session = await _get_valid_session(upload_id, expected_mode="direct")
    code = await FileUploadService.confirm_direct_upload(session)
    ip_limit["upload"].add_ip(ip)
    return APIResponse(detail={"code": code, "name": session.file_name})


@presign_api.get(
    "/upload/status/{upload_id}", dependencies=[Depends(share_required_login)]
)
async def presign_upload_status(upload_id: str):
    """查询上传会话状态"""
    session = await PresignUploadSession.filter(upload_id=upload_id).first()
    if not session or session.mode == "cleanup":
        raise HTTPException(404, "上传会话不存在")

    return APIResponse(
        detail={
            "upload_id": session.upload_id,
            "file_name": session.file_name,
            "file_size": session.file_size,
            "mode": session.mode,
            "created_at": session.created_at.isoformat(),
            "expires_at": session.expires_at.isoformat(),
            "is_expired": await session.is_expired(),
        }
    )


@presign_api.delete("/upload/{upload_id}", dependencies=[Depends(share_required_login)])
@serialized_upload
async def presign_upload_cancel(upload_id: str):
    """取消上传会话"""
    session = await PresignUploadSession.filter(upload_id=upload_id).first()
    if not session or session.mode == "cleanup":
        raise HTTPException(404, "上传会话不存在")

    await retire_presign(session, storages[settings.file_storage]())
    return APIResponse(detail={"message": "上传会话已取消"})
