"""Same-host, nonblocking locks for direct-upload session operations.

All workers must share data_root and its filesystem locking semantics. Lock
files are striped to bound their number and must never be removed or replaced.
"""
import hashlib
import os
from contextlib import contextmanager

from core.settings import data_root


@contextmanager
def presign_session_lock(upload_id: str):
    lock_dir = data_root / "presign-locks"
    lock_dir.mkdir(parents=True, exist_ok=True)
    stripe = hashlib.sha256(upload_id.encode("utf-8")).hexdigest()[:2]
    fd = os.open(lock_dir / f"{stripe}.lock", os.O_CREAT | os.O_RDWR, 0o600)
    acquired = False
    try:
        if os.name == "nt":
            import msvcrt
            if os.fstat(fd).st_size == 0:
                os.write(fd, b"0")
            os.lseek(fd, 0, os.SEEK_SET)
            try:
                msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)  # type: ignore[attr-defined]
                acquired = True
            except OSError as exc:
                if exc.errno not in (13, 11, 36):
                    raise
        else:
            import fcntl
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                acquired = True
            except BlockingIOError:
                pass
        yield acquired
    finally:
        try:
            if acquired:
                if os.name == "nt":
                    os.lseek(fd, 0, os.SEEK_SET)
                    msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)  # type: ignore[attr-defined]
                else:
                    fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)
