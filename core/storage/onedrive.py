import asyncio
import datetime
import hashlib
import re
import tempfile
from pathlib import Path, PurePosixPath
from typing import BinaryIO, Iterator, Optional
from urllib.parse import quote

import aiohttp
from starlette.background import BackgroundTask

from core.errors import StorageError
from core.settings import settings
from core.utils import get_file_url
from core.storage._base import (
    FileStorageInterface,
    StoredDownload,
    StoredFile,
    build_attachment_headers,
)


# Graph 上传会话的块大小必须是 320 KiB 的倍数。
_UPLOAD_BLOCK = 5 * 1024 * 1024


class OneDriveFileStorage(FileStorageInterface):
    def __init__(self):
        try:
            import msal
            from office365.graph_client import GraphClient
            from office365.runtime.client_request_exception import (
                ClientRequestException,
            )
        except ImportError:
            raise ImportError("请先安装`msal`和`Office365-REST-Python-Client`")
        self.msal = msal
        self.domain = settings.onedrive_domain
        self.client_id = settings.onedrive_client_id
        self.username = settings.onedrive_username
        self.password = settings.onedrive_password
        self.proxy = settings.onedrive_proxy
        self._ClientRequestException = ClientRequestException

        try:
            client = GraphClient(self.acquire_token_pwd)
            self.root_path = (
                client.me.drive.root.get_by_path(settings.onedrive_root_path)
                .get()
                .execute_query()
            )
        except ClientRequestException as e:
            if e.code == "itemNotFound":
                client.me.drive.root.create_folder(settings.onedrive_root_path)
                self.root_path = (
                    client.me.drive.root.get_by_path(
                        settings.onedrive_root_path)
                    .get()
                    .execute_query()
                )
            else:
                raise e
        except Exception as e:
            raise Exception("OneDrive验证失败，请检查配置是否正确\n" + str(e))

    def acquire_token_pwd(self):
        authority_url = f"https://login.microsoftonline.com/{self.domain}"
        app = self.msal.PublicClientApplication(
            authority=authority_url, client_id=self.client_id
        )
        result = app.acquire_token_by_username_password(
            username=self.username,
            password=self.password,
            scopes=["https://graph.microsoft.com/.default"],
        )
        return result

    @staticmethod
    def _get_path_str(path) -> str:
        normalized = str(path).replace("\\", "/").lstrip("/")
        parts = normalized.split("/")
        if parts[-1] in ("", ".") or ".." in parts or ":" in parts[-1]:
            raise ValueError("无效的 OneDrive 路径")
        return str(PurePosixPath(normalized))

    @staticmethod
    def _is_missing(exc) -> bool:
        return str(getattr(exc, "code", "")).lower() in {"itemnotfound", "404"} or (
            getattr(getattr(exc, "response", None), "status_code", None) == 404
        )

    def _ensure_folder(self, parent: PurePosixPath):
        folder = self.root_path
        for part in parent.parts:
            try:
                folder = folder.get_by_path(quote(part)).get().execute_query()
            except self._ClientRequestException as e:
                if not self._is_missing(e):
                    raise
                folder = folder.create_folder(part).execute_query()
        return folder

    def _upload_blocks(self, path: PurePosixPath, blocks: Iterator[bytes]):
        folder = self._ensure_folder(path.parent)
        # 小文件走原来的简单上传；大文件只暂存一次，SDK 以本地 basename 为远程文件名。
        data = bytearray()
        for block in blocks:
            if len(data) + len(block) <= _UPLOAD_BLOCK:
                data.extend(block)
                continue
            if not callable(getattr(folder, "resumable_upload", None)):
                raise StorageError(413, "OneDrive SDK 不支持分块上传，文件不能超过 5 MiB")
            with tempfile.TemporaryDirectory() as tmp:
                source = Path(tmp) / path.name
                with source.open("wb") as f:
                    f.write(data)
                    f.write(block)
                    data.clear()
                    del block
                    f.writelines(blocks)
                folder.resumable_upload(str(source), chunk_size=_UPLOAD_BLOCK).execute_query()
            return
        folder.upload(quote(path.name), bytes(data)).execute_query()

    async def save_file(
        self, stream: BinaryIO, save_path: str, content_type: Optional[str] = None
    ):
        # 业务层生成的 save_path 已清理过；不能只在写入时再次改名。
        path = PurePosixPath(self._get_path_str(save_path))
        blocks = iter(lambda: stream.read(256 * 1024), b"")
        await asyncio.to_thread(self._upload_blocks, path, blocks)

    def _lookup(self, path: PurePosixPath):
        try:
            return self.root_path.get_by_path(quote(str(path))).get().execute_query()
        except self._ClientRequestException as e:
            if not self._is_missing(e):
                raise
            return None

    def _find_file(self, save_path: str, name: str = ""):
        path = PurePosixPath(self._get_path_str(save_path))
        item = self._lookup(path)
        if item is not None and not item.is_folder:
            return item if item.is_file else None

        # 两种真实旧布局：get_by_path(name).upload(name, ...) 重复了一层；
        # 更早的版本以首个点前的 UUID 为目录，原始文件名为叶子。
        # 只查找明确的文件，绝不返回截断路径或目录用于创建链接/递归删除。
        stem = path.name.partition(".")[0]
        if item is not None and stem != path.name:
            legacy = path / path.name
        elif stem and name not in (".", "..") and not re.search(r"[/\\]", name):
            legacy = path.parent / stem / (name or path.name)
        else:
            return None
        item = self._lookup(legacy)
        return item if item is not None and item.is_file and not item.is_folder else None

    def _delete(self, save_path: str, name: str = ""):
        item = self._find_file(save_path, name)
        if item is not None:
            self._delete_item(item)

    def _delete_item(self, item):
        try:
            item.delete_object().execute_query()
        except self._ClientRequestException as e:
            if not self._is_missing(e):
                raise

    async def delete_file(self, file_code: StoredFile):
        await asyncio.to_thread(
            self._delete, file_code.get_file_path(), file_code.prefix + file_code.suffix
        )

    def _convert_link_to_download_link(self, link):
        p1 = re.search(r"https://(.+)\.sharepoint\.com", link).group(1)
        p2 = re.search(r"personal/(.+)/", link).group(1)
        p3 = re.search(rf"{p2}/(.+)", link).group(1)
        return f"https://{p1}.sharepoint.com/personal/{p2}/_layouts/52/download.aspx?share={p3}"

    def _get_file_url(self, save_path, name):
        remote_file = self._find_file(save_path, name)
        if remote_file is None:
            raise StorageError(404, "文件已过期删除")
        expiration_datetime = datetime.datetime.now(
            tz=datetime.timezone.utc
        ) + datetime.timedelta(hours=1)
        expiration_datetime = expiration_datetime.strftime(
            "%Y-%m-%dT%H:%M:%SZ")
        permission = remote_file.create_link(
            "view", "anonymous", expiration_datetime=expiration_datetime
        ).execute_query()
        return self._convert_link_to_download_link(permission.link.webUrl)

    async def get_file_response(self, file_code: StoredFile):
        try:
            filename = file_code.prefix + file_code.suffix
            try:
                link = await asyncio.to_thread(
                    self._get_file_url, file_code.get_file_path(), filename
                )
            except self._ClientRequestException as e:
                # 对象不存在时前置 404（与 local/S3/WebDAV 语义对齐），
                # 不再落入外层兜底的 503
                if self._is_missing(e):
                    raise StorageError(
                        status_code=404, detail="文件已过期删除"
                    ) from e
                raise

            content_length = None  # 初始化为 None，表示未知大小

            # 创建ClientSession并复用
            session = aiohttp.ClientSession()
            
            # 尝试发送HEAD请求获取Content-Length
            try:
                async with session.head(link) as resp:
                    if resp.status == 200 and 'Content-Length' in resp.headers:
                        content_length = int(resp.headers['Content-Length'])
            except Exception:
                # 如果HEAD请求失败，则不提供 Content-Length
                pass
            
            async def stream_generator():
                try:
                    async with session.get(link) as resp:
                        if resp.status != 200:
                            raise StorageError(
                                status_code=resp.status,
                                detail=f"从OneDrive获取文件失败: {resp.status}"
                            )
                        chunk_size = 65536
                        while True:
                            chunk = await resp.content.read(chunk_size)
                            if not chunk:
                                break
                            yield chunk
                finally:
                    await session.close()
            
            headers = build_attachment_headers(filename, content_length)
            return StoredDownload(
                filename=filename,
                headers=headers,
                stream_factory=stream_generator,
                # 兜底关闭会话：客户端中断时与 generator finally 双保险
                background=BackgroundTask(session.close),
            )
        except StorageError:
            raise
        except Exception:
            raise StorageError(status_code=503, detail="服务代理下载异常，请稍后再试")

    async def get_file_url(self, file_code: StoredFile):
        if self.proxy:
            return await get_file_url(file_code.code)
        else:
            return await asyncio.to_thread(
                self._get_file_url,
                file_code.get_file_path(),
                f"{file_code.prefix}{file_code.suffix}",
            )

    def _chunk_dir(self, upload_id: str, save_path: str) -> PurePosixPath:
        if not re.fullmatch(r"[A-Za-z0-9_-][A-Za-z0-9_.-]*", upload_id):
            raise ValueError("无效的 upload_id")
        return PurePosixPath(self._get_path_str(save_path)).parent / "chunks" / upload_id

    def _save_chunk(self, path: PurePosixPath, chunk_data: bytes):
        folder = self._ensure_folder(path.parent)
        folder.upload(path.name, chunk_data).execute_query()

    async def save_chunk(self, upload_id: str, chunk_index: int, chunk_data: bytes, chunk_hash: str, save_path: str):
        path = self._chunk_dir(upload_id, save_path) / f"{chunk_index}.part"
        await asyncio.to_thread(self._save_chunk, path, chunk_data)

    def _read_chunk(self, chunk_path: str) -> bytes:
        # 分片没有旧布局，精确读取 .part，不允许回退到其他文件。
        item = self.root_path.get_by_path(quote(self._get_path_str(chunk_path))).get().execute_query()
        return item.get_content().execute_query().value

    async def merge_chunks(self, upload_id: str, total_chunks: int, chunk_size: int, save_path: str, chunk_records: dict) -> tuple[str, str]:
        file_sha256 = hashlib.sha256()
        chunk_dir = self._chunk_dir(upload_id, save_path)

        def verified_chunks():
            for i in range(total_chunks):
                chunk_record = self._get_chunk_record(chunk_records, i)
                try:
                    chunk_data = self._read_chunk(f"{chunk_dir}/{i}.part")
                except Exception as e:
                    raise ValueError(f"分片{i}文件不存在: {e}") from e
                self._verify_and_hash_chunk(i, chunk_record, chunk_data, file_sha256)
                yield chunk_data
                del chunk_data

        path = PurePosixPath(self._get_path_str(save_path))
        await asyncio.to_thread(self._upload_blocks, path, verified_chunks())
        return save_path, file_sha256.hexdigest()

    def _delete_chunk_dir(self, chunk_dir: str):
        self._delete_item(self.root_path.get_by_path(quote(chunk_dir)))

    async def clean_chunks(self, upload_id: str, save_path: str):
        chunk_dir = self._chunk_dir(upload_id, save_path)
        await asyncio.to_thread(self._delete_chunk_dir, str(chunk_dir))

    async def file_exists(self, save_path: str) -> bool:
        return await asyncio.to_thread(self._find_file, save_path) is not None
