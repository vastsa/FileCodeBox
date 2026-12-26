"""In-memory single-worker P2P signaling (SSE + authenticated POST).

No WebSocket dependency required: works seamlessly with bare uvicorn and behind
standard HTTP reverse proxies. Tokens are hashed with SHA-256 and verified with
constant-time comparison.
"""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import secrets
import time
from dataclasses import dataclass, field
from typing import Any, Literal, Optional

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request
from pydantic import BaseModel, Field
from starlette.responses import StreamingResponse

from apps.base.auth import share_required_login
from apps.base.models import FileCodes, Parcels
from core.response import APIResponse
from core.settings import settings
from core.utils import sanitize_filename

p2p_api = APIRouter(prefix="/p2p", tags=["P2P"])

MAX_ACTIVE_ROOMS = 300
ROOM_IDLE_TTL_SECONDS = 600
MAX_FILES_PER_P2P_ROOM = 50
MAX_SIGNAL_BYTES = 32 * 1024
MAX_SIGNALS_PER_ROOM = 120
MAX_QUEUE_ITEMS = 64
SSE_KEEPALIVE_SECONDS = 15.0

_VALID_SIGNAL_TYPES = {"offer", "answer", "ice", "done", "reject"}
Role = Literal["sender", "receiver"]
RoomState = Literal["waiting", "paired", "fallback", "closed"]


def _hash_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _build_ice_servers() -> list[dict[str, str]]:
    raw = getattr(settings, "p2p_ice_servers", None)
    if not isinstance(raw, list):
        return []
    servers: list[dict[str, str]] = []
    for item in raw:
        url = str(item or "").strip()
        if url.lower().startswith(("stun:", "stuns:", "turn:", "turns:")):
            servers.append({"urls": url})
    return servers


@dataclass
class P2PRoom:
    code: str
    sender_token_hash: str
    files: list[dict[str, Any]]
    total_size: int
    created_at: float
    expires_at: float
    receiver_token_hash: str | None = None
    state: RoomState = "waiting"
    fallback_code: str | None = None
    signal_count: int = 0
    sender_queue: asyncio.Queue[dict[str, Any]] = field(
        default_factory=lambda: asyncio.Queue(maxsize=MAX_QUEUE_ITEMS)
    )
    receiver_queue: asyncio.Queue[dict[str, Any]] = field(
        default_factory=lambda: asyncio.Queue(maxsize=MAX_QUEUE_ITEMS)
    )

    def push_sender(self, event: dict[str, Any]) -> bool:
        if self.sender_queue.full():
            return False
        self.sender_queue.put_nowait(event)
        return True

    def push_receiver(self, event: dict[str, Any]) -> bool:
        if self.receiver_queue.full():
            return False
        self.receiver_queue.put_nowait(event)
        return True

    def is_expired(self, now: float | None = None) -> bool:
        current = time.monotonic() if now is None else now
        return self.state == "closed" or current >= self.expires_at


class P2PRoomManager:
    def __init__(self) -> None:
        self._rooms: dict[str, P2PRoom] = {}

    def _normalize(self, code: str) -> str:
        return str(code or "").strip().upper()

    def cleanup_expired(self) -> int:
        now = time.monotonic()
        expired_keys = [
            key for key, room in self._rooms.items() if room.is_expired(now)
        ]
        for key in expired_keys:
            room = self._rooms.pop(key, None)
            if room is not None:
                room.state = "closed"
                room.push_sender({"type": "closed"})
                room.push_receiver({"type": "closed"})
        return len(expired_keys)

    def has_code(self, code: str) -> bool:
        self.cleanup_expired()
        return self._normalize(code) in self._rooms

    def get_room(self, code: str) -> P2PRoom | None:
        self.cleanup_expired()
        return self._rooms.get(self._normalize(code))

    def create_room(
        self,
        *,
        code: str,
        files: list[dict[str, Any]],
        total_size: int,
    ) -> tuple[P2PRoom, str]:
        self.cleanup_expired()
        if len(self._rooms) >= MAX_ACTIVE_ROOMS:
            raise HTTPException(
                status_code=503, detail="当前直传通道已满，请稍后重试或直接存柜"
            )
        sender_token = secrets.token_urlsafe(32)
        now = time.monotonic()
        key = self._normalize(code)
        room = P2PRoom(
            code=code,
            sender_token_hash=_hash_token(sender_token),
            files=files,
            total_size=total_size,
            created_at=now,
            expires_at=now + ROOM_IDLE_TTL_SECONDS,
        )
        self._rooms[key] = room
        return room, sender_token

    def close_room(self, code: str) -> P2PRoom | None:
        key = self._normalize(code)
        room = self._rooms.pop(key, None)
        if room is not None:
            room.state = "closed"
            room.push_receiver({"type": "closed"})
            room.push_sender({"type": "closed"})
        return room

    def clear_all(self) -> None:
        for room in list(self._rooms.values()):
            room.state = "closed"
            room.push_receiver({"type": "closed"})
            room.push_sender({"type": "closed"})
        self._rooms.clear()

    async def shutdown(self) -> None:
        self.clear_all()


p2p_manager = P2PRoomManager()


class P2PFileMeta(BaseModel):
    name: str = Field(..., min_length=1, max_length=255)
    size: int = Field(..., ge=0)
    type: str = Field(default="application/octet-stream", max_length=128)


class P2PCreateRoomRequest(BaseModel):
    files: list[P2PFileMeta] = Field(..., min_length=1, max_length=MAX_FILES_PER_P2P_ROOM)


class P2PFallbackRequest(BaseModel):
    fallback_code: str = Field(..., min_length=1, max_length=255)


def _verify_role(room: P2PRoom, raw_token: str | None) -> Role:
    if not raw_token:
        raise HTTPException(status_code=403, detail="直传鉴权失败")
    token_hash = _hash_token(raw_token.strip())
    if hmac.compare_digest(token_hash, room.sender_token_hash):
        return "sender"
    if room.receiver_token_hash and hmac.compare_digest(
        token_hash, room.receiver_token_hash
    ):
        return "receiver"
    raise HTTPException(status_code=403, detail="直传鉴权失败")


def _require_sender(room: P2PRoom, raw_token: str | None) -> None:
    if _verify_role(room, raw_token) != "sender":
        raise HTTPException(status_code=403, detail="仅发送端可执行此操作")


def _public_p2p_summary(room: P2PRoom) -> dict[str, Any]:
    return {
        "code": room.code,
        "name": (
            room.files[0]["name"]
            if len(room.files) == 1
            else f"{len(room.files)} 个文件"
        ),
        "size": room.total_size,
        "type": "p2p",
        "is_text": False,
        "file_count": len(room.files),
        "files": room.files,
        "p2p_state": room.state,
        "fallback_code": room.fallback_code,
    }


@p2p_api.post("/room", dependencies=[Depends(share_required_login)])
async def create_p2p_room(
    data: P2PCreateRoomRequest,
    request: Request,
):
    from apps.base.utils import get_random_code, ip_limit

    if not int(getattr(settings, "p2p_enabled", 1) or 0):
        raise HTTPException(status_code=403, detail="站点未开启 P2P 直传")

    ip = ip_limit["upload"](request)
    sanitized_files: list[dict[str, Any]] = []
    total_size = 0
    for f in data.files:
        leaf = f.name.rsplit("/", 1)[-1].rsplit("\\", 1)[-1]
        safe_name = await sanitize_filename(leaf or "file")
        sanitized_files.append(
            {
                "name": safe_name,
                "size": int(f.size),
                "type": (f.type or "application/octet-stream").strip()[:128],
            }
        )
        total_size += int(f.size)

    code = await get_random_code()
    room, sender_token = p2p_manager.create_room(
        code=code, files=sanitized_files, total_size=total_size
    )
    ip_limit["upload"].add_ip(ip)
    return APIResponse(
        detail={
            "code": room.code,
            "sender_token": sender_token,
            "expires_in": ROOM_IDLE_TTL_SECONDS,
            "ice_servers": _build_ice_servers(),
        }
    )


@p2p_api.post("/room/{code}/join")
async def join_p2p_room(code: str, request: Request):
    from apps.base.utils import ip_limit

    ip = ip_limit["error"](request)
    room = p2p_manager.get_room(code)
    if not room:
        ip_limit["error"].add_ip(ip)
        raise HTTPException(status_code=404, detail="直传通道不存在或已失效")

    if room.state == "fallback" and room.fallback_code:
        return APIResponse(
            detail={
                "mode": "fallback",
                "code": room.code,
                "fallback_code": room.fallback_code,
            }
        )

    if room.state == "paired" and room.receiver_token_hash:
        raise HTTPException(status_code=409, detail="该直传通道正在传输中，请稍候")

    receiver_token = secrets.token_urlsafe(32)
    room.receiver_token_hash = _hash_token(receiver_token)
    room.state = "paired"
    room.expires_at = time.monotonic() + ROOM_IDLE_TTL_SECONDS
    room.push_sender({"type": "peer_joined"})
    return APIResponse(
        detail={
            "mode": "p2p",
            "code": room.code,
            "receiver_token": receiver_token,
            "files": room.files,
            "total_size": room.total_size,
            "ice_servers": _build_ice_servers(),
        }
    )


@p2p_api.get("/room/{code}/events")
async def stream_p2p_events(
    code: str,
    request: Request,
    role: str = Query(...),
    x_p2p_token: Optional[str] = Header(default=None),
):
    if role not in {"sender", "receiver"}:
        raise HTTPException(status_code=400, detail="role 必须是 sender 或 receiver")
    room = p2p_manager.get_room(code)
    if not room:
        raise HTTPException(status_code=404, detail="直传通道不存在或已失效")
    caller_role = _verify_role(room, x_p2p_token)
    if caller_role != role:
        raise HTTPException(status_code=403, detail="角色与凭证不匹配")

    queue = room.sender_queue if role == "sender" else room.receiver_queue

    async def event_stream():
        try:
            yield f"data: {json.dumps({'type': 'connected', 'state': room.state})}\n\n"
            while not room.is_expired():
                if await request.is_disconnected():
                    break
                try:
                    event = await asyncio.wait_for(
                        queue.get(), timeout=SSE_KEEPALIVE_SECONDS
                    )
                except asyncio.TimeoutError:
                    yield ": ping\n\n"
                    continue
                yield f"data: {json.dumps(event, ensure_ascii=False)}\n\n"
                if event.get("type") in {"closed", "fallback_ready"}:
                    break
        finally:
            if caller_role == "receiver":
                if room.state == "paired" and p2p_manager.get_room(room.code) is room:
                    room.receiver_token_hash = None
                    room.state = "waiting"
                    room.push_sender({"type": "peer_left"})
            else:
                if room.state != "fallback" and p2p_manager.get_room(room.code) is room:
                    p2p_manager.close_room(room.code)

    return StreamingResponse(
        event_stream(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache, no-store",
            "X-Accel-Buffering": "no",
            "X-Content-Type-Options": "nosniff",
        },
    )


@p2p_api.post("/room/{code}/signal")
async def send_p2p_signal(
    code: str,
    request: Request,
    x_p2p_token: Optional[str] = Header(default=None),
):
    room = p2p_manager.get_room(code)
    if not room:
        raise HTTPException(status_code=404, detail="直传通道不存在或已失效")
    role = _verify_role(room, x_p2p_token)

    declared = request.headers.get("content-length")
    if declared:
        try:
            if int(declared) > MAX_SIGNAL_BYTES:
                raise HTTPException(status_code=413, detail="信令载荷过大")
        except ValueError:
            raise HTTPException(status_code=400, detail="Content-Length 无效")

    body = bytearray()
    async for chunk in request.stream():
        body.extend(chunk)
        if len(body) > MAX_SIGNAL_BYTES:
            raise HTTPException(status_code=413, detail="信令载荷过大")

    try:
        message = json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        raise HTTPException(status_code=400, detail="信令 JSON 格式无效")
    if not isinstance(message, dict):
        raise HTTPException(status_code=400, detail="信令必须是对象")

    msg_type = message.get("type")
    if msg_type not in _VALID_SIGNAL_TYPES:
        raise HTTPException(status_code=400, detail="不支持的信令类型")
    payload = message.get("payload")
    if payload is not None and not isinstance(payload, dict):
        raise HTTPException(status_code=400, detail="payload 必须是对象")

    room.signal_count += 1
    if room.signal_count > MAX_SIGNALS_PER_ROOM:
        raise HTTPException(status_code=429, detail="信令请求过于频繁")

    room.expires_at = time.monotonic() + ROOM_IDLE_TTL_SECONDS
    outbound = {"type": msg_type, "from": role, "payload": payload or {}}
    delivered = (
        room.push_receiver(outbound) if role == "sender" else room.push_sender(outbound)
    )
    if not delivered:
        raise HTTPException(status_code=409, detail="对端信令队列已满")
    return APIResponse(detail={"ok": True})


@p2p_api.post("/room/{code}/fallback")
async def fallback_p2p_room(
    code: str,
    data: P2PFallbackRequest,
    x_p2p_token: Optional[str] = Header(default=None),
):
    room = p2p_manager.get_room(code)
    if not room:
        raise HTTPException(status_code=404, detail="直传通道不存在或已失效")
    _require_sender(room, x_p2p_token)

    fb_code = data.fallback_code.strip()
    exists = (
        await FileCodes.filter(code=fb_code).exists()
        or await Parcels.filter(code=fb_code, status="ready").exists()
    )
    if not exists:
        raise HTTPException(status_code=404, detail="转存目标取件码不存在")

    room.state = "fallback"
    room.fallback_code = fb_code
    room.expires_at = time.monotonic() + ROOM_IDLE_TTL_SECONDS
    room.push_receiver({"type": "fallback_ready", "fallback_code": fb_code})
    return APIResponse(detail={"ok": True, "fallback_code": fb_code})


@p2p_api.delete("/room/{code}")
async def close_p2p_room(
    code: str,
    x_p2p_token: Optional[str] = Header(default=None),
):
    room = p2p_manager.get_room(code)
    if not room:
        raise HTTPException(status_code=404, detail="直传通道不存在或已失效")
    _require_sender(room, x_p2p_token)
    p2p_manager.close_room(room.code)
    return APIResponse(detail={"ok": True})
