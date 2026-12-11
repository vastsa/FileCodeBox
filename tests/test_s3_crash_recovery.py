"""Crash recovery using a shared SQLite file, separate processes and Moto."""
import asyncio
import copy
import hashlib
import os
import subprocess
import sys
import uuid
from datetime import datetime, timedelta, timezone

import pytest
import pytest_asyncio
from fastapi import HTTPException
from tortoise import Tortoise

from apps.base.models import FileCodes, PresignUploadAttempt, PresignUploadSession
from apps.base.presign_lock import presign_session_lock
from apps.base.quota import get_storage_usage, reserve_storage
from apps.base.services import FileUploadService
from core.settings import data_root, settings
from core.storage.s3 import S3FileStorage
from core.utils import get_now
from tests.helpers import MEMORY_DB_CONFIG, close_db
from tests.test_s3_storage_moto import s3_storage as s3_storage


WORKER = r'''
import asyncio, copy, sys
from tortoise import Tortoise
from tests.helpers import MEMORY_DB_CONFIG
from tests.test_s3_storage_moto import S3_SETTINGS
from core.settings import settings
from core.storage.s3 import S3FileStorage
from apps.base.models import PresignUploadSession
from apps.base.services import FileUploadService
import apps.base.services as services

async def freeze():
    print("CRASH_READY", flush=True)
    await asyncio.Event().wait()

async def main():
    db_path, endpoint, upload_id, phase = sys.argv[1:]
    settings.user_config = {**S3_SETTINGS, "s3_endpoint_url": endpoint}
    if phase == "after_copy_quota":
        settings.user_config = {**settings.user_config, "storage_limit": 14}
        phase = "after_copy"
    config = copy.deepcopy(MEMORY_DB_CONFIG)
    config["connections"]["default"]["credentials"]["file_path"] = db_path
    await Tortoise.init(config=config)
    original_copy = S3FileStorage.promote_presigned_upload
    original_create = FileUploadService.create_file_record
    original_rollback = services.rollback_saved_file
    async def copy_with_pause(self, *args, **kwargs):
        if phase == "before_copy":
            await freeze()
        result = await original_copy(self, *args, **kwargs)
        if phase == "after_copy":
            await freeze()
        return result
    async def create_with_pause(*args, **kwargs):
        result = await original_create(*args, **kwargs)
        if phase == "before_commit":
            await freeze()
        return result
    async def rollback_with_pause(*args, **kwargs):
        if phase == "after_commit":
            await freeze()
        return await original_rollback(*args, **kwargs)
    S3FileStorage.promote_presigned_upload = copy_with_pause
    FileUploadService.create_file_record = staticmethod(create_with_pause)
    services.rollback_saved_file = rollback_with_pause
    session = await PresignUploadSession.get(upload_id=upload_id)
    await FileUploadService.confirm_direct_upload(session)

asyncio.run(main())
'''


@pytest_asyncio.fixture
async def file_db(tmp_path):
    if Tortoise._inited:
        await Tortoise.close_connections()
    db_path = tmp_path / "shared.sqlite3"
    config = copy.deepcopy(MEMORY_DB_CONFIG)
    config["connections"]["default"]["credentials"]["file_path"] = str(db_path)
    await Tortoise.init(config=config)
    await Tortoise.generate_schemas()
    try:
        yield db_path
    finally:
        await close_db()
        # Tortoise keeps connection configuration process-wide. Do not leave
        # later fixtures pointing at this persistent test database.
        await Tortoise.init(config=copy.deepcopy(MEMORY_DB_CONFIG))
        await close_db()


async def _assert_killed_worker_recovers(file_db, s3_storage, monkeypatch, phase):
    from apps.base import tasks

    upload_id = uuid.uuid4().hex
    if phase == "after_copy_quota":
        settings.user_config = {**settings.user_config, "storage_limit": 14}
    namespace = FileUploadService.presign_namespace()
    staged_key = FileUploadService.presign_staging_path(upload_id, namespace)
    session = await PresignUploadSession.create(
        upload_id=upload_id, file_name="payload.bin", file_size=7,
        save_path=f"share/data/{upload_id}/payload.bin", mode="direct",
        expires_at=await get_now() + timedelta(minutes=15),
        presign_namespace=namespace, staging_key=staged_key,
    )
    async with s3_storage._client() as s3:
        await s3.put_object(Bucket=s3_storage.bucket_name, Key=staged_key, Body=b"payload")
    proc = await asyncio.create_subprocess_exec(
        sys.executable, "-u", "-c", WORKER, str(file_db), s3_storage.endpoint_url,
        upload_id, phase, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
    )
    try:
        line = await asyncio.wait_for(proc.stdout.readline(), timeout=20)
        if line.strip() != b"CRASH_READY":
            stderr = await proc.stderr.read()
            pytest.fail(f"worker did not reach crash point: {line!r} {stderr.decode()}")
        # Even if the process is paused, a second worker cannot steal its lock.
        with presign_session_lock(upload_id) as acquired:
            assert not acquired
        with pytest.raises(HTTPException) as busy:
            await FileUploadService.confirm_direct_upload(session)
        assert busy.value.status_code == 409
        stripe = hashlib.sha256(upload_id.encode()).hexdigest()[:2]
        lock_path = data_root / "presign-locks" / f"{stripe}.lock"
        lock_inode = lock_path.stat().st_ino
    finally:
        if proc.returncode is None:
            proc.kill()
        await proc.wait()
    crashed = await PresignUploadSession.get(upload_id=upload_id)
    old_owner = crashed.confirm_owner
    assert crashed.mode == ("complete" if phase == "after_commit" else "confirming")
    assert await FileCodes.all().count() == (1 if phase == "after_commit" else 0)
    if phase == "after_copy_quota":
        assert (await get_storage_usage())["reserved"] == 7
        with pytest.raises(HTTPException) as blocked:
            await reserve_storage("other-upload", 8, 900)
        assert blocked.value.status_code == 507
    code = await FileUploadService.confirm_direct_upload(crashed)
    assert lock_path.stat().st_ino == lock_inode
    assert await FileUploadService.confirm_direct_upload(crashed) == code
    records = await FileCodes.all()
    assert len(records) == 1 and records[0].code == code
    final_key = await records[0].get_file_path()

    if old_owner:
        old_key = FileUploadService.presign_attempt_path(upload_id, old_owner, "payload.bin")
        assert old_key != final_key
        if phase != "before_commit":
            # Simulate an ambiguous request finishing after recovery.
            async with s3_storage._client() as s3:
                await s3.put_object(Bucket=s3_storage.bucket_name, Key=old_key, Body=b"oldcopy")
        await PresignUploadAttempt.filter(owner=old_owner).update(created_at=await get_now() - timedelta(days=2))
        original_list = S3FileStorage.list_stale_presign_attempts_page

        async def include_recent(self, before, continuation=None, *, namespace):
            return await original_list(self, datetime.now(timezone.utc) + timedelta(minutes=1), continuation, namespace=namespace)

        async def no_refresh():
            pass

        monkeypatch.setattr(tasks, "refresh_settings", no_refresh)
        monkeypatch.setattr(S3FileStorage, "list_stale_presign_attempts_page", include_recent)
        await tasks.clean_expired_presign_sessions_once()
        if phase == "before_commit":
            # The successful response was recorded before the database transaction.
            assert not await s3_storage.file_exists(old_key)
            assert not await PresignUploadAttempt.filter(owner=old_owner).exists()
        else:
            # An ambiguous copy may arrive later: keep its row and quota.
            assert await s3_storage.file_exists(old_key)
            assert await PresignUploadAttempt.filter(owner=old_owner, copy_completed=False).exists()
        assert lock_path.stat().st_ino == lock_inode
        if phase == "after_copy_quota":
            assert (await get_storage_usage())["reserved"] == 7

    async with s3_storage._client() as s3:
        obj = await s3.get_object(Bucket=s3_storage.bucket_name, Key=final_key)
        assert await obj["Body"].read() == b"payload"
    assert await FileCodes.all().count() == 1
    assert len(list((data_root / "presign-locks").glob("*.lock"))) <= 256


if os.environ.get("FCB_CRASH_TEST_INNER") == "1":
    @pytest.mark.parametrize(
        "phase", ["before_copy", "after_copy", "before_commit", "after_commit", "after_copy_quota"]
    )
    async def test_killed_worker_recovery(file_db, s3_storage, monkeypatch, phase):
        await _assert_killed_worker_recovers(file_db, s3_storage, monkeypatch, phase)
else:
    @pytest.mark.skipif(os.name == "nt", reason="requires POSIX process kill and flock")
    def test_killed_workers_recover_in_isolated_test_process():
        # Tortoise has process-global connection configuration. Isolating this
        # suite keeps its file-backed DB from leaking into unrelated fixtures.
        env = {**os.environ, "FCB_CRASH_TEST_INNER": "1"}
        result = subprocess.run(
            [sys.executable, "-m", "pytest", "-q", __file__],
            env=env, capture_output=True, text=True, timeout=120,
        )
        assert result.returncode == 0, result.stdout + result.stderr
