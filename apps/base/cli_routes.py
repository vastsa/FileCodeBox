"""First-class CLI / curl upload and raw pickup routes."""
from __future__ import annotations

import tempfile
from typing import Any
from urllib.parse import quote, unquote

from fastapi import APIRouter, Depends, HTTPException, Request, UploadFile
from starlette.background import BackgroundTask
from starlette.datastructures import Headers, UploadFile as StarletteUploadFile
from starlette.responses import JSONResponse, Response

from apps.base.auth import share_required_login
from apps.base.file_validation import validate_file_type, validate_upload_file
from apps.base.models import FileCodes
from apps.base.services import (
    FileUploadService,
    get_stored_download,
    response_from_download,
    validate_file_size,
)
from apps.base.utils import ip_limit, validate_expiration, validate_expire_style
from apps.base.views import (
    _burn_file_code_record,
    consume_file_usage,
    get_code_file_by_code,
)
from core.response import APIResponse
from core.settings import settings
from core.storage import FileStorageInterface, build_attachment_headers, storages
from core.utils import sanitize_filename

cli_api = APIRouter(tags=["CLI"])

TEXT_SHARE_MAX_BYTES = 222 * 1024
_SPOOLED_MEMORY_LIMIT = 2 * 1024 * 1024
_CLI_USER_AGENTS = ("curl", "wget", "httpie", "powershell", "libcurl", "python-httpx")
_VALID_FORMATS = {"auto", "text", "code", "url", "raw", "json"}


def _is_cli_client(request: Request) -> bool:
    accept = request.headers.get("accept", "").lower()
    if "application/json" in accept and "text/plain" not in accept:
        return False
    if "text/plain" in accept:
        return True
    ua = request.headers.get("user-agent", "").lower()
    return any(token in ua for token in _CLI_USER_AGENTS)


def _resolve_format(request: Request) -> str:
    raw = (
        request.query_params.get("format")
        or request.headers.get("x-fcb-format")
        or "auto"
    ).strip().lower()
    if raw not in _VALID_FORMATS:
        raise HTTPException(
            status_code=400,
            detail="format 仅支持 auto / text / code / url / raw / json",
        )
    return raw


async def _resolve_cli_expire(request: Request) -> tuple[int, str]:
    allowed_styles = list(settings.expire_style or [])
    default_style = "day" if "day" in allowed_styles else (allowed_styles[0] if allowed_styles else "day")
    raw_style = (
        request.query_params.get("expire_style")
        or request.headers.get("x-fcb-expire-style")
        or default_style
    ).strip().lower()
    raw_value = (
        request.query_params.get("expire_value")
        or request.headers.get("x-fcb-expire-value")
        or "1"
    ).strip()

    try:
        expire_value = int(raw_value)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="expire_value 必须是正整数") from exc
    if expire_value < 1:
        raise HTTPException(status_code=400, detail="expire_value 必须大于 0")

    validate_expire_style(raw_style)
    await validate_expiration(expire_value, raw_style)
    return expire_value, raw_style


def _size_limit_error(max_bytes: int) -> HTTPException:
    max_mb = max_bytes / (1024 * 1024)
    return HTTPException(
        status_code=413, detail=f"大小超过限制,最大为{max_mb:.2f} MB"
    )


async def _stream_request_to_spooled_file(
    request: Request, max_bytes: int
) -> tuple[tempfile.SpooledTemporaryFile[bytes], int]:
    declared = request.headers.get("content-length")
    if declared is not None:
        try:
            declared_size = int(declared)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail="Content-Length 无效") from exc
        if declared_size < 0:
            raise HTTPException(status_code=400, detail="Content-Length 无效")
        if declared_size > max_bytes:
            raise _size_limit_error(max_bytes)

    spooled: tempfile.SpooledTemporaryFile[bytes] = tempfile.SpooledTemporaryFile(
        max_size=min(_SPOOLED_MEMORY_LIMIT, max(1024, max_bytes))
    )
    total = 0
    try:
        async for chunk in request.stream():
            if not chunk:
                continue
            total += len(chunk)
            if total > max_bytes:
                spooled.close()
                raise _size_limit_error(max_bytes)
            spooled.write(chunk)
        if total == 0:
            spooled.close()
            raise HTTPException(status_code=400, detail="上传内容不能为空")
        spooled.seek(0)
        return spooled, total
    except Exception:
        if not spooled.closed:
            spooled.close()
        raise


def _base_name_from_raw(raw_name: str, fallback: str) -> str:
    decoded = unquote(str(raw_name or "")).strip()
    leaf = decoded.rsplit("/", 1)[-1].rsplit("\\", 1)[-1].strip()
    return leaf or fallback


def _build_cli_detail(request: Request, code: str, name: str, kind: str, size: int) -> dict[str, Any]:
    base_url = str(request.base_url).rstrip("/")
    encoded = quote(code, safe="")
    share_url = f"{base_url}/#/?code={encoded}"
    raw_url = f"{base_url}/raw/{encoded}"
    get_cmd = (
        f"curl -fsSL '{raw_url}'"
        if kind == "text"
        else f"curl -fJLO '{raw_url}'"
    )
    return {
        "code": code,
        "name": name,
        "kind": kind,
        "size": size,
        "url": share_url,
        "raw_url": raw_url,
        "command": get_cmd,
    }


def _format_cli_response(request: Request, detail: dict[str, Any], fmt: str) -> Response | APIResponse:
    if fmt == "code":
        return Response(content=f"{detail['code']}\n", media_type="text/plain; charset=utf-8")
    if fmt == "url":
        return Response(content=f"{detail['url']}\n", media_type="text/plain; charset=utf-8")
    if fmt == "raw":
        return Response(content=f"{detail['raw_url']}\n", media_type="text/plain; charset=utf-8")
    if fmt == "json":
        return APIResponse(detail=detail)
    if fmt == "text" or _is_cli_client(request):
        body = (
            f"Code: {detail['code']}\n"
            f"Link: {detail['url']}\n"
            f"Raw:  {detail['raw_url']}\n"
            f"Get:  {detail['command']}\n"
        )
        return Response(content=body, media_type="text/plain; charset=utf-8")
    return APIResponse(detail=detail)


def _cli_not_found(request: Request, message: str) -> Response:
    if _is_cli_client(request):
        return Response(
            content=f"{message}\n",
            status_code=404,
            media_type="text/plain; charset=utf-8",
            headers={"X-Content-Type-Options": "nosniff"},
        )
    return JSONResponse(
        APIResponse(code=404, detail=message).model_dump(),
        status_code=404,
    )


async def _handle_put_upload(
    request: Request,
    filename: str,
    ip: str,
):
    fmt = _resolve_format(request)
    expire_value, expire_style = await _resolve_cli_expire(request)
    raw_name = filename or request.headers.get("x-fcb-filename") or "upload.bin"
    safe_name = await sanitize_filename(_base_name_from_raw(raw_name, "upload.bin"))
    content_type = (
        request.headers.get("content-type", "").split(";", 1)[0].strip()
        or "application/octet-stream"
    )
    validate_file_type(safe_name, content_type)

    spooled, size = await _stream_request_to_spooled_file(request, int(settings.upload_size))
    try:
        upload = UploadFile(
            filename=safe_name,
            file=spooled,  # type: ignore[arg-type]
            size=size,
            headers=Headers({"content-type": content_type}),
        )
        await validate_upload_file(upload)
        share = await FileUploadService.create_file_share(
            upload,
            size=size,
            expire_value=expire_value,
            expire_style=expire_style,
        )
        ip_limit["upload"].add_ip(ip)
        detail = _build_cli_detail(request, share["code"], share["name"], "file", size)
        return _format_cli_response(request, detail, fmt)
    finally:
        if not spooled.closed:
            spooled.close()


@cli_api.put("/upload", dependencies=[Depends(share_required_login)])
@cli_api.put("/upload/", dependencies=[Depends(share_required_login)])
async def cli_put_upload_root(
    request: Request,
    ip: str = Depends(ip_limit["upload"]),
):
    return await _handle_put_upload(request, "", ip)


@cli_api.put("/upload/{filename:path}", dependencies=[Depends(share_required_login)])
async def cli_put_upload_named(
    filename: str,
    request: Request,
    ip: str = Depends(ip_limit["upload"]),
):
    return await _handle_put_upload(request, filename, ip)


@cli_api.post("/upload", dependencies=[Depends(share_required_login)])
@cli_api.post("/upload/", dependencies=[Depends(share_required_login)])
async def cli_post_upload(
    request: Request,
    ip: str = Depends(ip_limit["upload"]),
):
    fmt = _resolve_format(request)
    expire_value, expire_style = await _resolve_cli_expire(request)
    content_type = request.headers.get("content-type", "").split(";", 1)[0].strip().lower()

    if content_type == "multipart/form-data":
        form = await request.form()
        file_field = form.get("file")
        text_field = form.get("text")
        if isinstance(file_field, StarletteUploadFile):
            safe_name = await sanitize_filename(_base_name_from_raw(file_field.filename or "", "upload.bin"))
            upload = UploadFile(
                filename=safe_name,
                file=file_field.file,
                size=file_field.size,
                headers=file_field.headers,
            )
            size = await validate_file_size(upload, int(settings.upload_size))
            if size == 0:
                raise HTTPException(status_code=400, detail="上传内容不能为空")
            await validate_upload_file(upload)
            share = await FileUploadService.create_file_share(
                upload,
                size=size,
                expire_value=expire_value,
                expire_style=expire_style,
            )
            ip_limit["upload"].add_ip(ip)
            detail = _build_cli_detail(request, share["code"], share["name"], "file", size)
            return _format_cli_response(request, detail, fmt)

        if isinstance(text_field, str):
            text_bytes = text_field.encode("utf-8")
            if not text_bytes:
                raise HTTPException(status_code=400, detail="上传内容不能为空")
            if len(text_bytes) > TEXT_SHARE_MAX_BYTES:
                raise HTTPException(status_code=413, detail="内容过多,建议采用文件形式")
            code = await FileUploadService.create_text_share(
                text_field, expire_value, expire_style
            )
            ip_limit["upload"].add_ip(ip)
            detail = _build_cli_detail(request, code, "Text", "text", len(text_bytes))
            return _format_cli_response(request, detail, fmt)

        raise HTTPException(status_code=400, detail="请提供 file 或 text 字段")

    # Raw stdin / binary POST (e.g. `cat log | curl --data-binary @- https://host/upload`)
    header_filename = request.headers.get("x-fcb-filename")
    spooled, size = await _stream_request_to_spooled_file(request, int(settings.upload_size))
    try:
        decoded_text: str | None = None
        if not header_filename and size <= TEXT_SHARE_MAX_BYTES:
            raw_bytes = spooled.read()
            spooled.seek(0)
            if b"\x00" not in raw_bytes:
                try:
                    decoded_text = raw_bytes.decode("utf-8")
                except UnicodeDecodeError:
                    decoded_text = None

        if decoded_text is not None:
            code = await FileUploadService.create_text_share(
                decoded_text, expire_value, expire_style
            )
            ip_limit["upload"].add_ip(ip)
            detail = _build_cli_detail(request, code, "Text", "text", size)
            return _format_cli_response(request, detail, fmt)

        fallback_name = "upload.bin"
        safe_name = await sanitize_filename(
            _base_name_from_raw(header_filename or "", fallback_name)
        )
        effective_ct = content_type or "application/octet-stream"
        validate_file_type(safe_name, effective_ct)
        upload = UploadFile(
            filename=safe_name,
            file=spooled,  # type: ignore[arg-type]
            size=size,
            headers=Headers({"content-type": effective_ct}),
        )
        await validate_upload_file(upload)
        share = await FileUploadService.create_file_share(
            upload,
            size=size,
            expire_value=expire_value,
            expire_style=expire_style,
        )
        ip_limit["upload"].add_ip(ip)
        detail = _build_cli_detail(request, share["code"], share["name"], "file", size)
        return _format_cli_response(request, detail, fmt)
    finally:
        if not spooled.closed:
            spooled.close()


@cli_api.get("/raw/{code}")
async def cli_raw_pickup(
    code: str,
    request: Request,
    ip: str = Depends(ip_limit["error"]),
):
    has, file_code = await get_code_file_by_code(code)
    if not has:
        ip_limit["error"].add_ip(ip)
        return _cli_not_found(request, str(file_code))

    assert isinstance(file_code, FileCodes)
    if not await consume_file_usage(file_code):
        return _cli_not_found(request, "文件已过期")

    if file_code.text is not None:
        resp = Response(
            content=file_code.text,
            media_type="text/plain; charset=utf-8",
            headers={
                "X-Content-Type-Options": "nosniff",
                "Cache-Control": "no-store",
            },
        )
        if file_code.burn_after_view:
            file_storage: FileStorageInterface = storages[settings.file_storage]()
            await _burn_file_code_record(file_code, file_storage)
        return resp

    file_storage = storages[settings.file_storage]()
    download = await get_stored_download(file_code, file_storage)
    resp = response_from_download(
        download, allow_ranges=file_code.expired_count < 0 and not file_code.burn_after_view
    )
    resp.headers["X-Content-Type-Options"] = "nosniff"
    if "content-disposition" not in {k.lower() for k in resp.headers}:
        filename = f"{file_code.prefix}{file_code.suffix}" or "download"
        for k, v in build_attachment_headers(filename).items():
            resp.headers[k] = v
    if file_code.expired_count >= 0 or file_code.is_encrypted or file_code.burn_after_view:
        resp.headers["Cache-Control"] = "no-store"
    if file_code.burn_after_view:
        existing_bg = getattr(resp, "background", None)

        async def _burn_after_raw():
            if existing_bg is not None:
                await existing_bg()
            await _burn_file_code_record(file_code, file_storage)

        resp.background = BackgroundTask(_burn_after_raw)
    return resp
