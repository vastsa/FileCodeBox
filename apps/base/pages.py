"""Public-facing pages and routes: setup wizard, theme assets, index,
robots.txt, and the public config endpoints."""
import html
import re
from functools import lru_cache
from pathlib import Path

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse

from apps.base.config import initialize_system, is_runtime_initialized
from apps.base.setup_wizard import (
    build_public_config,
    build_public_meta,
    build_setup_page,
    build_setup_success_page,
    parse_setup_options,
    read_setup_payload,
    setup_response,
)
from core.response import APIResponse
from core.settings import BASE_DIR, DEFAULT_CONFIG, settings
from core.version import APP_VERSION

router = APIRouter()


@router.get("/setup", include_in_schema=False)
@router.get("/setup/", include_in_schema=False)
async def setup_page():
    if is_runtime_initialized():
        return RedirectResponse(url="/", status_code=303)
    return setup_response(build_setup_page())


@router.post("/setup", include_in_schema=False)
@router.post("/setup/", include_in_schema=False)
async def setup_submit(request: Request):
    if is_runtime_initialized():
        return RedirectResponse(url="/", status_code=303)

    data = await read_setup_payload(request)
    admin_password = data.get("admin_password")
    confirm_password = data.get("confirm_password")
    site_name = str(data.get("site_name") or "")

    if not isinstance(admin_password, str) or not isinstance(confirm_password, str):
        return setup_response(build_setup_page("管理员密码必须是字符串", data), 400)
    if admin_password != confirm_password:
        return setup_response(build_setup_page("两次输入的管理员密码不一致", data), 400)

    try:
        setup_options = parse_setup_options(data)
        await initialize_system(
            admin_password=admin_password,
            site_name=site_name,
            setup_options=setup_options,
        )
    except ValueError as exc:
        return setup_response(build_setup_page(str(exc), data), 400)

    if "application/json" in request.headers.get("accept", ""):
        return APIResponse(detail={"ok": True, "admin": "/#/admin"})
    return setup_response(build_setup_success_page())

def resolve_named_theme_root(theme_name: str) -> Path:
    if not theme_name or theme_name.startswith(("/", "\\")):
        raise HTTPException(status_code=404, detail="资源不存在")
    themes_root = (BASE_DIR / "themes").resolve()
    theme_root = (themes_root / theme_name).resolve()
    try:
        theme_root.relative_to(themes_root)
    except ValueError:
        raise HTTPException(status_code=404, detail="资源不存在")
    if theme_root == themes_root or not theme_root.is_dir():
        raise HTTPException(status_code=404, detail="资源不存在")
    return theme_root


def resolve_named_theme_file(theme_name: str, *parts: str) -> Path:
    theme_root = resolve_named_theme_root(theme_name)
    file_path = theme_root.joinpath(*parts).resolve()
    # 防止通过 /themes/{name}/assets/../ 读取主题目录外的文件。
    try:
        file_path.relative_to(theme_root)
    except ValueError:
        raise HTTPException(status_code=404, detail="资源不存在")
    if not file_path.is_file():
        raise HTTPException(status_code=404, detail="资源不存在")
    return file_path


def resolve_theme_root():
    themes_root = (BASE_DIR / "themes").resolve()
    theme_root = (BASE_DIR / str(settings.themes_select)).resolve()
    try:
        theme_root.relative_to(themes_root)
    except ValueError:
        theme_root = (BASE_DIR / DEFAULT_CONFIG["themes_select"]).resolve()
    if not theme_root.exists():
        theme_root = (BASE_DIR / DEFAULT_CONFIG["themes_select"]).resolve()
    return theme_root


def resolve_theme_file(*parts: str):
    theme_root = resolve_theme_root()
    file_path = theme_root.joinpath(*parts).resolve()
    # 防止通过 /assets/../ 读取主题目录外的文件。
    try:
        file_path.relative_to(theme_root)
    except ValueError:
        raise HTTPException(status_code=404, detail="资源不存在")
    if not file_path.is_file():
        raise HTTPException(status_code=404, detail="资源不存在")
    return file_path


# Vite 产物带内容指纹（如 index-BX2s1QqP.js），内容变化时文件名必然变化，
# 可以安全地长缓存；public/ 下的未哈希资源原地升级时名字不变，只给短缓存，
# 过期后靠 FileResponse 自带的 ETag/Last-Modified 走 304。
_HASHED_ASSET_RE = re.compile(
    r"-[A-Za-z0-9_-]{8,}\.(?:js|mjs|css|map|woff2?|ttf|otf|eot|svg|png|jpe?g|gif|webp|avif|ico)$",
    re.IGNORECASE,
)
_IMMUTABLE_ASSET_CACHE = "public, max-age=31536000, immutable"
_DEFAULT_ASSET_CACHE = "public, max-age=86400"


def _asset_cache_control(asset_path: str) -> str:
    if _HASHED_ASSET_RE.search(asset_path):
        return _IMMUTABLE_ASSET_CACHE
    return _DEFAULT_ASSET_CACHE


@lru_cache(maxsize=8)
def _render_index_html(
    template_path: str,
    inode: int,
    mtime_ns: int,
    size: int,
    title: str,
    description: str,
    keywords: str,
    opacity: str,
    background: str,
) -> str:
    """Render index.html once per (theme file version, site config) pair.

    The stat fields keep the cache honest when a theme is replaced in place;
    config values are part of the key so admin edits are visible immediately
    without any cross-module invalidation hook.
    """
    return (
        Path(template_path)
        .read_text(encoding="utf-8")
        .replace("{{title}}", html.escape(title))
        .replace("{{description}}", html.escape(description))
        .replace("{{keywords}}", html.escape(keywords))
        .replace("{{opacity}}", html.escape(opacity))
        .replace("{{background}}", html.escape(background))
    )


@router.get("/themes/{theme_name}/assets/{asset_path:path}", include_in_schema=False)
async def named_theme_asset(theme_name: str, asset_path: str):
    return FileResponse(
        resolve_named_theme_file(theme_name, "assets", asset_path),
        headers={"Cache-Control": _asset_cache_control(asset_path)},
    )


@router.get("/assets/{asset_path:path}", include_in_schema=False)
async def theme_asset(asset_path: str):
    return FileResponse(
        resolve_theme_file("assets", asset_path),
        headers={"Cache-Control": _asset_cache_control(asset_path)},
    )


_NO_SPA_FALLBACK_PREFIXES = (
    "/assets/",
    "/themes/",
    "/api/",
    "/admin/",
    "/share/",
    "/chunk/",
    "/presign/",
    "/mcp/",
    "/upload/",
    "/raw/",
    "/parcel/",
    "/collect/",
    "/p2p/",
    "/manifest.webmanifest",
    "/sw.js",
    "/share-target",
)


def _is_non_spa_path(path: str) -> bool:
    return any(
        path == prefix.rstrip("/") or path.startswith(prefix)
        for prefix in _NO_SPA_FALLBACK_PREFIXES
    )


async def not_found_handler(request, exc=None):
    """区分"浏览器导航到未知路径"与"API 处理器抛出的 404"。

    Starlette 的 status-code handler 优先于 HTTPException 类 handler，
    直接注册 index 会让全应用所有 HTTPException(404) 变成 200 HTML 页
    （负路径测试抓到的存量 bug）。浏览器（Accept 含 text/html）仍拿到
    主题首页做 SPA 兜底；静态资源、API 前缀及 API 客户端拿到 JSON 404。
    """
    json_404 = JSONResponse(
        status_code=404,
        content={"code": 404, "message": "Not Found", "detail": "资源不存在"},
    )
    if (
        request is not None
        and request.method in {"GET", "HEAD"}
        and "text/html" in (request.headers.get("accept", ""))
        and not _is_non_spa_path(request.url.path)
    ):
        try:
            return await index(request, exc)
        except HTTPException:
            return json_404
    return json_404


@router.get("/")
async def index(request=None, exc=None):
    # Site config is admin input (and during the setup window anyone can claim it);
    # always escape before injecting into the theme template to prevent stored XSS
    # (mirrors the setup page).
    template_path = resolve_theme_file("index.html")
    try:
        stat_result = template_path.stat()
    except OSError:
        # resolve_theme_file 与 stat 之间文件被删除/替换时仍按 404 处理，
        # 不能退回缓存内容。
        raise HTTPException(status_code=404, detail="资源不存在")
    content = _render_index_html(
        str(template_path),
        stat_result.st_ino,
        stat_result.st_mtime_ns,
        stat_result.st_size,
        str(settings.name),
        str(settings.description),
        str(settings.keywords),
        str(settings.opacity),
        str(settings.background),
    )
    return HTMLResponse(
        content=content,
        media_type="text/html",
        headers={"Cache-Control": "no-cache"},
    )

@router.get("/robots.txt")
async def robots():
    return HTMLResponse(content=settings.robots_text, media_type="text/plain")


@router.get("/manifest.webmanifest", include_in_schema=False)
async def pwa_manifest():
    site_name = str(settings.name or "FileCodeBox").split(" - ")[0].strip() or "FileCodeBox"
    theme_key = str(settings.themes_select or "").strip("/")
    icon_src = (
        f"/{theme_key}/assets/favicon.svg"
        if theme_key.startswith("themes/")
        else "/assets/favicon.svg"
    )
    manifest = {
        "name": str(settings.name or "FileCodeBox"),
        "short_name": site_name[:16],
        "description": str(settings.description or "Lightweight self-hosted file locker"),
        "start_url": "/",
        "scope": "/",
        "display": "standalone",
        "theme_color": "#121211",
        "background_color": "#f2f1ec",
        "icons": [
            {
                "src": icon_src,
                "sizes": "any",
                "type": "image/svg+xml",
                "purpose": "any maskable",
            }
        ],
        "share_target": {
            "action": "/share-target",
            "method": "POST",
            "enctype": "multipart/form-data",
            "params": {
                "title": "title",
                "text": "text",
                "url": "url",
                "files": [
                    {
                        "name": "files",
                        "accept": ["*/*"],
                    }
                ],
            },
        },
    }
    return JSONResponse(
        content=manifest,
        media_type="application/manifest+json",
        headers={"Cache-Control": "no-cache"},
    )


@router.get("/sw.js", include_in_schema=False)
async def service_worker():
    sw_path = resolve_theme_file("sw.js")
    return FileResponse(
        sw_path,
        media_type="application/javascript",
        headers={
            "Cache-Control": "no-cache",
            "Service-Worker-Allowed": "/",
        },
    )


@router.api_route("/share-target", methods=["GET", "POST"], include_in_schema=False)
async def share_target_fallback():
    return RedirectResponse(url="/#/send", status_code=303)


@router.post("/")
async def get_config():
    return APIResponse(detail=build_public_config())


@router.get("/api/v1/config")
async def get_public_config():
    return APIResponse(
        detail={
            "config": build_public_config(),
            "meta": build_public_meta(),
        }
    )


@router.get("/health")
async def health_check():
    return APIResponse(
        detail={
            "status": "ok",
            "version": APP_VERSION,
            "storage": settings.file_storage,
            "theme": settings.themes_select,
        }
    )
