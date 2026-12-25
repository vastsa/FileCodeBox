"""Serialize per-upload mutations, including expiry cleanup, across SQLite workers."""
import asyncio
import os
import zlib
from contextlib import asynccontextmanager
from functools import wraps
from weakref import WeakValueDictionary

from apps.base.models import PresignUploadSession
from apps.base.quota import release_storage
from core import database
from core.logger import logger
from core.storage import FileStorageInterface, StoredFile


# Fixed number of lock files, independent of user-supplied upload IDs. Queue
# local contenders asynchronously so they don't occupy the I/O thread pool.
_locks: WeakValueDictionary[int, asyncio.Lock] = WeakValueDictionary()


@asynccontextmanager
async def upload_guard(upload_id: str):
    slot = zlib.crc32(upload_id.encode()) % 256
    lock = _locks.setdefault(slot, asyncio.Lock())
    async with lock:
        directory = database.data_root / ".upload-locks"
        directory.mkdir(exist_ok=True)
        with (directory / f"{slot:02x}").open("a+") as handle:
            await asyncio.to_thread(database._lock_file, handle)
            try:
                yield
            finally:
                database._unlock_file(handle)


def serialized_upload(handler):
    """Acquire before reading the session so retries never see stale state."""
    @wraps(handler)
    async def guarded(upload_id, *args, **kwargs):
        async with upload_guard(upload_id):
            return await handler(upload_id, *args, **kwargs)
    return guarded


async def retire_presign(session: PresignUploadSession, storage: FileStorageInterface) -> None:
    """Keep a cleanup marker until the last possible reuse of a signed PUT."""
    if session.mode in {"direct", "cleanup"}:
        expired = await session.is_expired()
        if session.mode != "cleanup":
            session.mode = "cleanup"
            await session.save(update_fields=["mode"])
        await release_storage(f"presign:{session.upload_id}")
        try:
            await storage.delete_file(StoredFile(
                file_path=os.path.dirname(session.save_path),
                uuid_file_name=os.path.basename(session.save_path),
            ))
        except Exception:
            logger.warning("直传临时对象清理失败，等待重试 upload_id=%s", session.upload_id, exc_info=True)
            return
        if not expired:
            return
    else:
        await release_storage(f"presign:{session.upload_id}")
    await session.delete()
