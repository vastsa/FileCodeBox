"""In-memory single-worker event bus for Collect Box submissions.

Used by Phase 3 MCP ``check_drop_slot`` long-polling without external brokers.
"""
from __future__ import annotations

import asyncio

_MAX_WATCHERS = 256
_box_events: dict[int, asyncio.Event] = {}


def notify_box_submission(box_id: int) -> None:
    event = _box_events.get(box_id)
    if event is not None:
        event.set()


async def wait_for_box_submission(box_id: int, timeout: float = 30.0) -> bool:
    """Wait until a new submission arrives for ``box_id`` or ``timeout`` expires."""
    clamped = max(0.0, min(60.0, float(timeout)))
    if clamped == 0.0:
        return False

    event = _box_events.get(box_id)
    created = False
    if event is None:
        if len(_box_events) >= _MAX_WATCHERS:
            return False
        event = asyncio.Event()
        _box_events[box_id] = event
        created = True

    try:
        await asyncio.wait_for(event.wait(), timeout=clamped)
        event.clear()
        return True
    except asyncio.TimeoutError:
        return False
    finally:
        if created and _box_events.get(box_id) is event:
            _box_events.pop(box_id, None)
