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
from core.storage import FileStorageInterface, storages
from apps.base.upload_sessions import retire_presign, upload_guard
from apps.base.services import stored_file_of
from apps.base.local_share import should_skip_storage_delete
from core.utils import get_now

def _prune_empty_dirs(base_dir: str) -> None:
    if not os.path.isdir(base_dir):
        return
    base_real = os.path.realpath(base_dir)
    for root, dirs, files in os.walk(base_dir, topdown=False):
        if os.path.realpath(root) == base_real:
            continue
        if not dirs and not files:
            try:
                os.rmdir(root)
            except OSError:
                continue
        else:
            # topdown=False already attempted children; re-check in case empty subdirs were removed
            try:
                if not os.listdir(root):
                    os.rmdir(root)
            except OSError:
                continue


async def delete_expire_files():
    while True:
        try:
            await refresh_settings()
            file_storage: FileStorageInterface = storages[settings.file_storage]()
            # 遍历 share目录下的所有文件夹，自底向上删除空目录（放入线程池避免阻塞事件循环）
            if settings.file_storage == "local":
                await asyncio.to_thread(_prune_empty_dirs, f"{data_root}/share/data")
            await ip_limit["error"].remove_expired_ip()
            await ip_limit["metadata"].remove_expired_ip()
            await ip_limit["upload"].remove_expired_ip()
            await ip_limit["login"].remove_expired_ip()
            await StorageReservation.filter(expires_at__lte=await get_now()).delete()
            expire_data = await FileCodes.filter(
                Q(expired_at__lt=await get_now()) | Q(expired_count=0)
            ).all()
            for exp in expire_data:
                try:
                    if not should_skip_storage_delete(exp):
                        await file_storage.delete_file(stored_file_of(exp))
                except Exception as e:
                    logger.error(f"删除过期文件失败 code={exp.code}: {e}")
                    continue  # Retain the expired row for the next cleanup pass.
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
                    async with upload_guard(session.upload_id):
                        if not await UploadChunk.filter(id=session.id, created_at__lt=expire_time).exists():
                            continue
                        save_path = session.save_path
                        if not save_path:
                            _, _, _, _, save_path = await get_chunk_file_path_name(
                                session.file_name, session.upload_id
                            )
                        await file_storage.clean_chunks(session.upload_id, save_path)
                        await UploadChunk.filter(upload_id=session.upload_id).delete()
                        await StorageReservation.filter(token=f"chunk:{session.upload_id}").delete()
                except Exception as e:
                    logger.error(
                        f"清理分片文件失败 upload_id={session.upload_id}: {e}"
                    )
                    # 存储清理失败（包括部分删除）时保留记录，下轮继续重试。
                    continue


        except Exception as e:
            logger.error(f"清理未完成上传任务异常: {e}")
        finally:
            await asyncio.sleep(3600)


async def clean_expired_presign_sessions():
    while True:
        try:
            await refresh_settings()
            storage: FileStorageInterface = storages[settings.file_storage]()
            now = await get_now()
            expired_sessions = await PresignUploadSession.filter(
                expires_at__lt=now
            ).all()
            for session in expired_sessions:
                async with upload_guard(session.upload_id):
                    current = await PresignUploadSession.filter(id=session.id, expires_at__lt=now).first()
                    if current:
                        await retire_presign(current, storage)
        except Exception as e:
            logger.error(f"清理过期预签名会话异常: {e}")
        finally:
            await asyncio.sleep(900)
