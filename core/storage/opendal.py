import asyncio
import hashlib
import re
import tempfile
from pathlib import PurePosixPath
from typing import BinaryIO, Optional

from core.errors import StorageError
from core.logger import logger
from core.settings import settings
from core.utils import get_file_url
from core.storage._base import (
    FileStorageInterface,
    StoredDownload,
    StoredFile,
    build_attachment_headers,
)


_BLOCK_SIZE = 256 * 1024
# 不支持分次写入的服务可能在 SDK 内聚合全部数据，限制单次操作的大小。
_SINGLE_IO_LIMIT = 8 * 1024 * 1024


class OpenDALFileStorage(FileStorageInterface):
    _not_found = (FileNotFoundError,)
    _unsupported = (NotImplementedError,)

    def __init__(self):
        try:
            import opendal
        except ImportError:
            raise ImportError('请先安装 `opendal`, 例如: "pip install opendal"')
        self.service = settings.opendal_scheme
        service_settings = {}
        for key, value in settings.items():
            if key.startswith("opendal_" + self.service):
                setting_name = key.split("_", 2)[2]
                service_settings[setting_name] = value
        self.operator = opendal.AsyncOperator(
            settings.opendal_scheme, **service_settings
        )
        if hasattr(opendal, "exceptions"):
            self._not_found += (opendal.exceptions.NotFound,)
            self._unsupported += (opendal.exceptions.Unsupported,)

    async def save_file(
        self, stream: BinaryIO, save_path: str, content_type: Optional[str] = None
    ):
        # AsyncOperator.open 返回可等待的 AsyncFile，退出上下文时提交写入。
        op = self.operator
        if hasattr(op, "open") and (
            not hasattr(op, "capability") or op.capability().write_can_multi
        ):
            async with await op.open(save_path, "wb") as writer:
                while block := await asyncio.to_thread(stream.read, _BLOCK_SIZE):
                    written = await writer.write(block)
                    if written != len(block):
                        raise StorageError(503, "OpenDAL 未完整写入数据块")
            return

        # 旧 SDK / 仅支持单次写入的服务。不能依赖输入流可 seek 或一次读满。
        data = bytearray()
        while block := await asyncio.to_thread(stream.read, _BLOCK_SIZE):
            if len(data) + len(block) > _SINGLE_IO_LIMIT:
                raise StorageError(413, "OpenDAL 不支持分次写入，文件不能超过 8 MiB")
            data.extend(block)
        await op.write(save_path, bytes(data))

    async def delete_file(self, file_code: StoredFile):
        await self.operator.delete(file_code.get_file_path())

    async def get_file_url(self, file_code: StoredFile):
        return await get_file_url(file_code.code)

    async def get_file_response(self, file_code: StoredFile):
        filename = file_code.prefix + file_code.suffix
        path = file_code.get_file_path()
        op = self.operator
        try:
            # open("rb") 可延迟到首次读取才发现文件不存在，先 stat 以返回正确的 404。
            try:
                stat = await op.stat(path) if hasattr(op, "stat") else None
                size = getattr(stat, "content_length", None)
                if size is None:
                    size = getattr(stat, "size", None)
            except self._unsupported:
                size = None

            headers = build_attachment_headers(filename, size)
            if hasattr(op, "open"):
                async def stream_generator():
                    async with await op.open(path, "rb") as reader:
                        while block := await reader.read(_BLOCK_SIZE):
                            yield block
            elif hasattr(op, "reader"):
                # 保留已接入的旧 reader 接口。
                reader = await op.reader(path)

                async def stream_generator():
                    while block := await reader.read(_BLOCK_SIZE):
                        yield block
            else:
                if size is None or not 0 <= size <= _SINGLE_IO_LIMIT:
                    raise StorageError(503, "OpenDAL 无法安全读取，请升级到支持流式读取的版本")
                content = await op.read(path)
                return StoredDownload(filename=filename, headers=headers, content=content)

            return StoredDownload(
                filename=filename, headers=headers, stream_factory=stream_generator
            )
        except self._not_found as e:
            raise StorageError(404, "文件已过期删除") from e
        except StorageError:
            raise
        except Exception as e:
            logger.info(e)
            raise StorageError(503, "OpenDAL 下载失败") from e

    @staticmethod
    def _chunk_dir(upload_id: str, save_path: str) -> str:
        path = PurePosixPath(str(save_path).replace("\\", "/"))
        if ".." in path.parts or not re.fullmatch(r"[A-Za-z0-9_-][A-Za-z0-9_.-]*", upload_id):
            raise ValueError("无效的分片路径")
        return str(path.parent / "chunks" / upload_id)

    async def save_chunk(self, upload_id: str, chunk_index: int, chunk_data: bytes, chunk_hash: str, save_path: str):
        chunk_path = f"{self._chunk_dir(upload_id, save_path)}/{chunk_index}.part"
        await self.operator.write(chunk_path, chunk_data)

    async def merge_chunks(self, upload_id: str, total_chunks: int, chunk_size: int, save_path: str, chunk_records: dict) -> tuple[str, str]:
        file_sha256 = hashlib.sha256()
        chunk_dir = self._chunk_dir(upload_id, save_path)
        # 分片全部校验通过后才创建最终对象，避免提交错误或不完整的文件。
        with tempfile.TemporaryFile() as merged:
            for i in range(total_chunks):
                chunk_record = self._get_chunk_record(chunk_records, i)
                try:
                    chunk_data = await self.operator.read(f"{chunk_dir}/{i}.part")
                except Exception as e:
                    raise ValueError(f"分片{i}文件不存在: {e}") from e

                self._verify_and_hash_chunk(i, chunk_record, chunk_data, file_sha256)
                await asyncio.to_thread(merged.write, chunk_data)
                del chunk_data

            await asyncio.to_thread(merged.seek, 0)
            await self.save_file(merged, save_path)
        return save_path, file_sha256.hexdigest()

    async def clean_chunks(self, upload_id: str, save_path: str):
        chunk_dir = self._chunk_dir(upload_id, save_path)
        try:
            # 目录分隔符避免前缀匹配到其他上传会话。
            await self.operator.remove_all(chunk_dir + "/")
        except self._not_found:
            pass

    async def file_exists(self, save_path: str) -> bool:
        try:
            await self.operator.stat(save_path)
            return True
        except Exception:
            return False
