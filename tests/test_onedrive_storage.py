"""OneDrive: exercise the DriveItem boundary without credentials or a live tenant."""
import hashlib
import io
from pathlib import Path, PurePosixPath
from types import SimpleNamespace
from urllib.parse import unquote

import pytest

from core.errors import StorageError
from core.storage import OneDriveFileStorage, StoredFile
from core.storage.onedrive import _UPLOAD_BLOCK

pytestmark = pytest.mark.asyncio


class GraphError(Exception):
    def __init__(self, code):
        self.code = code
        super().__init__(code)


class Item:
    """Keep folders distinct from files: Graph DELETE of a folder is recursive."""

    def __init__(self, drive, path=""):
        self.drive = drive
        self.path = PurePosixPath(path)

    def execute_query(self):
        return self

    def get_by_path(self, path):
        return Item(self.drive, self.path / unquote(path))

    def get(self):
        key = str(self.path)
        if key not in self.drive.objects:
            raise GraphError("itemNotFound")
        self.is_file = self.drive.objects[key] is not None
        self.is_folder = not self.is_file
        return self

    def create_folder(self, name):
        folder = Item(self.drive, self.path / name)
        self.drive.objects[str(folder.path)] = None
        return folder

    def upload(self, name, content):
        self.drive.objects[str(self.path / unquote(name))] = content
        return self

    def resumable_upload(self, source_path, chunk_size):
        source = Path(source_path)
        assert chunk_size % (320 * 1024) == 0
        self.drive.sessions.append(source)
        with source.open("rb") as stream:
            return self.upload(source.name, b"".join(iter(lambda: stream.read(chunk_size), b"")))

    def create_link(self, *args, **kwargs):
        assert self.is_file
        self.link = SimpleNamespace(webUrl=str(self.path))
        return self

    def get_content(self):
        self.value = self.drive.objects[str(self.path)]
        return self

    def delete_object(self):
        key = str(self.path)
        if self.drive.failure:
            raise self.drive.failure
        if key not in self.drive.objects:
            raise GraphError("itemNotFound")
        for name in list(self.drive.objects):
            if name == key or name.startswith(key + "/"):
                del self.drive.objects[name]
        return self


@pytest.fixture
def drive():
    storage = OneDriveFileStorage.__new__(OneDriveFileStorage)
    storage.proxy = False
    storage._ClientRequestException = GraphError
    storage._convert_link_to_download_link = lambda url: url
    storage.objects = {}
    storage.sessions = []
    storage.failure = None
    storage.root_path = Item(storage)
    return storage


class ShortReads(io.BytesIO):
    def read(self, n=-1):
        assert 0 < n <= 256 * 1024
        return super().read(min(n, 128 * 1024))


@pytest.mark.parametrize("size", [0, 10, _UPLOAD_BLOCK + 12345])
async def test_round_trip_and_delete_exact_file(drive, size):
    file = StoredFile("dir.v1/id", "a.b v2.zip", prefix="a.b v2", suffix=".zip")
    drive.objects["dir.v1/id/a"] = b"unrelated"
    data = b"a" * size
    stream = ShortReads(data)
    await drive.save_file(stream, r"dir.v1\id\a.b v2.zip")
    assert not stream.closed
    path = file.get_file_path()
    assert drive.objects[path] == data
    assert await drive.file_exists(path)
    assert await drive.get_file_url(file) == path
    assert bool(drive.sessions) == (size > _UPLOAD_BLOCK)
    assert all(not tmp.exists() for tmp in drive.sessions)
    await drive.delete_file(file)
    await drive.delete_file(file)
    assert not await drive.file_exists(path)
    assert drive.objects["dir.v1/id/a"] == b"unrelated"


@pytest.mark.parametrize("folder,leaf", [("id.bin", "id.bin"), ("id", "original.name.bin")])
async def test_legacy_lookup_and_delete_only_verified_leaf(drive, folder, leaf):
    file = StoredFile("dir", "id.bin", prefix="original.name", suffix=".bin")
    parent = f"dir/{folder}"
    path = f"{parent}/{leaf}"
    drive.objects.update({parent: None, path: b"legacy", f"{parent}/other": b"keep"})
    assert await drive.get_file_url(file) == path
    await drive.delete_file(file)
    assert drive.objects == {parent: None, f"{parent}/other": b"keep"}
    with pytest.raises(StorageError) as exc:
        await drive.get_file_url(file)
    assert exc.value.status_code == 404


async def test_never_delete_a_folder_or_follow_display_name_path(drive):
    drive.objects.update({"d/id": None, "d/id/keep": b"keep", "d/id/file": None})
    before = drive.objects.copy()
    for name in ("file", "../keep", "file/../keep", r"file\..\keep"):
        await drive.delete_file(StoredFile("d", "id.txt", prefix=name))
    assert drive.objects == before


async def test_merge_keeps_part_extensions_and_uses_upload_session(drive):
    path = "dir/final.v2.bin"
    parts = [b"a" * _UPLOAD_BLOCK, b"tail"]
    records = {}
    for index, data in enumerate(parts):
        records[index] = SimpleNamespace(
            chunk_hash=hashlib.sha256(data).hexdigest(), file_size=sum(map(len, parts)),
            chunk_size=_UPLOAD_BLOCK,
        )
        await drive.save_chunk("id.1", index, data, "ignored", path)
        assert drive.objects[f"dir/chunks/id.1/{index}.part"] == data
    expected = b"".join(parts)
    assert await drive.merge_chunks("id.1", 2, _UPLOAD_BLOCK, path, records) == (
        path, hashlib.sha256(expected).hexdigest()
    )
    assert drive.objects[path] == expected
    assert len(drive.sessions) == 1 and not drive.sessions[0].exists()
    await drive.save_chunk("id", 0, b"other", "ignored", path)
    await drive.clean_chunks("id.1", path)
    await drive.clean_chunks("id.1", path)
    assert "dir/chunks/id.1/0.part" not in drive.objects
    assert drive.objects["dir/chunks/id/0.part"] == b"other"
    assert drive.objects[path] == expected


async def test_merge_bad_hash_never_publishes(drive):
    await drive.save_chunk("up", 0, b"bad", "ignored", "dir/out.bin")
    records = {0: SimpleNamespace(chunk_hash="f" * 64)}
    with pytest.raises(ValueError, match="哈希不匹配"):
        await drive.merge_chunks("up", 1, 3, "dir/out.bin", records)
    assert "dir/out.bin" not in drive.objects


async def test_cleanup_propagates_failure_except_not_found(drive):
    drive.failure = GraphError("accessDenied")
    with pytest.raises(GraphError):
        await drive.clean_chunks("id", "dir/f.bin")
    drive.failure = GraphError(404)
    await drive.clean_chunks("id", "dir/f.bin")
    with pytest.raises(ValueError):
        await drive.clean_chunks("../id", "dir/f.bin")


async def test_no_resumable_upload_rejects_large_stream(drive, monkeypatch):
    monkeypatch.delattr(Item, "resumable_upload")
    with pytest.raises(StorageError) as exc:
        await drive.save_file(ShortReads(b"a" * (_UPLOAD_BLOCK + 1)), "dir/out.bin")
    assert exc.value.status_code == 413
    assert "dir/out.bin" not in drive.objects
