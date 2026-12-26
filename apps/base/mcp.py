"""MCP 2.0 Streamable HTTP endpoint: bidirectional locker for AI agents & humans.

Tools:
- share_text: Quick text share
- share_file: Quick Base64 file share
- share_parcel: Multi-item parcel bundle share
- pickup_code: Read/retrieve a share code (text, file preview, or parcel listing)
- create_drop_slot: Create a HITL reverse collect slot for the user to drop files
- check_drop_slot: Check or long-poll (up to 30s) a drop slot for submissions
- create_upload_ticket: Issue a single-use streaming PUT upload ticket (no Base64)
"""
from __future__ import annotations

import base64
import binascii
import datetime
import hmac
import html
import io
import json
import secrets
import tempfile
import time
import uuid
from dataclasses import dataclass
from typing import Any
from urllib.parse import quote, urlsplit

from fastapi import APIRouter, HTTPException, Request, UploadFile
from starlette.datastructures import Headers
from starlette.responses import JSONResponse, Response

from apps.base.auth import _require_admin_payload
from apps.base.collect_events import wait_for_box_submission
from apps.base.collect_views import _hash_token, _normalize_exts
from apps.base.file_validation import validate_file_type, validate_upload_file
from apps.base.models import CollectBoxes, CollectSubmissions, FileCodes, ParcelItems, Parcels
from apps.base.parcel_views import build_parcel_select_payload, _lookup_ready_parcel
from apps.base.quota import release_storage, reserve_storage
from apps.base.services import (
    FileUploadService,
    get_stored_download,
    validate_file_size,
)
from apps.base.utils import (
    build_file_path,
    get_expire_info,
    get_random_code,
    ip_limit,
    validate_expiration,
    validate_expire_style,
)
from apps.base.views import (
    _consume_parcel_usage,
    consume_file_usage,
    get_code_file_by_code,
)
from core.logger import logger
from core.settings import settings
from core.storage import FileStorageInterface, StoredFile, storages
from core.utils import get_now, get_select_token, sanitize_filename
from core.webhooks import emit_webhook_event

router = APIRouter(tags=["MCP"])

MCP_PROTOCOL_VERSION = "2025-03-26"
TEXT_SHARE_MAX_BYTES = 222 * 1024
MAX_MCP_BODY_BYTES = 64 * 1024 * 1024
MAX_PICKUP_PREVIEW_BYTES = 512 * 1024
MAX_PICKUP_B64_BYTES = 4 * 1024 * 1024
MAX_PARCEL_TOOL_ITEMS = 20
MAX_TICKETS = 200
TICKET_TTL_SECONDS = 600


@dataclass
class _UploadTicket:
    filename: str
    expire_value: int
    expire_style: str
    expires_at: float


_tickets: dict[str, _UploadTicket] = {}


def _cleanup_expired_tickets() -> None:
    now = time.monotonic()
    for key in [k for k, t in _tickets.items() if t.expires_at <= now]:
        _tickets.pop(key, None)


def _jsonrpc_error(request_id, code: int, message: str) -> dict:
    return {"jsonrpc": "2.0", "id": request_id, "error": {"code": code, "message": message}}


def _jsonrpc_result(request_id, result: dict) -> dict:
    return {"jsonrpc": "2.0", "id": request_id, "result": result}


def _validate_origin(request: Request) -> None:
    """Reject browser cross-site POSTs before parsing any upload tool."""
    origin = request.headers.get("origin")
    fetch_site = request.headers.get("sec-fetch-site", "").lower()
    if fetch_site == "cross-site":
        raise HTTPException(status_code=403, detail="跨站请求已拒绝")
    if not origin:
        return  # Native MCP clients do not send Origin and use no ambient cookies.
    try:
        parsed = urlsplit(origin)
        host = request.headers.get("host", "").lower()
        if (
            parsed.scheme not in {"http", "https"}
            or not parsed.netloc
            or parsed.netloc.lower() != host
            or parsed.username is not None
            or parsed.password is not None
            or parsed.path not in {"", "/"}
            or parsed.query
            or parsed.fragment
        ):
            raise ValueError("origin mismatch")
    except (ValueError, TypeError):
        raise HTTPException(status_code=403, detail="跨站请求已拒绝")


async def _read_limited_body(request: Request) -> bytes:
    max_size = min(
        MAX_MCP_BODY_BYTES,
        max(1024 * 1024, int(settings.upload_size * 4 / 3) + 256 * 1024),
    )
    declared_size = request.headers.get("content-length")
    if declared_size:
        try:
            if int(declared_size) > max_size:
                raise HTTPException(status_code=413, detail="MCP 请求体过大")
        except ValueError:
            raise HTTPException(status_code=400, detail="Content-Length 无效")
    body = bytearray()
    async for chunk in request.stream():
        body.extend(chunk)
        if len(body) > max_size:
            raise HTTPException(status_code=413, detail="MCP 请求体过大")
    return bytes(body)


def _tool_definitions() -> list[dict]:
    return [
        {
            "name": "share_text",
            "description": "将文本快速上传到 FileCodeBox 并创建分享链接。",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "text": {"type": "string", "description": "要分享的文本"},
                    "expire_value": {"type": "integer", "minimum": 1, "default": 1},
                    "expire_style": {"type": "string", "enum": ["day", "hour", "minute", "forever", "count"], "default": "day"},
                },
                "required": ["text"],
            },
        },
        {
            "name": "share_file",
            "description": "将 Base64 编码的文件上传到 FileCodeBox 并创建分享链接。",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "filename": {"type": "string", "description": "文件名"},
                    "content_base64": {"type": "string", "description": "文件内容的标准 Base64 编码"},
                    "content_type": {"type": "string", "default": "application/octet-stream"},
                    "expire_value": {"type": "integer", "minimum": 1, "default": 1},
                    "expire_style": {"type": "string", "enum": ["day", "hour", "minute", "forever", "count"], "default": "day"},
                },
                "required": ["filename", "content_base64"],
            },
        },
        {
            "name": "share_parcel",
            "description": "将多个文本或文件打包成一个包裹并生成统一取件码。",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "title": {"type": "string", "default": ""},
                    "note": {"type": "string", "default": ""},
                    "expire_value": {"type": "integer", "minimum": 1, "default": 1},
                    "expire_style": {"type": "string", "enum": ["day", "hour", "minute", "forever", "count"], "default": "day"},
                    "items": {
                        "type": "array",
                        "minItems": 1,
                        "maxItems": MAX_PARCEL_TOOL_ITEMS,
                        "items": {
                            "type": "object",
                            "properties": {
                                "filename": {"type": "string"},
                                "text": {"type": "string"},
                                "content_base64": {"type": "string"},
                                "content_type": {"type": "string", "default": "application/octet-stream"},
                            },
                            "required": ["filename"],
                        },
                    },
                },
                "required": ["items"],
            },
        },
        {
            "name": "pickup_code",
            "description": "根据取件码取回文本、文件信息/文本预览或多文件包裹清单（不支持解密端到端加密分享）。",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "code": {"type": "string", "description": "取件码"},
                    "max_text_chars": {"type": "integer", "minimum": 256, "maximum": 100000, "default": 32000},
                    "include_binary_base64": {"type": "boolean", "default": False},
                },
                "required": ["code"],
            },
        },
        {
            "name": "create_drop_slot",
            "description": "创建一个反向投递槽（收件箱），让用户通过链接或投递码把文件/日志交给 AI Agent。",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "title": {"type": "string", "description": "投递槽标题"},
                    "description": {"type": "string", "default": ""},
                    "max_files": {"type": "integer", "minimum": 1, "maximum": 50, "default": 1},
                    "expire_minutes": {"type": "integer", "minimum": 1, "maximum": 10080, "default": 30},
                    "allowed_exts": {"type": "array", "items": {"type": "string"}, "default": ["*"]},
                },
                "required": ["title"],
            },
        },
        {
            "name": "check_drop_slot",
            "description": "查看投递槽收到的内容，可选最长 30 秒长等待直到有新投递到达。",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "manage_token": {"type": "string", "description": "create_drop_slot 返回的管理凭证"},
                    "wait_seconds": {"type": "integer", "minimum": 0, "maximum": 30, "default": 0},
                    "max_text_chars": {"type": "integer", "minimum": 256, "maximum": 100000, "default": 32000},
                },
                "required": ["manage_token"],
            },
        },
        {
            "name": "create_upload_ticket",
            "description": "签发一次性流式上传票据与 curl -T 命令，适合大文件上传（免 Base64，不暴露管理员令牌）。",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "filename": {"type": "string", "description": "目标文件名"},
                    "expire_value": {"type": "integer", "minimum": 1, "default": 1},
                    "expire_style": {"type": "string", "enum": ["day", "hour", "minute", "forever", "count"], "default": "day"},
                },
                "required": ["filename"],
            },
        },
    ]


def _share_result(request: Request, code: str, name: str) -> dict:
    base_url = str(request.base_url).rstrip("/")
    encoded = quote(code, safe="")
    share_url = f"{base_url}/#/?code={encoded}"
    markdown_name = html.escape(name).replace("[", "\\[").replace("]", "\\]")
    return {
        "code": code,
        "name": name,
        "url": share_url,
        "raw_url": f"{base_url}/raw/{encoded}",
        "markdown": f"[{markdown_name}]({share_url})",
    }


async def _read_download_bytes(download, max_bytes: int) -> bytes | None:
    if download.content is not None:
        if len(download.content) > max_bytes:
            return None
        return bytes(download.content)
    if download.path is not None:
        import os

        if os.path.getsize(download.path) > max_bytes:
            return None
        with open(download.path, "rb") as f:
            return f.read(max_bytes + 1)[:max_bytes]
    if download.stream_factory is not None:
        buf = bytearray()
        stream = download.stream_factory()
        try:
            async for chunk in stream:
                buf.extend(chunk)
                if len(buf) > max_bytes:
                    return None
        finally:
            if download.background is not None:
                await download.background()
        return bytes(buf)
    return None


async def _handle_pickup_code(request: Request, arguments: dict) -> dict:
    if not int(getattr(settings, "mcp_allow_pickup", 1) or 0):
        raise HTTPException(status_code=403, detail="站点已关闭 MCP 取件工具")
    ip = ip_limit["error"](request)
    code = str(arguments.get("code") or "").strip()
    if not code:
        raise ValueError("code 不能为空")
    max_chars = max(256, min(100000, int(arguments.get("max_text_chars", 32000))))
    include_b64 = bool(arguments.get("include_binary_base64", False))
    base_url = str(request.base_url).rstrip("/")

    has, file_code = await get_code_file_by_code(code)
    if has:
        assert isinstance(file_code, FileCodes)
        if file_code.is_encrypted:
            return {
                "code": file_code.code,
                "is_encrypted": True,
                "error": "该分享已端到端加密，服务端无法解密，请在浏览器中打开完整密钥链接。",
            }
        if not await consume_file_usage(file_code):
            raise ValueError("文件已过期")
        remaining = file_code.expired_count if file_code.expired_count > 0 else None
        if file_code.text is not None:
            content = file_code.text
            return {
                "code": file_code.code,
                "type": "text",
                "name": "Text",
                "size": file_code.size,
                "content": content[:max_chars],
                "truncated": len(content) > max_chars,
                "used_count": file_code.used_count,
                "remaining_downloads": remaining,
                "url": f"{base_url}/#/?code={quote(file_code.code, safe='')}",
            }
        file_storage: FileStorageInterface = storages[settings.file_storage]()
        proxy_url = await get_select_token(file_code.code)
        download_url = f"{base_url}/share/download?key={quote(proxy_url, safe='')}&code={quote(file_code.code, safe='')}"
        result: dict[str, Any] = {
            "code": file_code.code,
            "type": "file",
            "name": f"{file_code.prefix}{file_code.suffix}",
            "size": file_code.size,
            "used_count": file_code.used_count,
            "remaining_downloads": remaining,
            "download_url": download_url,
            "url": f"{base_url}/#/?code={quote(file_code.code, safe='')}",
        }
        read_limit = max(MAX_PICKUP_PREVIEW_BYTES, MAX_PICKUP_B64_BYTES if include_b64 else 0)
        if file_code.size <= read_limit:
            dl = await get_stored_download(file_code, file_storage)
            raw = await _read_download_bytes(dl, read_limit)
            if raw is not None:
                if len(raw) <= MAX_PICKUP_PREVIEW_BYTES and b"\x00" not in raw:
                    try:
                        decoded = raw.decode("utf-8")
                        result["text_preview"] = decoded[:max_chars]
                        result["truncated"] = len(decoded) > max_chars
                    except UnicodeDecodeError:
                        pass
                if include_b64 and len(raw) <= MAX_PICKUP_B64_BYTES:
                    result["content_base64"] = base64.b64encode(raw).decode("ascii")
        return result

    parcel = await _lookup_ready_parcel(code)
    if parcel:
        if parcel.is_encrypted:
            return {
                "code": parcel.code,
                "type": "parcel",
                "is_encrypted": True,
                "error": "该包裹已端到端加密，服务端无法解密，请在浏览器中打开完整密钥链接。",
            }
        if await parcel.is_expired() or not await _consume_parcel_usage(parcel):
            raise ValueError("包裹已过期")
        items = await ParcelItems.filter(parcel_id=parcel.id).order_by("sort_order", "id").all()
        key = await get_select_token(f"parcel:{parcel.code.upper()}", offset=0)
        payload = build_parcel_select_payload(parcel, items, key)
        if payload.get("created_at") is not None:
            payload["created_at"] = payload["created_at"].isoformat()
        if payload.get("expired_at") is not None:
            payload["expired_at"] = payload["expired_at"].isoformat()
        payload["zip_url"] = f"{base_url}{payload['zip_url']}"
        for item in payload["items"]:
            item["download_url"] = f"{base_url}{item['download_url']}"
        return payload

    ip_limit["error"].add_ip(ip)
    raise ValueError("取件码不存在或已过期")


async def _handle_share_parcel(request: Request, arguments: dict) -> dict:
    raw_items = arguments.get("items")
    if not isinstance(raw_items, list) or not (1 <= len(raw_items) <= MAX_PARCEL_TOOL_ITEMS):
        raise ValueError(f"items 必须是包含 1 到 {MAX_PARCEL_TOOL_ITEMS} 项的数组")
    title = str(arguments.get("title") or "").strip()[:120]
    note = str(arguments.get("note") or "")
    if len(note.encode("utf-8")) > 32 * 1024:
        raise ValueError("note 过长（最多 32 KB）")
    expire_value = int(arguments.get("expire_value", 1))
    expire_style = str(arguments.get("expire_style", "day"))
    if expire_value < 1:
        raise ValueError("expire_value 必须大于 0")
    validate_expire_style(expire_style)

    prepared: list[tuple[str, bytes, str]] = []
    total_size = 0
    for entry in raw_items:
        if not isinstance(entry, dict):
            raise ValueError("每个 item 必须是对象")
        raw_name = str(entry.get("filename") or "").strip()
        if not raw_name:
            raise ValueError("filename 不能为空")
        safe_name = await sanitize_filename(raw_name.rsplit("/", 1)[-1].rsplit("\\", 1)[-1])
        ct = str(entry.get("content_type") or "application/octet-stream").strip()[:128]
        if entry.get("text") is not None:
            data = str(entry["text"]).encode("utf-8")
            if ct == "application/octet-stream":
                ct = "text/plain"
        elif isinstance(entry.get("content_base64"), str):
            try:
                data = base64.b64decode(entry["content_base64"], validate=True)
            except (ValueError, binascii.Error) as exc:
                raise ValueError(f"{safe_name}: content_base64 无效") from exc
        else:
            raise ValueError(f"{safe_name}: 需提供 text 或 content_base64")
        validate_file_type(safe_name, ct)
        upload = UploadFile(filename=safe_name, file=io.BytesIO(data), size=len(data), headers=Headers({"content-type": ct}))
        await validate_upload_file(upload)
        total_size += len(data)
        if total_size > int(settings.upload_size):
            raise ValueError("包裹总大小超过站点限制")
        prepared.append((safe_name, data, ct))

    expired_at, expired_count, _, code = await get_expire_info(expire_value, expire_style)
    storage = FileUploadService._storage()
    quota_token = f"mcp-parcel:{uuid.uuid4().hex}"
    await reserve_storage(quota_token, total_size, ttl_seconds=3600)
    saved_refs: list[tuple[str, str]] = []
    try:
        parcel = await Parcels.create(
            code=code,
            title=title,
            note=note or None,
            total_size=total_size,
            file_count=len(prepared),
            expired_at=expired_at,
            expired_count=expired_count,
            used_count=0,
            status="ready",
        )
        for idx, (safe_name, data, ct) in enumerate(prepared):
            path, suffix, prefix, uuid_name, save_path = await build_file_path(safe_name, uuid.uuid4().hex)
            await storage.save_file(io.BytesIO(data), save_path, ct)
            saved_refs.append((path, uuid_name))
            await ParcelItems.create(
                parcel_id=parcel.id,
                file_name=safe_name,
                prefix=prefix,
                suffix=suffix,
                uuid_file_name=uuid_name,
                file_path=path,
                size=len(data),
                content_type=ct,
                sort_order=idx,
            )
    except Exception:
        for path, uuid_name in saved_refs:
            try:
                await storage.delete_file(StoredFile(file_path=path, uuid_file_name=uuid_name))
            except Exception:
                logger.warning("MCP 包裹回滚删除失败", exc_info=True)
        raise
    finally:
        await release_storage(quota_token)

    emit_webhook_event(
        "share.created",
        {
            "code": code,
            "name": title or f"{len(prepared)} files",
            "kind": "parcel",
            "file_count": len(prepared),
            "size": total_size,
            "expired_at": expired_at.isoformat() if expired_at is not None else None,
            "expired_count": expired_count,
        },
    )
    base_url = str(request.base_url).rstrip("/")
    res = _share_result(request, code, title or f"{len(prepared)} files")
    key = await get_select_token(f"parcel:{code.upper()}", offset=0)
    res["zip_url"] = f"{base_url}/parcel/{quote(code, safe='')}/zip?key={quote(key, safe='')}"
    res["file_count"] = len(prepared)
    res["size"] = total_size
    return res


async def _handle_create_drop_slot(request: Request, arguments: dict) -> dict:
    title = str(arguments.get("title") or "").strip()[:120]
    if not title:
        raise ValueError("title 不能为空")
    description = str(arguments.get("description") or "").strip()[:2000]
    max_files = max(1, min(50, int(arguments.get("max_files", 1))))
    expire_minutes = max(1, min(10080, int(arguments.get("expire_minutes", 30))))
    seconds = await validate_expiration(expire_minutes, "minute")
    raw_exts = arguments.get("allowed_exts")
    allowed_exts = _normalize_exts(raw_exts if isinstance(raw_exts, list) else ["*"])

    now = await get_now()
    expires_at = now + datetime.timedelta(seconds=seconds) if seconds is not None else None
    drop_code = await get_random_code()
    manage_token = secrets.token_urlsafe(32)
    await CollectBoxes.create(
        drop_code=drop_code,
        manage_token_hash=_hash_token(manage_token),
        title=title,
        description=description,
        max_files=max_files,
        max_file_size=0,
        allowed_exts=allowed_exts,
        submitted_count=0,
        total_size=0,
        expires_at=expires_at,
        is_closed=False,
    )
    base_url = str(request.base_url).rstrip("/")
    return {
        "drop_code": drop_code,
        "drop_url": f"{base_url}/#/drop/{quote(drop_code, safe='')}",
        "manage_token": manage_token,
        "manage_url": f"{base_url}/#/box/{quote(manage_token, safe='')}",
        "max_files": max_files,
        "expires_at": expires_at.isoformat() if expires_at is not None else None,
    }


async def _handle_check_drop_slot(request: Request, arguments: dict) -> dict:
    raw_token = str(arguments.get("manage_token") or "").strip()
    if not raw_token:
        raise ValueError("manage_token 不能为空")
    wait_seconds = max(0, min(30, int(arguments.get("wait_seconds", 0))))
    max_chars = max(256, min(100000, int(arguments.get("max_text_chars", 32000))))

    token_hash = _hash_token(raw_token)
    box = await CollectBoxes.filter(manage_token_hash=token_hash).first()
    if not box or not hmac.compare_digest(box.manage_token_hash, token_hash):
        raise ValueError("投递槽不存在或凭证无效")

    if wait_seconds > 0 and box.submitted_count == 0 and not box.is_closed and not await box.is_expired():
        await wait_for_box_submission(box.id, float(wait_seconds))
        await box.refresh_from_db()

    submissions = await CollectSubmissions.filter(box_id=box.id).order_by("-created_at", "-id").all()
    base_url = str(request.base_url).rstrip("/")
    encoded_token = quote(raw_token, safe="")
    return {
        "drop_code": box.drop_code,
        "title": box.title,
        "is_closed": bool(box.is_closed),
        "submitted_count": box.submitted_count,
        "max_files": box.max_files,
        "remaining_slots": max(0, box.max_files - box.submitted_count),
        "submissions": [
            {
                "id": sub.id,
                "name": sub.file_name or "Text",
                "kind": "text" if sub.text is not None else "file",
                "size": sub.size,
                "sender_note": sub.sender_note,
                "text": sub.text[:max_chars] if sub.text is not None else None,
                "truncated": (len(sub.text) > max_chars) if sub.text is not None else False,
                "download_url": (
                    None
                    if sub.text is not None
                    else f"{base_url}/collect/manage/item/{sub.id}?token={encoded_token}"
                ),
                "created_at": sub.created_at.isoformat() if sub.created_at else None,
            }
            for sub in submissions
        ],
    }


async def _handle_create_upload_ticket(request: Request, arguments: dict) -> dict:
    _cleanup_expired_tickets()
    if len(_tickets) >= MAX_TICKETS:
        raise HTTPException(status_code=503, detail="上传票据已满，请稍后重试")
    raw_name = str(arguments.get("filename") or "").strip()
    if not raw_name:
        raise ValueError("filename 不能为空")
    safe_name = await sanitize_filename(raw_name.rsplit("/", 1)[-1].rsplit("\\", 1)[-1])
    validate_file_type(safe_name)
    expire_value = int(arguments.get("expire_value", 1))
    expire_style = str(arguments.get("expire_style", "day"))
    if expire_value < 1:
        raise ValueError("expire_value 必须大于 0")
    validate_expire_style(expire_style)
    await validate_expiration(expire_value, expire_style)

    ticket = secrets.token_urlsafe(24)
    ticket_hash = _hash_token(ticket)
    _tickets[ticket_hash] = _UploadTicket(
        filename=safe_name,
        expire_value=expire_value,
        expire_style=expire_style,
        expires_at=time.monotonic() + TICKET_TTL_SECONDS,
    )
    base_url = str(request.base_url).rstrip("/")
    upload_url = f"{base_url}/mcp/upload/{ticket}"
    return {
        "ticket": ticket,
        "upload_url": upload_url,
        "method": "PUT",
        "filename": safe_name,
        "expires_in": TICKET_TTL_SECONDS,
        "curl_command": f"curl -T './{safe_name}' '{upload_url}'",
    }


@router.put("/mcp/upload/{ticket}", include_in_schema=False)
async def mcp_ticket_upload(ticket: str, request: Request):
    _cleanup_expired_tickets()
    ticket_hash = _hash_token(ticket.strip())
    info = _tickets.pop(ticket_hash, None)
    if not info:
        raise HTTPException(status_code=404, detail="上传票据不存在、已使用或已过期")

    max_bytes = int(settings.upload_size)
    declared = request.headers.get("content-length")
    if declared is not None:
        try:
            if int(declared) > max_bytes:
                raise HTTPException(status_code=413, detail="文件超过大小限制")
        except ValueError:
            raise HTTPException(status_code=400, detail="Content-Length 无效")

    spooled: tempfile.SpooledTemporaryFile[bytes] = tempfile.SpooledTemporaryFile(
        max_size=min(2 * 1024 * 1024, max(1024, max_bytes))
    )
    total = 0
    try:
        async for chunk in request.stream():
            if not chunk:
                continue
            total += len(chunk)
            if total > max_bytes:
                raise HTTPException(status_code=413, detail="文件超过大小限制")
            spooled.write(chunk)
        if total == 0:
            raise HTTPException(status_code=400, detail="上传内容不能为空")
        spooled.seek(0)
        ct = request.headers.get("content-type", "").split(";", 1)[0].strip() or "application/octet-stream"
        validate_file_type(info.filename, ct)
        upload = UploadFile(
            filename=info.filename,
            file=spooled,  # type: ignore[arg-type]
            size=total,
            headers=Headers({"content-type": ct}),
        )
        await validate_upload_file(upload)
        share = await FileUploadService.create_file_share(
            upload,
            size=total,
            expire_value=info.expire_value,
            expire_style=info.expire_style,
        )
        return JSONResponse(_share_result(request, share["code"], share["name"]))
    finally:
        if not spooled.closed:
            spooled.close()


async def _call_tool(request: Request, tool_name: str, arguments: dict) -> dict:
    authorization = request.headers.get("authorization", "")
    if settings.mcp_require_token or (
        not settings.open_upload and tool_name != "pickup_code"
    ):
        _require_admin_payload(authorization)

    if tool_name == "pickup_code":
        return await _handle_pickup_code(request, arguments)
    if tool_name == "check_drop_slot":
        return await _handle_check_drop_slot(request, arguments)

    ip = ip_limit["upload"](request)

    if tool_name == "share_text":
        text = arguments.get("text")
        if not isinstance(text, str):
            raise ValueError("text 必须是字符串")
        if len(text.encode("utf-8")) > TEXT_SHARE_MAX_BYTES:
            raise ValueError("内容过多，请改用文件分享")
        expire_value = int(arguments.get("expire_value", 1))
        expire_style = str(arguments.get("expire_style", "day"))
        if expire_value < 1:
            raise ValueError("expire_value 必须大于 0")
        validate_expire_style(expire_style)
        code = await FileUploadService.create_text_share(text, expire_value, expire_style)
        ip_limit["upload"].add_ip(ip)
        return _share_result(request, code, "Text")

    if tool_name == "share_file":
        filename = arguments.get("filename")
        encoded_content = arguments.get("content_base64")
        content_type = str(arguments.get("content_type", "application/octet-stream"))
        if not isinstance(filename, str) or not filename.strip():
            raise ValueError("filename 不能为空")
        if not isinstance(encoded_content, str):
            raise ValueError("content_base64 必须是字符串")
        try:
            content = base64.b64decode(encoded_content, validate=True)
        except (ValueError, binascii.Error):
            raise ValueError("content_base64 不是有效的标准 Base64")
        safe_name = await sanitize_filename(filename.rsplit("/", 1)[-1].rsplit("\\", 1)[-1])
        validate_file_type(safe_name, content_type)
        upload = UploadFile(filename=safe_name, file=io.BytesIO(content), size=len(content), headers=Headers({"content-type": content_type}))
        size = await validate_file_size(upload, settings.upload_size)
        await validate_upload_file(upload)
        expire_value = int(arguments.get("expire_value", 1))
        expire_style = str(arguments.get("expire_style", "day"))
        if expire_value < 1:
            raise ValueError("expire_value 必须大于 0")
        validate_expire_style(expire_style)
        share = await FileUploadService.create_file_share(upload, size=size, expire_value=expire_value, expire_style=expire_style)
        ip_limit["upload"].add_ip(ip)
        return _share_result(request, share["code"], share["name"])

    if tool_name == "share_parcel":
        res = await _handle_share_parcel(request, arguments)
        ip_limit["upload"].add_ip(ip)
        return res

    if tool_name == "create_drop_slot":
        res = await _handle_create_drop_slot(request, arguments)
        ip_limit["upload"].add_ip(ip)
        return res

    if tool_name == "create_upload_ticket":
        res = await _handle_create_upload_ticket(request, arguments)
        ip_limit["upload"].add_ip(ip)
        return res

    raise LookupError(f"未知工具：{tool_name}")


@router.post("/mcp", include_in_schema=False)
async def mcp_endpoint(request: Request):
    _validate_origin(request)
    media_type = request.headers.get("content-type", "").split(";", 1)[0].strip().lower()
    if media_type != "application/json":
        raise HTTPException(status_code=415, detail="MCP 请求必须使用 application/json")
    try:
        message = json.loads(await _read_limited_body(request))
    except (json.JSONDecodeError, UnicodeDecodeError):
        return JSONResponse(_jsonrpc_error(None, -32700, "Parse error"), status_code=400)
    if not isinstance(message, dict) or message.get("jsonrpc") != "2.0" or not isinstance(message.get("method"), str):
        return JSONResponse(_jsonrpc_error(message.get("id") if isinstance(message, dict) else None, -32600, "Invalid Request"), status_code=400)

    request_id = message.get("id")
    method = message["method"]
    if request_id is None and method.startswith("notifications/"):
        return Response(status_code=202)
    result: dict[str, Any] = {}
    try:
        if method == "initialize":
            result = {
                "protocolVersion": MCP_PROTOCOL_VERSION,
                "capabilities": {"tools": {"listChanged": False}},
                "serverInfo": {"name": "filecodebox", "version": "2.0.0"},
            }
        elif method == "ping":
            result = {}
        elif method == "tools/list":
            result = {"tools": _tool_definitions()}
        elif method == "tools/call":
            params = message.get("params")
            if not isinstance(params, dict) or not isinstance(params.get("name"), str):
                return JSONResponse(_jsonrpc_error(request_id, -32602, "Invalid params"))
            arguments = params.get("arguments", {})
            if not isinstance(arguments, dict):
                return JSONResponse(_jsonrpc_error(request_id, -32602, "Invalid params"))
            try:
                tool_value = await _call_tool(request, params["name"], arguments)
                result = {"content": [{"type": "text", "text": json.dumps(tool_value, ensure_ascii=False)}], "structuredContent": tool_value}
            except LookupError as exc:
                return JSONResponse(_jsonrpc_error(request_id, -32602, str(exc)))
            except HTTPException as exc:
                if exc.status_code in {401, 403}:
                    raise
                result = {"content": [{"type": "text", "text": str(exc.detail)}], "isError": True}
            except (TypeError, ValueError) as exc:
                result = {"content": [{"type": "text", "text": str(exc)}], "isError": True}
        else:
            return JSONResponse(_jsonrpc_error(request_id, -32601, "Method not found"))
        return JSONResponse(_jsonrpc_result(request_id, result), headers={"MCP-Protocol-Version": MCP_PROTOCOL_VERSION})
    except HTTPException as exc:
        return JSONResponse(
            _jsonrpc_error(request_id, -32001 if exc.status_code == 401 else -32003, str(exc.detail)),
            status_code=exc.status_code,
        )
