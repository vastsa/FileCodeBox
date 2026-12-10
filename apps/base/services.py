"""apps.base service layer: upload orchestration shared by share/chunk/presign.

Handlers in views.py keep HTTP concerns (form parsing, session lookup, status
codes for malformed requests, rate limiting); this module owns the business
workflow: quota reservation, storage writes, share-record creation, and
failure rollback/cleanup.
"""
import hashlib
import os

from fastapi import HTTPException, UploadFile
from fastapi.responses import FileResponse, Response, StreamingResponse
from tortoise.transactions import in_transaction

from core.logger import logger
from core.settings import settings
from core.storage import FileStorageInterface, StoredDownload, StoredFile, storages

from apps.base.file_validation import validate_upload_file
from apps.base.local_share import build_local_ref_download, is_local_ref
from apps.base.models import FileCodes, PresignUploadAttempt, PresignUploadSession, StorageReservation, UploadChunk
from apps.base.presign_lock import presign_session_lock
from apps.base.quota import release_storage, reserve_storage
from apps.base.utils import build_file_path, get_expire_info, validate_expire_parameters
from core.utils import get_now

import uuid
import datetime

# 预签名上传会话有效期（秒）
PRESIGN_SESSION_EXPIRES = 900  # 15分钟
MAX_UNRESOLVED_PRESIGN_ATTEMPTS = 2


def stored_file_of(code: FileCodes) -> StoredFile:
    """Adapter: project an ORM FileCodes row onto the storage-layer contract."""
    return StoredFile(
        file_path=code.file_path,
        uuid_file_name=code.uuid_file_name,
        code=code.code,
        prefix=code.prefix,
        suffix=code.suffix,
        text=code.text or "",
    )


async def get_stored_download(file_code, file_storage: FileStorageInterface | None = None) -> StoredDownload:
    if is_local_ref(file_code):
        return build_local_ref_download(file_code)
    storage = file_storage or storages[settings.file_storage]()
    return await storage.get_file_response(stored_file_of(file_code))


async def rollback_saved_file(
    storage: FileStorageInterface,
    file_path: str,
    uuid_file_name: str,
    *,
    context: str,
    upload_id: str | None = None,
) -> None:
    """Best-effort delete of a stored file after a failed upload workflow.

    Rollback failures are logged (with traceback) and swallowed: the original
    error must propagate; the file, if left behind, is cleaned by the expiry
    task once its orphaned record ages out.
    """
    try:
        await storage.delete_file(
            StoredFile(file_path=file_path, uuid_file_name=uuid_file_name)
        )
    except Exception:
        logger.warning(
            "%s：回滚删除已保存文件失败%s",
            context,
            f" upload_id={upload_id}" if upload_id else "",
            exc_info=True,
        )


async def validate_file_size(file: UploadFile, max_size: int) -> int:
    """Return the upload's size, rejecting anything above max_size."""
    size = file.size
    if size is None:
        # 无长度声明的上传（如 chunked 传输）：必须走底层文件对象拿末尾偏移。
        # 注意两层都不能用：UploadFile.seek 只接受单参数（TypeError）；
        # 底层 SpooledTemporaryFile.seek 是同步方法（不能 await）。
        file.file.seek(0, 2)
        size = file.file.tell()
        file.file.seek(0)
    if size > max_size:
        max_size_mb = max_size / (1024 * 1024)
        raise HTTPException(
            status_code=403, detail=f"大小超过限制,最大为{max_size_mb:.2f} MB"
        )
    return size


def chunk_reservation_ttl() -> int:
    ttl = max(1, int(getattr(settings, "chunk_expire_hours", 24))) * 3600
    return ttl


class FileUploadService:
    """统一的文件上传服务"""

    @staticmethod
    def _storage() -> FileStorageInterface:
        return storages[settings.file_storage]()

    @staticmethod
    def presign_namespace() -> str:
        prefix = settings.storage_path.strip("/")
        digest = hashlib.sha256(prefix.encode("utf-8")).hexdigest()
        return f"presign-v2/{digest}"

    @staticmethod
    def presign_staging_path(upload_id: str, namespace: str | None = None) -> str:
        """Untrusted PUT destination, disjoint from final share keys."""
        return f"{namespace or FileUploadService.presign_namespace()}/staging/{upload_id}"

    @staticmethod
    def session_staging_path(session: PresignUploadSession) -> str:
        # Existing sessions used the shared pre-v2 key layout.
        return session.staging_key or f"presign/staging/{session.upload_id}"

    @staticmethod
    def presign_attempt_path(
        upload_id: str, owner: str, file_name: str, namespace: str | None = None
    ) -> str:
        return f"{namespace or FileUploadService.presign_namespace()}/promoted/{upload_id}/{owner}/{file_name}"

    @staticmethod
    async def generate_file_path(
        file_name: str, upload_id: str | None = None
    ) -> tuple[str, str, str, str, str]:
        """Delegates path generation to apps.base.utils.build_file_path."""
        return await build_file_path(file_name, upload_id or uuid.uuid4().hex)

    @staticmethod
    async def create_file_record(
        file_name: str,
        file_size: int,
        file_path: str,
        expire_value: int,
        expire_style: str,
        **extra_fields,
    ) -> str:
        """统一创建FileCodes记录，返回code"""
        expired_at, expired_count, used_count, code = await get_expire_info(
            expire_value, expire_style
        )
        prefix, suffix = os.path.splitext(file_name)

        await FileCodes.create(
            code=code,
            prefix=prefix,
            suffix=suffix,
            uuid_file_name=file_name,
            file_path=file_path,
            size=file_size,
            expired_at=expired_at,
            expired_count=expired_count,
            used_count=used_count,
            **extra_fields,
        )
        return code

    @staticmethod
    async def create_text_share(
        text: str, expire_value: int, expire_style: str
    ) -> str:
        """文本分享：配额预留 → 建分享记录 → 释放配额。"""
        text_size = len(text.encode("utf-8"))
        token = f"text:{uuid.uuid4().hex}"
        await reserve_storage(token, text_size, ttl_seconds=300)
        try:
            expired_at, expired_count, used_count, code = await get_expire_info(
                expire_value, expire_style
            )
            await FileCodes.create(
                code=code,
                text=text,
                expired_at=expired_at,
                expired_count=expired_count,
                used_count=used_count,
                size=text_size,
                prefix="Text",
            )
        finally:
            await release_storage(token)
        return code

    @staticmethod
    async def create_file_share(
        file: UploadFile, *, size: int, expire_value: int, expire_style: str
    ) -> dict[str, str]:
        """文件分享：路径生成 → 配额预留 → 存储写入 → 建分享记录，失败回滚已存文件。"""
        path, suffix, prefix, uuid_file_name, save_path = (
            await FileUploadService.generate_file_path(file.filename or "")
        )
        token = f"file:{uuid.uuid4().hex}"
        await reserve_storage(token, size, ttl_seconds=3600)
        storage = FileUploadService._storage()
        try:
            expired_at, expired_count, used_count, code = await get_expire_info(
                expire_value, expire_style
            )
            await storage.save_file(file.file, save_path, file.content_type)
            await FileCodes.create(
                code=code,
                prefix=prefix,
                suffix=suffix,
                uuid_file_name=uuid_file_name,
                file_path=path,
                size=size,
                expired_at=expired_at,
                expired_count=expired_count,
                used_count=used_count,
            )
        except Exception:
            await rollback_saved_file(
                storage, path, uuid_file_name, context="分享上传"
            )
            raise
        finally:
            await release_storage(token)
        # UploadFile.filename 类型为 str | None；路径生成已用 "" 兜底，
        # 响应处保持 str 以匹配 dict[str, str] 契约
        return {"code": code, "name": file.filename or ""}

    @staticmethod
    async def complete_chunked_upload(
        upload_id: str, chunk_info: UploadChunk, expire_value: int, expire_style: str
    ) -> dict[str, str]:
        """分片合并：配额 → 完整性/大小校验 → 合并 → 建分享记录 → 清理分片。

        失败路径的配额释放与清理范围与原实现逐一对齐：
        完整性校验失败仅抛 400（预留由 TTL 兜底）；合并失败清理分片文件后抛 500。
        """
        if chunk_info.completed:
            raise HTTPException(409, "上传会话已完成，仅待清理")
        storage = FileUploadService._storage()
        await reserve_storage(
            f"chunk:{upload_id}", chunk_info.file_size, ttl_seconds=chunk_reservation_ttl()
        )

        completed_chunks = await UploadChunk.filter(
            upload_id=upload_id, completed=True, chunk_index__gte=0
        ).all()
        if len(completed_chunks) != chunk_info.total_chunks:
            raise HTTPException(400, "分片不完整")

        # 用分片数 * chunk_size 校验最大可能大小
        max_total_size = len(completed_chunks) * chunk_info.chunk_size
        if max_total_size > settings.upload_size:
            save_path = chunk_info.save_path
            cleanup_succeeded = True
            if save_path:
                try:
                    await storage.clean_chunks(upload_id, save_path)
                except Exception:
                    cleanup_succeeded = False
                    logger.warning(
                        "分片超限中止：清理分片文件失败 upload_id=%s",
                        upload_id,
                        exc_info=True,
                    )
            if cleanup_succeeded:
                await UploadChunk.filter(upload_id=upload_id).delete()
            await release_storage(f"chunk:{upload_id}")
            max_size_mb = settings.upload_size / (1024 * 1024)
            raise HTTPException(
                403, f"实际上传大小超过限制，最大为 {max_size_mb:.2f} MB"
            )

        save_path = chunk_info.save_path
        path = os.path.dirname(save_path) if save_path else ""
        safe_file_name = os.path.basename(save_path) if save_path else ""
        prefix, suffix = os.path.splitext(safe_file_name)

        try:
            records = {r.chunk_index: r for r in completed_chunks}
            _, file_hash = await storage.merge_chunks(
                upload_id,
                chunk_info.total_chunks,
                chunk_info.chunk_size,
                save_path,
                records,
            )
            expired_at, expired_count, used_count, code = await get_expire_info(
                expire_value, expire_style
            )
            # 发布记录与会话终态一起提交；即使分享过期删除，会话也不能被复用。
            async with in_transaction() as connection:
                await FileCodes.create(
                    code=code,
                    file_hash=file_hash,  # 使用合并后计算的哈希
                    is_chunked=True,
                    upload_id=upload_id,
                    size=chunk_info.file_size,
                    expired_at=expired_at,
                    expired_count=expired_count,
                    used_count=used_count,
                    file_path=path,
                    uuid_file_name=safe_file_name,
                    prefix=prefix,
                    suffix=suffix,
                    using_db=connection,
                )
                chunk_info.completed = True
                await chunk_info.save(using_db=connection, update_fields=["completed"])
            try:
                await storage.clean_chunks(upload_id, save_path)
            except Exception:
                # 分享已创建：不把清理故障伪装成合并失败，保留会话供定时任务重试。
                logger.warning(
                    "分片合并完成：清理临时分片文件失败 upload_id=%s",
                    upload_id,
                    exc_info=True,
                )
            else:
                await UploadChunk.filter(upload_id=upload_id).delete()
            await release_storage(f"chunk:{upload_id}")
            return {"code": code, "name": safe_file_name}
        except ValueError as e:
            raise HTTPException(400, str(e))
        except Exception as e:
            # 合并失败时清理临时文件
            try:
                await storage.clean_chunks(upload_id, save_path)
            except Exception:
                logger.warning(
                    "分片合并失败：清理临时分片文件失败 upload_id=%s",
                    upload_id,
                    exc_info=True,
                )
            raise HTTPException(500, f"文件合并失败: {str(e)}")

    @staticmethod
    async def commit_proxy_upload(
        session: PresignUploadSession, file: UploadFile
    ) -> str:
        """预签名代理上传：配额 → 大小/类型/一致性校验 → 转存 → 建记录 → 会话清理。

        校验失败不释放预留（与原实现一致，由 TTL 兜底）。
        """
        await reserve_storage(
            f"presign:{session.upload_id}",
            session.file_size,
            ttl_seconds=PRESIGN_SESSION_EXPIRES,
        )

        file_size = await validate_file_size(file, settings.upload_size)
        await validate_upload_file(file)
        if abs(file_size - session.file_size) > 1024:
            raise HTTPException(400, "文件大小与声明不符")

        storage = FileUploadService._storage()
        try:
            await storage.save_file(file.file, session.save_path, file.content_type)
        except Exception as e:
            raise HTTPException(500, f"文件保存失败: {str(e)}")

        try:
            code = await FileUploadService.create_file_record(
                session.file_name,
                file_size,
                os.path.dirname(session.save_path),
                session.expire_value,
                session.expire_style,
            )
        except Exception:
            await rollback_saved_file(
                storage,
                os.path.dirname(session.save_path),
                os.path.basename(session.save_path),
                context="预签名代理上传：记录创建失败",
                upload_id=session.upload_id,
            )
            raise

        await session.delete()
        await release_storage(f"presign:{session.upload_id}")
        return code

    @staticmethod
    async def confirm_direct_upload(session: PresignUploadSession) -> str:
        # The lock remains held across S3 and DB operations. Its fixed, striped
        # files are never unlinked, so all same-host workers share the inode.
        with presign_session_lock(session.upload_id) as acquired:
            if not acquired:
                raise HTTPException(409, "上传确认正在处理或已完成")
            current = await PresignUploadSession.filter(id=session.id).first()
            if not current:
                raise HTTPException(404, "上传会话不存在")

            if current.mode == "complete":
                result = None
                if current.result_file_id is not None:
                    result = await FileCodes.filter(id=current.result_file_id).first()
                else:
                    # Pre-migration completed sessions stored the final key in
                    # save_path but did not persist a result id.
                    result = await FileCodes.filter(
                        file_path=os.path.dirname(current.save_path),
                        uuid_file_name=os.path.basename(current.save_path),
                    ).first()
                if result is None:
                    raise HTTPException(404, "上传结果不存在")
                return result.code

            if current.mode not in {"direct", "confirming"}:
                raise HTTPException(404, "上传会话不存在")
            if await current.is_expired():
                raise HTTPException(404, "上传会话已过期")

            # A confirming row with no owner comes from an older version. If
            # it already published a share, preserve it rather than duplicating.
            if current.mode == "confirming" and current.confirm_owner is None:
                legacy = await FileCodes.filter(
                    file_path=os.path.dirname(current.save_path),
                    uuid_file_name=os.path.basename(current.save_path),
                ).first()
                if legacy is not None:
                    changed = await PresignUploadSession.filter(
                        id=current.id, mode="confirming", confirm_owner=None
                    ).update(mode="complete", result_file_id=legacy.id)
                    if changed != 1:
                        raise HTTPException(409, "上传确认状态已改变")
                    await release_storage(f"presign:{current.upload_id}")
                    return legacy.code

            # Validate policy and actual size before creating an S3 copy. The
            # locked session can still expire while HEAD runs; claim checks it.
            await validate_expire_parameters(current.expire_value, current.expire_style)
            staged_key = FileUploadService.session_staging_path(current)
            storage = FileUploadService._storage()
            try:
                actual_size = await storage.get_file_size(staged_key)
            except FileNotFoundError as exc:
                raise HTTPException(404, "文件未上传或上传失败") from exc
            except Exception as exc:
                logger.warning("预签名确认：无法读取暂存对象大小 upload_id=%s", current.upload_id, exc_info=True)
                raise HTTPException(503, "无法验证上传文件大小，请稍后重试") from exc
            if actual_size != current.file_size or actual_size > settings.upload_size:
                changed = await PresignUploadSession.filter(
                    id=current.id, mode=current.mode, confirm_owner=current.confirm_owner
                ).update(mode="rejected", confirm_owner=None)
                if changed:
                    await rollback_saved_file(
                        storage, os.path.dirname(staged_key), os.path.basename(staged_key),
                        context="预签名确认：暂存对象大小不符", upload_id=current.upload_id,
                    )
                    await release_storage(f"presign:{current.upload_id}")
                raise HTTPException(400, "实际文件大小与声明不符或超过限制")

            owner = uuid.uuid4().hex
            namespace = current.presign_namespace or FileUploadService.presign_namespace()
            final_key = FileUploadService.presign_attempt_path(
                current.upload_id, owner, current.file_name, namespace
            )
            token = f"presign:{current.upload_id}"
            attempt_token = f"attempt:{owner}"
            # Reserve and claim together in SQLite. The attempt's reservation
            # has no normal TTL: a live copy or unresolved crash remains
            # accounted until publication or verified cleanup.
            async with in_transaction() as connection:
                pending = await PresignUploadAttempt.filter(
                    upload_id=current.upload_id
                ).using_db(connection).count()
                if pending >= MAX_UNRESOLVED_PRESIGN_ATTEMPTS:
                    raise HTTPException(409, "上传尝试尚未清理，请联系管理员")
                claimed = await PresignUploadSession.filter(
                    id=current.id, mode=current.mode, confirm_owner=current.confirm_owner,
                    expires_at__gt=await get_now(),
                ).using_db(connection).update(
                    mode="confirming", confirm_owner=owner, presign_namespace=namespace
                )
                if claimed != 1:
                    raise HTTPException(409, "上传确认状态已改变")
                await reserve_storage(
                    token, current.file_size, ttl_seconds=PRESIGN_SESSION_EXPIRES,
                    persist_without_limit=True,
                )
                if current.file_size > 0:
                    held = await StorageReservation.filter(
                        token=token, size=current.file_size
                    ).using_db(connection).update(
                        token=attempt_token, expires_at=datetime.datetime(9999, 12, 31, 23, 59, 59)
                    )
                    if held != 1:
                        raise RuntimeError("confirmation reservation missing")
                await PresignUploadAttempt.create(
                    upload_id=current.upload_id, owner=owner, object_key=final_key,
                    size=current.file_size, using_db=connection,
                )
            try:
                try:
                    await storage.promote_presigned_upload(staged_key, final_key, expected_size=actual_size)
                except Exception as exc:
                    logger.warning("预签名确认：暂存对象提升失败 upload_id=%s", current.upload_id, exc_info=True)
                    raise HTTPException(503, "无法安全完成上传，请稍后重试") from exc

                # A successful single-attempt CopyObject has returned. A crash
                # before this marker remains ambiguous and must keep its quota.
                marked = await PresignUploadAttempt.filter(
                    upload_id=current.upload_id, owner=owner, object_key=final_key
                ).update(copy_completed=True)
                if marked != 1:
                    raise RuntimeError("confirmation attempt missing")

                # Commit publication and transfer accounting atomically. If the
                # commit outcome is ambiguous, retain the attempt for cleanup.
                async with in_transaction() as connection:
                    code = await FileUploadService.create_file_record(
                        current.file_name, actual_size, os.path.dirname(final_key),
                        current.expire_value, current.expire_style,
                    )
                    result = await FileCodes.filter(code=code).using_db(connection).get()
                    changed = await PresignUploadSession.filter(
                        id=current.id, mode="confirming", confirm_owner=owner
                    ).using_db(connection).update(
                        mode="complete", confirm_owner=None, result_file_id=result.id
                    )
                    if changed != 1:
                        raise RuntimeError("confirmation claim lost")
                    deleted = await PresignUploadAttempt.filter(
                        upload_id=current.upload_id, owner=owner, object_key=final_key
                    ).using_db(connection).delete()
                    if deleted != 1:
                        raise RuntimeError("confirmation attempt missing")
                    if current.file_size > 0:
                        released = await StorageReservation.filter(
                            token=attempt_token, size=current.file_size
                        ).using_db(connection).delete()
                        if released != 1:
                            raise RuntimeError("confirmation reservation missing")

                await rollback_saved_file(
                    storage, os.path.dirname(staged_key), os.path.basename(staged_key),
                    context="预签名确认：清理暂存对象", upload_id=current.upload_id,
                )
                return code
            finally:
                await PresignUploadSession.filter(
                    id=current.id, mode="confirming", confirm_owner=owner
                ).update(mode="direct", confirm_owner=None)



def response_from_download(download: StoredDownload):
    """Build the starlette Response for a StoredDownload (view-layer duty)."""
    if download.path is not None:
        return FileResponse(
            download.path,
            media_type=download.media_type,
            headers=download.headers,
            filename=download.filename,
        )
    if download.content is not None:
        return Response(
            download.content, media_type=download.media_type, headers=download.headers
        )
    if download.stream_factory is None:
        # 数据契约要求三者至少其一；防御性 500 语义
        raise ValueError("StoredDownload 缺少可用的下载载荷")
    return StreamingResponse(
        download.stream_factory(),
        media_type=download.media_type,
        headers=download.headers,
        background=download.background,
    )
