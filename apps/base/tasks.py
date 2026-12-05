# @Time    : 2023/8/15 22:00
# @Author  : Lan
# @File    : tasks.py
# @Software: PyCharm
import asyncio
import datetime
import os

from tortoise.expressions import Q

from apps.base.models import (
    FileCodes,
    PresignUploadSession,
    StorageReservation,
    UploadChunk,
)
from apps.base.utils import ip_limit, get_chunk_file_path_name
from apps.base.config import refresh_settings
from core.logger import logger
from core.settings import settings, data_root
from core.storage import FileStorageInterface, StoredFile, storages
from apps.base.services import FileUploadService, stored_file_of
from apps.base.local_share import is_local_ref
from core.utils import get_now

async def delete_expire_files():
    while True:
        try:
            await refresh_settings()
            file_storage: FileStorageInterface = storages[settings.file_storage]()
            # 遍历 share目录下的所有文件夹，删除空的文件夹，并判断父目录是否为空，如果为空也删除
            if settings.file_storage == "local":
                for root, dirs, files in os.walk(f"{data_root}/share/data"):
                    if not dirs and not files:
                        os.rmdir(root)
            await ip_limit["error"].remove_expired_ip()
            await ip_limit["metadata"].remove_expired_ip()
            await ip_limit["upload"].remove_expired_ip()
            await StorageReservation.filter(expires_at__lte=await get_now()).delete()
            expire_data = await FileCodes.filter(
                Q(expired_at__lt=await get_now()) | Q(expired_count=0)
            ).all()
            for exp in expire_data:
                try:
                    if not is_local_ref(exp):
                        await file_storage.delete_file(stored_file_of(exp))
                except Exception as e:
                    logger.error(f"删除过期文件失败 code={exp.code}: {e}")
                try:
                    await exp.delete()
                except Exception as e:
                    logger.error(f"删除记录失败 code={exp.code}: {e}")
        except Exception as e:
            logger.error(e)
        finally:
            await asyncio.sleep(600)


async def clean_incomplete_uploads():
    while True:
        try:
            await refresh_settings()
            file_storage: FileStorageInterface = storages[settings.file_storage]()
            expire_hours = getattr(settings, "chunk_expire_hours", 24)
            now = await get_now()
            expire_time = now - datetime.timedelta(hours=expire_hours)
            expired_sessions = await UploadChunk.filter(
                chunk_index=-1, created_at__lt=expire_time
            ).all()

            for session in expired_sessions:
                try:
                    save_path = session.save_path
                    if not save_path:
                        _, _, _, _, save_path = await get_chunk_file_path_name(
                            session.file_name, session.upload_id
                        )
                    await file_storage.clean_chunks(session.upload_id, save_path)
                except Exception as e:
                    logger.error(
                        f"清理分片文件失败 upload_id={session.upload_id}: {e}"
                    )
                    # 存储清理失败（包括部分删除）时保留记录，下轮继续重试。
                    continue

                try:
                    await UploadChunk.filter(upload_id=session.upload_id).delete()
                    await StorageReservation.filter(
                        token=f"chunk:{session.upload_id}"
                    ).delete()
                    logger.info(f"已清理过期上传会话 upload_id={session.upload_id}")
                except Exception as e:
                    logger.error(
                        f"删除分片记录失败 upload_id={session.upload_id}: {e}"
                    )

        except Exception as e:
            logger.error(f"清理未完成上传任务异常: {e}")
        finally:
            await asyncio.sleep(3600)


async def clean_expired_presign_sessions_once():
    await refresh_settings()
    storage: FileStorageInterface = storages[settings.file_storage]()
    now = await get_now()
    expired_sessions = await PresignUploadSession.filter(
        expires_at__lt=now
    ).all()
    for session in expired_sessions:
        if session.mode == "confirming":
            # No safe lease/fencing exists yet. Do not delete an active
            # confirmation or discard evidence after a worker crash.
            continue
        if session.mode == "proxy":
            await StorageReservation.filter(token=f"presign:{session.upload_id}").delete()
            await PresignUploadSession.filter(id=session.id, mode="proxy").delete()
            continue
        # A PUT started before expiry can finish later. Retain the row
        # for a grace period and retry failed deletes on the next pass.
        if session.expires_at >= now - datetime.timedelta(hours=1):
            continue
        if session.mode in {"direct", "cancelled", "rejected"}:
            claimed = await PresignUploadSession.filter(
                id=session.id, mode=session.mode
            ).update(mode="cleaning")
            if not claimed:
                continue
            session.mode = "cleaning"
        if session.mode not in {"cleaning", "complete"}:
            continue
        try:
            staged_key = FileUploadService.presign_staging_path(session.upload_id)
            await storage.delete_file(StoredFile(
                file_path=os.path.dirname(staged_key),
                uuid_file_name=os.path.basename(staged_key),
            ))
            if session.mode == "cleaning":
                # Legacy direct PUTs used the final path; published files
                # must never be removed by session cleanup.
                final_dir = os.path.dirname(session.save_path)
                final_name = os.path.basename(session.save_path)
                published = await FileCodes.filter(
                    file_path=final_dir, uuid_file_name=final_name
                ).exists()
                if not published:
                    await storage.delete_file(StoredFile(
                        file_path=final_dir, uuid_file_name=final_name
                    ))
        except Exception as e:
            logger.error(f"清理过期直传文件失败 upload_id={session.upload_id}: {e}")
            continue
        await StorageReservation.filter(
            token=f"presign:{session.upload_id}"
        ).delete()
        await PresignUploadSession.filter(id=session.id, mode=session.mode).delete()

    # A PUT may finish even after the terminal session has been removed. Sweep
    # old, untracked staging keys; never remove one with any live session row.
    # This requires ListBucket and does not remove noncurrent object versions.
    try:
        before = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(days=1)
        continuation = None
        while True:
            keys, continuation = await storage.list_stale_presign_uploads_page(before, continuation)
            for key in keys:
                try:
                    upload_id = key.removeprefix("presign/staging/")
                    if not await PresignUploadSession.filter(upload_id=upload_id).exists():
                        await storage.delete_file(StoredFile(
                            file_path="presign/staging", uuid_file_name=upload_id
                        ))
                except Exception as e:
                    logger.error(f"清理未跟踪直传暂存文件失败 key={key}: {e}")
            if not continuation:
                break
    except Exception as e:
        logger.error(f"清理未跟踪直传暂存文件失败: {e}")


async def clean_expired_presign_sessions():
    while True:
        try:
            await clean_expired_presign_sessions_once()
        except Exception as e:
            logger.error(f"清理过期预签名会话异常: {e}")
        finally:
            await asyncio.sleep(900)
