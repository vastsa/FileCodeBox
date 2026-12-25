"""OpenDAL streaming, bounded legacy I/O, and retriable cleanup."""
import hashlib
import io
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from core.errors import StorageError
from core.storage import OpenDALFileStorage, StoredFile
from core.storage.opendal import _BLOCK_SIZE, _SINGLE_IO_LIMIT

pytestmark = pytest.mark.asyncio


def _storage(operator):
    storage = OpenDALFileStorage.__new__(OpenDALFileStorage)
    storage.operator = operator
    return storage


class ShortReads(io.BytesIO):
    def read(self, n=-1):
        assert 0 < n <= _BLOCK_SIZE
        return super().read(min(n, 65536))


async def test_streaming_save_and_merge_do_not_write_whole_files():
    parts = [b"a" * (_BLOCK_SIZE * 2), b"tail"]
    content = b"".join(parts)
    records = {
        i: SimpleNamespace(
            file_size=len(content), chunk_size=len(parts[0]),
            chunk_hash=hashlib.sha256(part).hexdigest(),
        ) for i, part in enumerate(parts)
    }
    writer = AsyncMock()
    writer.write.side_effect = len
    writer.__aenter__.return_value = writer
    op = SimpleNamespace(open=AsyncMock(return_value=writer), read=AsyncMock(side_effect=parts))
    storage = _storage(op)
    stream = ShortReads(content)
    await storage.save_file(stream, "dir/file.bin")
    assert not stream.closed
    assert await storage.merge_chunks("up", 2, len(parts[0]), "dir/out.bin", records) == (
        "dir/out.bin", hashlib.sha256(content).hexdigest()
    )
    writes = [call.args[0] for call in writer.write.await_args_list]
    assert max(map(len, writes)) <= _BLOCK_SIZE
    assert b"".join(writes) == content * 2
    assert writer.__aexit__.await_count == 2
    assert [call.args for call in op.open.await_args_list] == [
        ("dir/file.bin", "wb"), ("dir/out.bin", "wb")
    ]


async def test_bad_chunk_does_not_publish():
    op = SimpleNamespace(open=AsyncMock(), read=AsyncMock(return_value=b"corrupt"))
    with pytest.raises(ValueError, match="哈希不匹配"):
        await _storage(op).merge_chunks(
            "up", 1, 7, "dir/out.bin", {0: SimpleNamespace(chunk_hash="0" * 64)}
        )
    op.open.assert_not_called()


async def test_legacy_single_write_has_a_limit_and_handles_short_reads():
    op = SimpleNamespace(write=AsyncMock())
    storage = _storage(op)
    with pytest.raises(StorageError) as exc:
        await storage.save_file(ShortReads(b"x" * (_SINGLE_IO_LIMIT + 1)), "big.bin")
    assert exc.value.status_code == 413
    op.write.assert_not_called()
    payload = b"a" * (2 * _BLOCK_SIZE)
    await storage.save_file(ShortReads(payload), "small.bin")
    op.write.assert_awaited_once_with("small.bin", payload)


@pytest.mark.parametrize("size", [None, _SINGLE_IO_LIMIT + 1])
async def test_unknown_or_oversized_download_never_uses_legacy_read(size):
    op = SimpleNamespace(
        stat=AsyncMock(return_value=SimpleNamespace(content_length=size)), read=AsyncMock()
    )
    with pytest.raises(StorageError) as exc:
        await _storage(op).get_file_response(StoredFile("dir", "f.bin"))
    assert exc.value.status_code == 503
    op.read.assert_not_called()


async def test_cleanup_propagates_failures_except_missing_directory():
    op = SimpleNamespace(remove_all=AsyncMock(side_effect=[PermissionError(), FileNotFoundError()]))
    storage = _storage(op)
    with pytest.raises(PermissionError):
        await storage.clean_chunks("up", "dir/f.bin")
    await storage.clean_chunks("up", "dir/f.bin")
    op.remove_all.assert_awaited_with("dir/chunks/up/")
    with pytest.raises(ValueError):
        await storage.clean_chunks("../other", "dir/f.bin")
    assert op.remove_all.await_count == 2


async def test_real_sdk_fs_roundtrip_and_cleanup(tmp_path, monkeypatch):
    pytest.importorskip("opendal")
    from core.settings import settings

    monkeypatch.setattr(settings, "user_config", {
        "opendal_scheme": "fs", "opendal_fs_root": str(tmp_path.resolve()),
    })
    storage = OpenDALFileStorage()
    file = StoredFile("dir", "f.bin")
    path = file.get_file_path()
    payload = b"a" * (_SINGLE_IO_LIMIT + 1)
    await storage.save_file(ShortReads(payload), path)
    download = await storage.get_file_response(file)
    assert download.headers["Content-Length"] == str(len(payload))
    blocks = [block async for block in download.stream_factory()]
    assert max(map(len, blocks)) <= _BLOCK_SIZE
    assert b"".join(blocks) == payload
    for uid in ("up", "up-other"):
        await storage.save_chunk(uid, 0, b"part", "ignored", path)
    await storage.clean_chunks("up", path)
    await storage.clean_chunks("up", path)
    assert not await storage.file_exists("dir/chunks/up/0.part")
    assert await storage.file_exists("dir/chunks/up-other/0.part")
    await storage.delete_file(file)
    with pytest.raises(StorageError) as exc:
        await storage.get_file_response(file)
    assert exc.value.status_code == 404
