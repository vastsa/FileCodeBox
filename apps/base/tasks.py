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
    PresignUploadAttempt,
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
from apps.base.presign_lock import presign_session_lock
from core.utils import get_now
from tortoise.transactions import in_transaction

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
    expired_sessions = await PresignUploadSession.filter(expires_at__lt=now).all()
    for snapshot in expired_sessions:
        with presign_session_lock(snapshot.upload_id) as acquired:
            if not acquired:
                continue
            session = await PresignUploadSession.filter(id=snapshot.id).first()
            if not session or session.expires_at >= now:
                continue
            if session.mode == "proxy":
                await StorageReservation.filter(token=f"presign:{session.upload_id}").delete()
                await PresignUploadSession.filter(id=session.id, mode="proxy").delete()
                continue
            # Delay cleanup so a PUT started before URL expiry can finish.
            if session.expires_at >= now - datetime.timedelta(hours=1):
                continue
            if session.mode == "confirming" and session.confirm_owner is None:
                # Compatibility with sessions completed by a pre-migration
                # worker whose final object was written to save_path.
                legacy = await FileCodes.filter(
                    file_path=os.path.dirname(session.save_path),
                    uuid_file_name=os.path.basename(session.save_path),
                ).first()
                if legacy:
                    changed = await PresignUploadSession.filter(
                        id=session.id, mode="confirming", confirm_owner=None
                    ).update(mode="complete", result_file_id=legacy.id)
                    if not changed:
                        continue
                    session.mode = "complete"
            if session.mode in {"direct", "confirming", "cancelled", "rejected"}:
                changed = await PresignUploadSession.filter(
                    id=session.id, mode=session.mode, confirm_owner=session.confirm_owner
                ).update(mode="cleaning", confirm_owner=None)
                if not changed:
                    continue
                session.mode = "cleaning"
                session.confirm_owner = None
            if session.mode not in {"cleaning", "complete"}:
                continue
            try:
                staged_key = FileUploadService.session_staging_path(session)
                await storage.delete_file(StoredFile(
                    file_path=os.path.dirname(staged_key),
                    uuid_file_name=os.path.basename(staged_key),
                ))
                if session.mode == "cleaning":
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
            await StorageReservation.filter(token=f"presign:{session.upload_id}").delete()
            await PresignUploadSession.filter(
                id=session.id, mode=session.mode, confirm_owner=session.confirm_owner
            ).delete()

    # Only a copy whose successful response was recorded can be reclaimed.
    # An ambiguous request may still complete, even long after a worker dies.
    # Only this database's exact recorded key can be deleted here; legacy
    # untracked common-prefix objects are deliberately never swept globally.
    cutoff = now - datetime.timedelta(days=1)
    old_attempts = await PresignUploadAttempt.filter(created_at__lt=cutoff, copy_completed=True).all()
    for snapshot in old_attempts:
        with presign_session_lock(snapshot.upload_id) as acquired:
            if not acquired:
                continue
            attempt = await PresignUploadAttempt.filter(id=snapshot.id).first()
            if not attempt or attempt.created_at >= cutoff or not attempt.copy_completed:
                continue
            session = await PresignUploadSession.filter(upload_id=attempt.upload_id).first()
            if session and session.mode == "confirming" and session.confirm_owner == attempt.owner:
                continue
            try:
                published = await FileCodes.filter(
                    file_path=os.path.dirname(attempt.object_key),
                    uuid_file_name=os.path.basename(attempt.object_key),
                ).exists()
                if not published:
                    await storage.delete_file(StoredFile(
                        file_path=os.path.dirname(attempt.object_key),
                        uuid_file_name=os.path.basename(attempt.object_key),
                    ))
                async with in_transaction() as connection:
                    await StorageReservation.filter(token=f"attempt:{attempt.owner}").using_db(connection).delete()
                    await PresignUploadAttempt.filter(id=attempt.id, owner=attempt.owner).using_db(connection).delete()
            except Exception as e:
                logger.error(f"清理直传尝试失败 upload_id={attempt.upload_id}: {e}")

    # S3 can complete an in-flight PUT/copy after a worker dies. Periodic
    # scanning is necessary even after its session row has been removed.
    before = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(days=1)
    namespace = FileUploadService.presign_namespace()
    for attempts in (False, True):
        try:
            continuation = None
            while True:
                if attempts:
                    keys, continuation = await storage.list_stale_presign_attempts_page(
                        before, continuation, namespace=namespace
                    )
                    prefix = f"{namespace}/promoted/"
                else:
                    keys, continuation = await storage.list_stale_presign_uploads_page(
                        before, continuation, namespace=namespace
                    )
                    prefix = f"{namespace}/staging/"
                for key in keys:
                    try:
                        parts = key.removeprefix(prefix).split("/")
                        upload_id = parts[0]
                        with presign_session_lock(upload_id) as acquired:
                            if not acquired:
                                continue
                            session = await PresignUploadSession.filter(upload_id=upload_id).first()
                            if not attempts and session is not None:
                                continue
                            if attempts:
                                if session and session.mode == "confirming" and session.confirm_owner == parts[1]:
                                    continue
                                if await PresignUploadAttempt.filter(owner=parts[1], object_key=key).exists():
                                    continue
                                if await FileCodes.filter(
                                    file_path=os.path.dirname(key), uuid_file_name=os.path.basename(key)
                                ).exists():
                                    continue
                            await storage.delete_file(StoredFile(
                                file_path=os.path.dirname(key), uuid_file_name=os.path.basename(key)
                            ))
                    except Exception as e:
                        logger.error(f"清理未跟踪直传文件失败 key={key}: {e}")
                if not continuation:
                    break
        except Exception as e:
            logger.error(f"清理未跟踪直传文件失败: {e}")


async def clean_expired_presign_sessions():
    while True:
        try:
            await clean_expired_presign_sessions_once()
        except Exception as e:
            logger.error(f"清理过期预签名会话异常: {e}")
        finally:
            await asyncio.sleep(900)
