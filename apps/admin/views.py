# @Time    : 2023/8/14 14:38
# @Author  : Lan
# @File    : views.py
# @Software: PyCharm
import asyncio
import datetime
from typing import Any
from collections import Counter
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException
from apps.admin.services import FileService, ConfigService, LocalFileService
from apps.admin.dependencies import (
    admin_required,
    get_admin_session,
    get_file_service,
    get_config_service,
    get_local_file_service,
)
from apps.admin.schemas import (
    IDData,
    IDsData,
    BatchUpdateFileData,
    BatchFilePolicyActionData,
    FilePolicyActionData,
    FileMetadataData,
    FileViewPresetData,
    FileViewPresetDeleteData,
    ShareItem,
    DeleteItem,
    LoginData,
    UpdateFileData,
    WebhookTestData,
)
from core.response import APIResponse
from apps.base.config import keyvalue_write_lock
from apps.base.dependencies import get_client_ip
from apps.base.collect_views import _delete_box_record
from apps.base.models import CollectBoxes, FileCodes, KeyValue, Parcels
from apps.base.parcel_views import _delete_parcel_record
from apps.base.quota import owned_storage_queryset
from core.storage import FileStorageInterface, storages
from tortoise.expressions import Q
from tortoise.functions import Count, Sum
from apps.admin.dependencies import (
    create_token,
    get_admin_session_expire_seconds,
    verify_token,
)
from core.logger import logger
from core.security import WEBHOOK_FORMATS, validate_webhook_url
from core.settings import settings
from core.utils import get_now, hash_password, password_needs_rehash, verify_password
from core.webhooks import send_webhook_once
from apps.base.utils import ip_limit

admin_api = APIRouter(
    prefix="/admin", tags=["管理"], dependencies=[Depends(admin_required)]
)


def _pick_query_text(*values: Optional[str]) -> Optional[str]:
    for value in values:
        normalized_value = str(value or "").strip()
        if normalized_value:
            return normalized_value
    return None


async def _verify_admin_password(password: str) -> None:
    checked_token, checked_secret = settings.admin_token, settings.jwt_secret
    if not await asyncio.to_thread(verify_password, password, checked_token):
        raise HTTPException(status_code=401, detail="密码错误")

    # 慢哈希放在锁外，签发会话前确认校验期间没有发生改密或密钥轮换。
    upgraded = None
    if password_needs_rehash(checked_token):
        try:
            upgraded = await asyncio.to_thread(hash_password, password)
        except Exception:
            logger.warning("口令哈希升级失败，保持旧格式", exc_info=True)

    async with keyvalue_write_lock:
        if (settings.admin_token, settings.jwt_secret) != (checked_token, checked_secret):
            raise HTTPException(status_code=401, detail="管理员凭据已变更，请重新登录")
        if not upgraded:
            return

        # 透明升级只能替换刚验证过的旧哈希，保留锁内读取的所有其他配置。
        record = await KeyValue.filter(key="settings").first()
        if record is None or not record.value or (
            record.value.get("admin_token"), record.value.get("jwt_secret")
        ) != (checked_token, checked_secret):
            raise HTTPException(status_code=401, detail="管理员凭据已变更，请重新登录")
        try:
            record.value = {**record.value, "admin_token": upgraded}
            await record.save()
            settings.admin_token = upgraded
            logger.info("管理员口令已升级为 scrypt 哈希")
        except Exception:
            logger.warning("口令哈希升级失败，保持旧格式", exc_info=True)


@admin_api.post("/login")
async def login(data: LoginData, ip: str = Depends(get_client_ip)):
    with ip_limit["login"].reserve_attempt(ip):
        await _verify_admin_password(data.password)

    expires_in = get_admin_session_expire_seconds()
    token = create_token({"is_admin": True}, expires_in=expires_in)
    return APIResponse(
        detail={
            "id": "admin",
            "username": "admin",
            "token": token,
            "token_type": "Bearer",
            "expires_at": verify_token(token)["exp"],
            "expires_in": expires_in,
        }
    )


@admin_api.get("/verify")
async def verify_admin(session: dict = Depends(get_admin_session)):
    return APIResponse(detail=session)


@admin_api.post("/logout")
async def logout_admin():
    return APIResponse(detail={"ok": True})


async def build_dashboard_recent_file(file_code: FileCodes) -> dict:
    is_expired = await file_code.is_expired()
    return {
        "id": file_code.id,
        "code": file_code.code,
        "name": file_code.prefix + file_code.suffix,
        "suffix": file_code.suffix,
        "size": file_code.size,
        "text": file_code.text is not None,
        "expired_at": file_code.expired_at,
        "expired_count": file_code.expired_count,
        "used_count": file_code.used_count,
        "created_at": file_code.created_at,
        "is_expired": is_expired,
    }


def _expired_predicate(now: datetime.datetime) -> Q:
    """SQL version of FileCodes.is_expired:
    expired_at IS NOT NULL AND ((expired_count < 0 AND expired_at < now) OR expired_count = 0)
    """
    return Q(expired_at__isnull=False) & (
        Q(expired_count__lt=0, expired_at__lt=now) | Q(expired_count=0)
    )


async def _sum_size(queryset) -> int:
    rows = await queryset.annotate(total=Sum("size")).values("total")
    return rows[0]["total"] or 0


@admin_api.get("/dashboard")
async def dashboard(file_service: FileService = Depends(get_file_service)):
    sys_start = await KeyValue.filter(key="sys_start").first()
    now = await get_now()
    today_start = now.replace(hour=0, minute=0, second=0, microsecond=0)
    yesterday_start = today_start - datetime.timedelta(days=1)
    yesterday_end = today_start - datetime.timedelta(microseconds=1)

    # 简单计数全部走 SQL 聚合，避免整表载入内存（D3）。
    total_files = await FileCodes.all().count()
    expired_count = await FileCodes.filter(_expired_predicate(now)).count()
    all_size = await _sum_size(owned_storage_queryset())
    used_count = (
        await FileCodes.all().annotate(total=Sum("used_count")).values("total")
    )[0]["total"] or 0
    text_count = await FileCodes.filter(text__isnull=False).count()
    chunked_count = await FileCodes.filter(is_chunked=True).count()
    yesterday_count = await FileCodes.filter(
        created_at__gte=yesterday_start, created_at__lte=yesterday_end
    ).count()
    yesterday_size = await _sum_size(
        owned_storage_queryset(
            FileCodes.filter(created_at__gte=yesterday_start, created_at__lte=yesterday_end)
        )
    )
    today_count = await FileCodes.filter(created_at__gte=today_start).count()
    today_size = await _sum_size(
        owned_storage_queryset(FileCodes.filter(created_at__gte=today_start))
    )

    suffix_rows = (
        await FileCodes.filter(text__isnull=True)
        .annotate(count=Count("id"))
        .values("suffix", "count")
    )
    suffix_counter = Counter(
        {((row["suffix"] or "file") or "file"): row["count"] for row in suffix_rows}
    )

    recent_file_codes = await FileCodes.all().order_by("-created_at").limit(8)
    # 健康摘要由服务分批加载，避免一次载入全部文件。
    health_summary = await file_service.build_file_health_summary(now=now)
    recent_activities = await file_service.list_admin_activities(limit=8)
    return APIResponse(
        detail={
            "total_files": total_files,
            "storage_used": str(all_size),
            "sys_uptime": sys_start.value if sys_start else None,
            "yesterday_count": yesterday_count,
            "yesterday_size": str(yesterday_size),
            "today_count": today_count,
            "today_size": str(today_size),
            "active_count": total_files - expired_count,
            "expired_count": expired_count,
            "text_count": text_count,
            "file_count": total_files - text_count,
            "chunked_count": chunked_count,
            "used_count": used_count,
            "storage_backend": settings.file_storage,
            "upload_size_limit": settings.upload_size,
            "open_upload": settings.open_upload,
            "enable_chunk": settings.enable_chunk,
            "max_save_seconds": settings.max_save_seconds,
            **health_summary,
            "health_summary": health_summary,
            "top_suffixes": [
                {"suffix": suffix, "count": count}
                for suffix, count in suffix_counter.most_common(8)
            ],
            "recent_files": [
                await build_dashboard_recent_file(file_code)
                for file_code in recent_file_codes
            ],
            "recent_activities": recent_activities["activities"],
        }
    )


@admin_api.get("/activities")
async def admin_activities(
    limit: int = 20,
    action: Optional[str] = None,
    targetType: Optional[str] = None,
    target_type: Optional[str] = None,
    keyword: Optional[str] = None,
    file_service: FileService = Depends(get_file_service),
):
    result = await file_service.list_admin_activities(
        limit=limit,
        action=action,
        target_type=_pick_query_text(targetType, target_type),
        keyword=keyword,
    )
    return APIResponse(detail=result)


@admin_api.delete("/file/delete")
async def file_delete(
    data: IDData,
    file_service: FileService = Depends(get_file_service),
):
    await file_service.delete_file(data.id)
    return APIResponse()


async def batch_delete_files(
    data: IDsData,
    file_service: FileService,
):
    if not data.ids:
        raise HTTPException(status_code=400, detail="请选择要删除的文件")
    result = await file_service.delete_files(data.ids)
    return APIResponse(detail=result)


@admin_api.delete("/file/batch-delete")
async def file_batch_delete(
    data: IDsData,
    file_service: FileService = Depends(get_file_service),
):
    return await batch_delete_files(data, file_service)


@admin_api.post("/file/batch-delete")
async def file_batch_delete_post(
    data: IDsData,
    file_service: FileService = Depends(get_file_service),
):
    return await batch_delete_files(data, file_service)


async def batch_update_files(
    data: BatchUpdateFileData,
    file_service: FileService,
):
    if not data.ids:
        raise HTTPException(status_code=400, detail="请选择要更新的文件")

    update_data: dict[str, Any] = {}
    fields_set = data.model_fields_set
    should_clear_expired_at = bool(data.clear_expired_at)

    if should_clear_expired_at:
        update_data["expired_at"] = None
        update_data["expired_count"] = -1
    elif "expired_at" in fields_set and data.expired_at != "":
        # schema 声明 Union[datetime, str]——透传两种形态，tortoise 均可序列化
        update_data["expired_at"] = data.expired_at

    if (
        not should_clear_expired_at
        and "expired_count" in fields_set
        and data.expired_count is not None
    ):
        update_data["expired_count"] = data.expired_count

    if not update_data:
        raise HTTPException(status_code=400, detail="请选择要更新的字段")

    result = await file_service.update_files(data.ids, update_data)
    return APIResponse(detail=result)


@admin_api.patch("/file/batch-update")
async def file_batch_update(
    data: BatchUpdateFileData,
    file_service: FileService = Depends(get_file_service),
):
    return await batch_update_files(data, file_service)


@admin_api.post("/file/batch-update")
async def file_batch_update_post(
    data: BatchUpdateFileData,
    file_service: FileService = Depends(get_file_service),
):
    return await batch_update_files(data, file_service)


async def apply_file_policy_action(
    data: FilePolicyActionData,
    file_service: FileService,
):
    download_limit = data.download_limit

    detail = await file_service.apply_file_policy_action(
        file_id=data.id,
        action=data.action,
        download_limit=download_limit,
    )
    return APIResponse(detail=detail)


@admin_api.patch("/file/policy-action")
async def file_policy_action(
    data: FilePolicyActionData,
    file_service: FileService = Depends(get_file_service),
):
    return await apply_file_policy_action(data, file_service)


@admin_api.post("/file/policy-action")
async def file_policy_action_post(
    data: FilePolicyActionData,
    file_service: FileService = Depends(get_file_service),
):
    return await apply_file_policy_action(data, file_service)


async def apply_batch_file_policy_action(
    data: BatchFilePolicyActionData,
    file_service: FileService,
):
    if not data.ids:
        raise HTTPException(status_code=400, detail="请选择要更新的文件")

    download_limit = data.download_limit

    result = await file_service.apply_files_policy_action(
        file_ids=data.ids,
        action=data.action,
        download_limit=download_limit,
    )
    return APIResponse(detail=result)


@admin_api.patch("/file/batch-policy-action")
async def file_batch_policy_action(
    data: BatchFilePolicyActionData,
    file_service: FileService = Depends(get_file_service),
):
    return await apply_batch_file_policy_action(data, file_service)


@admin_api.post("/file/batch-policy-action")
async def file_batch_policy_action_post(
    data: BatchFilePolicyActionData,
    file_service: FileService = Depends(get_file_service),
):
    return await apply_batch_file_policy_action(data, file_service)


@admin_api.get("/file/list")
async def file_list(
    page: int = 1,
    size: int = 10,
    keyword: str = "",
    status: str = "",
    type: str = "",
    health: str = "",
    sort_by: str = "created_at",
    sort_order: str = "desc",
    file_service: FileService = Depends(get_file_service),
):
    page = max(page, 1)
    size = min(max(size, 1), 100)
    files, total, summary = await file_service.list_files(
        page,
        size,
        keyword,
        status=status,
        file_type=type,
        health=health,
        sort_by=sort_by,
        sort_order=sort_order,
    )
    return APIResponse(
        detail={
            "page": page,
            "size": size,
            "data": files,
            "total": total,
            "summary": summary,
        }
    )


@admin_api.get("/file/detail")
async def file_detail(
    id: int,
    file_service: FileService = Depends(get_file_service),
):
    detail = await file_service.get_file_detail(id)
    return APIResponse(detail=detail)


@admin_api.post("/file/detail")
async def file_detail_post(
    data: IDData,
    file_service: FileService = Depends(get_file_service),
):
    detail = await file_service.get_file_detail(data.id)
    return APIResponse(detail=detail)


async def update_file_metadata(
    data: FileMetadataData,
    file_service: FileService,
):
    fields_set = data.model_fields_set
    update_note = "note" in fields_set
    update_tags = "tags" in fields_set
    if not update_note and not update_tags:
        raise HTTPException(status_code=400, detail="请选择要更新的元数据")

    detail = await file_service.update_file_metadata(
        file_id=data.id,
        note=data.note,
        tags=data.tags,
        update_note=update_note,
        update_tags=update_tags,
    )
    return APIResponse(detail=detail)


@admin_api.patch("/file/metadata")
async def file_metadata(
    data: FileMetadataData,
    file_service: FileService = Depends(get_file_service),
):
    return await update_file_metadata(data, file_service)


@admin_api.post("/file/metadata")
async def file_metadata_post(
    data: FileMetadataData,
    file_service: FileService = Depends(get_file_service),
):
    return await update_file_metadata(data, file_service)


@admin_api.get("/file/view-presets")
async def file_view_presets(
    file_service: FileService = Depends(get_file_service),
):
    result = await file_service.list_file_view_presets()
    return APIResponse(detail=result)


async def save_file_view_preset(
    data: FileViewPresetData,
    file_service: FileService,
):
    filters = data.filters if data.filters is not None else data.params
    preset = await file_service.save_file_view_preset(
        preset_id=data.id,
        name=data.name,
        filters=filters or {},
    )
    return APIResponse(detail=preset)


@admin_api.post("/file/view-presets")
async def file_view_presets_save(
    data: FileViewPresetData,
    file_service: FileService = Depends(get_file_service),
):
    return await save_file_view_preset(data, file_service)


@admin_api.patch("/file/view-presets")
async def file_view_presets_patch(
    data: FileViewPresetData,
    file_service: FileService = Depends(get_file_service),
):
    return await save_file_view_preset(data, file_service)


async def delete_file_view_preset(
    data: FileViewPresetDeleteData,
    file_service: FileService,
):
    result = await file_service.delete_file_view_preset(data.id)
    return APIResponse(detail=result)


@admin_api.delete("/file/view-presets")
async def file_view_presets_delete(
    data: FileViewPresetDeleteData,
    file_service: FileService = Depends(get_file_service),
):
    return await delete_file_view_preset(data, file_service)


@admin_api.post("/file/view-presets/delete")
async def file_view_presets_delete_post(
    data: FileViewPresetDeleteData,
    file_service: FileService = Depends(get_file_service),
):
    return await delete_file_view_preset(data, file_service)


@admin_api.get("/config/get")
async def get_config(
    config_service: ConfigService = Depends(get_config_service),
):
    return APIResponse(detail=config_service.get_config())


@admin_api.patch("/config/update")
async def update_config(
    data: dict,
    config_service: ConfigService = Depends(get_config_service),
    file_service: FileService = Depends(get_file_service),
):
    data.pop("themes_choices", None)
    saved_config = await config_service.update_config(data)
    await file_service.record_admin_activity(
        action="config.update",
        target_type="config",
        target_name="system",
        count=1,
        meta={"fields": sorted(data.keys())},
    )
    return APIResponse(detail=saved_config)


@admin_api.post("/webhook/test")
async def test_webhook(
    data: WebhookTestData,
    file_service: FileService = Depends(get_file_service),
):
    candidate_url = (
        str(data.url).strip()
        if data.url is not None
        else str(getattr(settings, "webhook_url", "") or "").strip()
    )
    if not candidate_url:
        raise HTTPException(status_code=400, detail="请先填写 Webhook 回调地址")

    candidate_format = (
        str(data.format).strip().lower()
        if data.format is not None
        else str(getattr(settings, "webhook_format", "auto") or "auto").strip().lower()
    )
    if candidate_format not in WEBHOOK_FORMATS:
        raise HTTPException(status_code=400, detail="webhook_format 配置值无效")

    allow_private = (
        bool(data.allow_private)
        if data.allow_private is not None
        else bool(int(getattr(settings, "webhook_allow_private", 0) or 0))
    )

    try:
        safe_url = await asyncio.to_thread(
            validate_webhook_url,
            candidate_url,
            allow_private=allow_private,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))

    if data.clear_secret:
        secret = ""
    elif data.secret is not None and data.secret.strip() != "":
        if len(data.secret.strip()) > 256:
            raise HTTPException(status_code=400, detail="webhook_secret 长度不能超过 256")
        secret = data.secret.strip()
    else:
        secret = str(getattr(settings, "webhook_secret", "") or "")

    result = await send_webhook_once(
        url=safe_url,
        event="webhook.test",
        data={"code": "TEST0", "name": "webhook-test", "kind": "test", "size": 0},
        fmt=candidate_format,
        secret=secret,
        allow_private=allow_private,
    )
    await file_service.record_admin_activity(
        action="webhook.test",
        target_type="config",
        target_name="webhook",
        count=1,
        meta={"ok": bool(result.get("ok")), "format": result.get("format")},
    )
    return APIResponse(detail=result)


@admin_api.get("/file/download")
async def file_download(
    id: int,
    file_service: FileService = Depends(get_file_service),
):
    file_content = await file_service.download_file(id)
    return file_content


@admin_api.get("/file/preview")
async def file_preview(
    id: int,
    max_chars: int = 4000,
    file_service: FileService = Depends(get_file_service),
):
    preview = await file_service.preview_file(id, max_chars)
    return APIResponse(detail=preview)


@admin_api.get("/local/lists")
async def get_local_lists(
    path: str = "",
    local_file_service: LocalFileService = Depends(get_local_file_service),
):
    files = await local_file_service.list_files(path)
    return APIResponse(detail=files)


@admin_api.delete("/local/delete")
async def delete_local_file(
    item: DeleteItem,
    local_file_service: LocalFileService = Depends(get_local_file_service),
    file_service: FileService = Depends(get_file_service),
):
    result = await local_file_service.delete_file(item.filename)
    await file_service.record_admin_activity(
        action="local_file.delete",
        target_type="local_file",
        target_name=item.filename,
        count=1,
        meta={"success": bool(result)},
    )
    return APIResponse(detail=result)


@admin_api.post("/local/share")
async def share_local_file(
    item: ShareItem,
    file_service: FileService = Depends(get_file_service),
):
    share_info = await file_service.share_local_file(item)
    await file_service.record_admin_activity(
        action="local_file.share",
        target_type="file",
        target_id=share_info.get("id") if isinstance(share_info, dict) else None,
        target_name=item.filename,
        count=1,
        meta={
            "expire_value": item.expire_value,
            "expire_style": item.expire_style,
        },
    )
    return APIResponse(detail=share_info)


@admin_api.patch("/file/update")
async def update_file(
    data: UpdateFileData,
    file_service: FileService = Depends(get_file_service),
):
    await file_service.update_file(
        file_id=data.id,
        code=data.code,
        prefix=data.prefix,
        suffix=data.suffix,
        expired_at=data.expired_at,
        expired_count=data.expired_count,
    )
    return APIResponse(detail="更新成功")


@admin_api.get("/parcel/list")
async def list_parcels(page: int = 1, size: int = 20):
    page = max(1, page)
    size = max(1, min(100, size))
    qs = Parcels.filter(status="ready")
    total = await qs.count()
    rows = await qs.order_by("-created_at", "-id").offset((page - 1) * size).limit(size)
    data = [
        {
            "id": p.id,
            "code": p.code,
            "title": p.title,
            "file_count": p.file_count,
            "total_size": p.total_size,
            "used_count": p.used_count,
            "expired_at": p.expired_at,
            "expired_count": p.expired_count,
            "is_expired": await p.is_expired(),
            "created_at": p.created_at,
        }
        for p in rows
    ]
    return APIResponse(detail={"page": page, "size": size, "total": total, "data": data})


@admin_api.delete("/parcel/delete")
async def delete_parcel(
    data: IDData,
    file_service: FileService = Depends(get_file_service),
):
    parcel = await Parcels.filter(id=data.id).first()
    if not parcel:
        raise HTTPException(status_code=404, detail="包裹不存在")
    code = parcel.code
    storage: FileStorageInterface = storages[settings.file_storage]()
    await _delete_parcel_record(parcel, storage)
    await file_service.record_admin_activity(
        action="parcel.delete",
        target_type="parcel",
        target_id=data.id,
        target_name=code,
        count=1,
    )
    return APIResponse(detail={"ok": True})


@admin_api.get("/collect/list")
async def list_collect_boxes(page: int = 1, size: int = 20):
    page = max(1, page)
    size = max(1, min(100, size))
    qs = CollectBoxes.all()
    total = await qs.count()
    rows = await qs.order_by("-created_at", "-id").offset((page - 1) * size).limit(size)
    data = [
        {
            "id": b.id,
            "drop_code": b.drop_code,
            "title": b.title,
            "submitted_count": b.submitted_count,
            "max_files": b.max_files,
            "total_size": b.total_size,
            "is_closed": bool(b.is_closed),
            "is_expired": await b.is_expired(),
            "expires_at": b.expires_at,
            "created_at": b.created_at,
        }
        for b in rows
    ]
    return APIResponse(detail={"page": page, "size": size, "total": total, "data": data})


@admin_api.post("/collect/toggle")
async def toggle_collect_box(
    data: IDData,
    file_service: FileService = Depends(get_file_service),
):
    box = await CollectBoxes.filter(id=data.id).first()
    if not box:
        raise HTTPException(status_code=404, detail="收件箱不存在")
    box.is_closed = not box.is_closed
    await box.save(update_fields=["is_closed"])
    await file_service.record_admin_activity(
        action="collect.toggle",
        target_type="collect",
        target_id=box.id,
        target_name=box.drop_code,
        count=1,
        meta={"is_closed": bool(box.is_closed)},
    )
    return APIResponse(detail={"is_closed": bool(box.is_closed)})


@admin_api.delete("/collect/delete")
async def delete_collect_box(
    data: IDData,
    file_service: FileService = Depends(get_file_service),
):
    box = await CollectBoxes.filter(id=data.id).first()
    if not box:
        raise HTTPException(status_code=404, detail="收件箱不存在")
    drop_code = box.drop_code
    storage: FileStorageInterface = storages[settings.file_storage]()
    await _delete_box_record(box, storage)
    await file_service.record_admin_activity(
        action="collect.delete",
        target_type="collect",
        target_id=data.id,
        target_name=drop_code,
        count=1,
    )
    return APIResponse(detail={"ok": True})
