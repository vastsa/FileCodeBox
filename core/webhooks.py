"""Async, privacy-first, SSRF-hardened Webhook event dispatcher."""
from __future__ import annotations

import asyncio
import datetime
import hashlib
import hmac
import json
import time
import uuid
from typing import Any
from urllib.parse import urlsplit

import aiohttp

from core.logger import logger
from core.security import WEBHOOK_FORMATS, validate_webhook_url
from core.settings import settings
from core.version import APP_VERSION

_MAX_PENDING_TASKS = 64
_MAX_CONCURRENT_DELIVERIES = 8
_MAX_ERROR_SNIPPET_BYTES = 512
_REQUEST_TIMEOUT = aiohttp.ClientTimeout(total=8, connect=4)

_pending_tasks: set[asyncio.Task[Any]] = set()
_semaphore_by_loop: dict[int, asyncio.Semaphore] = {}


def _get_semaphore() -> asyncio.Semaphore:
    loop = asyncio.get_running_loop()
    key = id(loop)
    sem = _semaphore_by_loop.get(key)
    if sem is None:
        if len(_semaphore_by_loop) > 8:
            _semaphore_by_loop.clear()
        sem = asyncio.Semaphore(_MAX_CONCURRENT_DELIVERIES)
        _semaphore_by_loop[key] = sem
    return sem


def detect_webhook_format(url: str, configured_format: str = "auto") -> str:
    fmt = str(configured_format or "auto").strip().lower()
    if fmt != "auto":
        return fmt if fmt in WEBHOOK_FORMATS else "json"
    host = (urlsplit(url).hostname or "").lower()
    if host.endswith("feishu.cn") or host.endswith("larksuite.com"):
        return "feishu"
    if host.endswith("dingtalk.com"):
        return "dingtalk"
    if host == "api.day.app" or host.endswith(".day.app"):
        return "bark"
    return "json"


def sign_webhook_payload(secret: str, timestamp: str, body_bytes: bytes) -> str:
    """Compute HMAC-SHA256 signature over ``<timestamp>.<body>``."""
    digest = hmac.new(
        secret.encode("utf-8"),
        f"{timestamp}.".encode("utf-8") + body_bytes,
        hashlib.sha256,
    ).hexdigest()
    return f"sha256={digest}"


def _format_human_size(size: Any) -> str:
    try:
        n_f = float(size or 0)
    except (TypeError, ValueError):
        return ""
    if n_f < 1024:
        return f"{int(n_f)} B"
    for unit in ("KB", "MB", "GB", "TB"):
        n_f /= 1024.0
        if n_f < 1024 or unit == "TB":
            return f"{n_f:.1f} {unit}"
    return f"{n_f:.1f} TB"


def _format_summary(event: str, site_name: str, data: dict[str, Any]) -> tuple[str, str]:
    """Build a short human-readable title/body without sensitive payloads."""
    code = str(data.get("code") or "")
    name = str(data.get("name") or "")
    size_label = _format_human_size(data.get("size"))
    prefix = site_name or "FileCodeBox"

    if event == "webhook.test":
        title = f"{prefix} · Webhook 测试"
        body = "通知配置正常，后续将在指定事件触发时推送元数据摘要。"
        return title, body

    if event == "share.created":
        title = f"{prefix} · 新分享已寄出"
        parts = [f"取件码：{code}" if code else ""]
        if name:
            parts.append(f"名称：{name}")
        if size_label:
            parts.append(f"大小：{size_label}")
        if data.get("expired_at"):
            parts.append(f"过期：{data['expired_at']}")
        elif data.get("expired_count") and int(data["expired_count"]) > 0:
            parts.append(f"次数：{data['expired_count']}")
        return title, "\n".join(p for p in parts if p)

    if event == "share.picked":
        title = f"{prefix} · 分享已被取件"
        parts = [f"取件码：{code}" if code else ""]
        if name:
            parts.append(f"名称：{name}")
        if data.get("used_count") is not None:
            parts.append(f"已取：{data['used_count']} 次")
        if data.get("remaining_downloads") is not None:
            parts.append(f"剩余：{data['remaining_downloads']} 次")
        return title, "\n".join(p for p in parts if p)

    if event == "collect.submitted":
        title = f"{prefix} · 收件箱收到新包裹"
        parts = [f"投递码：{code}" if code else ""]
        if name:
            parts.append(f"名称：{name}")
        if size_label:
            parts.append(f"大小：{size_label}")
        return title, "\n".join(p for p in parts if p)

    return f"{prefix} · {event}", f"事件：{event}"


def build_webhook_body(
    *,
    event: str,
    delivery_id: str,
    site_name: str,
    data: dict[str, Any],
    fmt: str,
) -> dict[str, Any]:
    if fmt == "json":
        iso_ts = (
            datetime.datetime.now(datetime.timezone.utc)
            .replace(microsecond=0)
            .isoformat()
            .replace("+00:00", "Z")
        )
        return {
            "event": event,
            "delivery_id": delivery_id,
            "timestamp": iso_ts,
            "site": {"name": site_name},
            "data": data,
        }

    title, body = _format_summary(event, site_name, data)
    text = f"{title}\n{body}" if body else title

    if fmt == "feishu":
        return {"msg_type": "text", "content": {"text": text}}
    if fmt == "dingtalk":
        return {"msgtype": "text", "text": {"content": text}}
    if fmt == "bark":
        return {"title": title, "body": body, "group": "FileCodeBox"}

    return {"event": event, "delivery_id": delivery_id, "data": data}


async def send_webhook_once(
    *,
    url: str,
    event: str,
    data: dict[str, Any],
    fmt: str = "auto",
    secret: str = "",
    allow_private: bool = False,
) -> dict[str, Any]:
    """Validate target URL (including DNS SSRF check) and send a single webhook POST."""
    resolved_format = detect_webhook_format(url, fmt)
    started = time.monotonic()

    try:
        safe_url = await asyncio.to_thread(
            validate_webhook_url,
            url,
            allow_private=allow_private,
            resolve_dns=True,
        )
        if not safe_url:
            raise ValueError("Webhook 地址不能为空")
    except ValueError as exc:
        return {
            "ok": False,
            "status_code": None,
            "latency_ms": int((time.monotonic() - started) * 1000),
            "format": resolved_format,
            "error": str(exc),
        }

    delivery_id = uuid.uuid4().hex
    timestamp = str(int(time.time()))
    payload = build_webhook_body(
        event=event,
        delivery_id=delivery_id,
        site_name=str(getattr(settings, "name", "FileCodeBox") or "FileCodeBox"),
        data=data,
        fmt=resolved_format,
    )
    body_bytes = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode(
        "utf-8"
    )
    headers = {
        "Content-Type": "application/json; charset=utf-8",
        "User-Agent": f"FileCodeBox-Webhook/{APP_VERSION}",
        "X-FCB-Event": event,
        "X-FCB-Delivery": delivery_id,
        "X-FCB-Timestamp": timestamp,
    }
    if secret:
        headers["X-FCB-Signature"] = sign_webhook_payload(secret, timestamp, body_bytes)

    try:
        async with aiohttp.ClientSession(timeout=_REQUEST_TIMEOUT) as session:
            async with session.post(
                safe_url,
                data=body_bytes,
                headers=headers,
                allow_redirects=False,
            ) as resp:
                status_code = resp.status
                raw_snippet = await resp.content.read(_MAX_ERROR_SNIPPET_BYTES)
                latency_ms = int((time.monotonic() - started) * 1000)
                if 200 <= status_code < 300:
                    return {
                        "ok": True,
                        "status_code": status_code,
                        "latency_ms": latency_ms,
                        "format": resolved_format,
                        "error": None,
                    }
                snippet = raw_snippet.decode("utf-8", errors="replace").strip()
                err = f"HTTP {status_code}"
                if snippet:
                    err = f"{err}: {snippet[:160]}"
                return {
                    "ok": False,
                    "status_code": status_code,
                    "latency_ms": latency_ms,
                    "format": resolved_format,
                    "error": err,
                }
    except asyncio.TimeoutError:
        return {
            "ok": False,
            "status_code": None,
            "latency_ms": int((time.monotonic() - started) * 1000),
            "format": resolved_format,
            "error": "请求超时（8s）",
        }
    except aiohttp.ClientError as exc:
        return {
            "ok": False,
            "status_code": None,
            "latency_ms": int((time.monotonic() - started) * 1000),
            "format": resolved_format,
            "error": f"网络错误：{exc}",
        }
    except Exception as exc:
        logger.warning("Webhook 发送异常 event=%s: %s", event, exc)
        return {
            "ok": False,
            "status_code": None,
            "latency_ms": int((time.monotonic() - started) * 1000),
            "format": resolved_format,
            "error": f"发送失败：{exc}",
        }


async def _deliver_in_background(
    *,
    url: str,
    event: str,
    data: dict[str, Any],
    fmt: str,
    secret: str,
    allow_private: bool,
) -> None:
    sem = _get_semaphore()
    try:
        async with sem:
            result = await send_webhook_once(
                url=url,
                event=event,
                data=data,
                fmt=fmt,
                secret=secret,
                allow_private=allow_private,
            )
            if not result.get("ok"):
                logger.warning(
                    "Webhook 投递失败 event=%s status=%s error=%s",
                    event,
                    result.get("status_code"),
                    result.get("error"),
                )
    except asyncio.CancelledError:
        raise
    except Exception:
        logger.warning("Webhook 后台任务异常 event=%s", event, exc_info=True)


def emit_webhook_event(event: str, data: dict[str, Any]) -> bool:
    """Schedule a non-blocking webhook event if enabled and subscribed.

    Returns True if a background task was scheduled, False otherwise.
    Never raises and never blocks the caller.
    """
    try:
        if not int(getattr(settings, "webhook_enabled", 0) or 0):
            return False
        url = str(getattr(settings, "webhook_url", "") or "").strip()
        if not url:
            return False
        events = getattr(settings, "webhook_events", []) or []
        if event not in events:
            return False
        if len(_pending_tasks) >= _MAX_PENDING_TASKS:
            logger.warning("Webhook 队列已满（%s），丢弃事件 %s", _MAX_PENDING_TASKS, event)
            return False
        loop = asyncio.get_running_loop()
        task = loop.create_task(
            _deliver_in_background(
                url=url,
                event=event,
                data=dict(data),
                fmt=str(getattr(settings, "webhook_format", "auto") or "auto"),
                secret=str(getattr(settings, "webhook_secret", "") or ""),
                allow_private=bool(int(getattr(settings, "webhook_allow_private", 0) or 0)),
            )
        )
        _pending_tasks.add(task)
        task.add_done_callback(_pending_tasks.discard)
        return True
    except RuntimeError:
        # Called outside an active event loop.
        return False
    except Exception:
        logger.warning("调度 Webhook 事件失败 event=%s", event, exc_info=True)
        return False


async def shutdown_webhooks() -> None:
    """Cancel and drain pending webhook delivery tasks during app shutdown."""
    if not _pending_tasks:
        return
    tasks = list(_pending_tasks)
    for task in tasks:
        task.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)
    _pending_tasks.clear()
