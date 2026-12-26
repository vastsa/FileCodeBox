"""Zero-dependency async streaming ZIP generator (ZIP_STORED + data descriptors).

Security guarantees:
- Every archive entry name is sanitized against Zip Slip (no absolute paths,
  drive letters, backslashes, control chars, or ``..`` traversal segments).
- Duplicate entry names are deterministically deduplicated while preserving
  extensions (e.g. ``photo.jpg``, ``photo (1).jpg``).
- Files are streamed in 64 KiB chunks with incremental CRC32 calculation so
  large parcels never load full contents into memory.
"""
from __future__ import annotations

import asyncio
import os
import re
import struct
import zlib
from collections.abc import AsyncIterator, Iterable
from dataclasses import dataclass
from datetime import datetime

from core.storage import StoredDownload

_CHUNK_SIZE = 64 * 1024
_FLAG_DATA_DESCRIPTOR = 0x0008
_FLAG_UTF8 = 0x0800
_ZIP_METHOD_STORED = 0
_UINT32_MAX = 0xFFFFFFFF
_UINT16_MAX = 0xFFFF

_CTRL_RE = re.compile(r"[\x00-\x1f\x7f]")
_DRIVE_RE = re.compile(r"^[A-Za-z]:")


@dataclass
class ZipEntry:
    arcname: str
    download: StoredDownload | None = None
    text_bytes: bytes | None = None


def sanitize_zip_arcname(raw_name: str, fallback: str = "file") -> str:
    """Sanitize a filename for safe inclusion inside a ZIP archive (anti Zip Slip)."""
    cleaned = _CTRL_RE.sub("", str(raw_name or "")).replace("\\", "/")
    cleaned = _DRIVE_RE.sub("", cleaned)
    parts: list[str] = []
    for part in cleaned.split("/"):
        seg = part.strip()
        if not seg or seg in {".", ".."}:
            continue
        parts.append(seg)
    result = "/".join(parts)
    if not result:
        return fallback
    # Keep total UTF-8 length reasonably bounded for cross-platform unzippers.
    encoded = result.encode("utf-8")
    if len(encoded) > 220:
        stem, ext = os.path.splitext(parts[-1])
        ext_b = ext.encode("utf-8")[:32]
        budget = max(16, 220 - len(ext_b))
        stem_b = stem.encode("utf-8")[:budget].decode("utf-8", errors="ignore")
        result = f"{stem_b or fallback}{ext_b.decode('utf-8', errors='ignore')}"
    return result


def deduplicate_arcname(name: str, used: set[str]) -> str:
    """Return a unique archive path within ``used`` and record it."""
    if name not in used:
        used.add(name)
        return name
    stem, ext = os.path.splitext(name)
    idx = 1
    while True:
        candidate = f"{stem} ({idx}){ext}"
        if candidate not in used:
            used.add(candidate)
            return candidate
        idx += 1


def _dos_datetime(dt: datetime | None = None) -> tuple[int, int]:
    now = dt or datetime.now()
    year = max(1980, min(2107, now.year))
    dos_time = (now.hour << 11) | (now.minute << 5) | (now.second // 2)
    dos_date = ((year - 1980) << 9) | (now.month << 5) | now.day
    return dos_time, dos_date


async def _iter_entry_chunks(entry: ZipEntry) -> AsyncIterator[bytes]:
    if entry.text_bytes is not None:
        if entry.text_bytes:
            yield entry.text_bytes
        return

    dl = entry.download
    if dl is None:
        return

    if dl.content is not None:
        view = memoryview(dl.content)
        for offset in range(0, len(view), _CHUNK_SIZE):
            yield bytes(view[offset : offset + _CHUNK_SIZE])
        return

    if dl.path is not None:
        file_obj = await asyncio.to_thread(open, dl.path, "rb")
        try:
            while True:
                chunk = await asyncio.to_thread(file_obj.read, _CHUNK_SIZE)
                if not chunk:
                    break
                yield chunk
        finally:
            await asyncio.to_thread(file_obj.close)
        return

    if dl.stream_factory is not None:
        stream = dl.stream_factory()
        try:
            async for chunk in stream:
                if chunk:
                    yield chunk if isinstance(chunk, bytes) else bytes(chunk)
        finally:
            if dl.background is not None:
                await dl.background()


async def stream_zip_entries(entries: Iterable[ZipEntry]) -> AsyncIterator[bytes]:
    """Yield bytes of a valid ZIP archive for the given entries.

    Supports archives exceeding 4 GiB or 65,535 entries automatically via ZIP64
    central directory / EOCD64 records when needed.
    """
    used_names: set[str] = set()
    central_records: list[bytes] = []
    offset = 0
    dos_time, dos_date = _dos_datetime()
    flags = _FLAG_DATA_DESCRIPTOR | _FLAG_UTF8

    for entry in entries:
        safe_name = deduplicate_arcname(sanitize_zip_arcname(entry.arcname), used_names)
        name_bytes = safe_name.encode("utf-8")
        local_header_offset = offset

        # Local file header with zeroed CRC/sizes (actual values follow in data descriptor)
        use_zip64_local = local_header_offset > _UINT32_MAX
        version_needed = 45 if use_zip64_local else 20
        local_header = struct.pack(
            "<4sHHHHHIIIHH",
            b"PK\x03\x04",
            version_needed,
            flags,
            _ZIP_METHOD_STORED,
            dos_time,
            dos_date,
            0,
            0,
            0,
            len(name_bytes),
            0,
        )
        yield local_header
        yield name_bytes
        offset += len(local_header) + len(name_bytes)

        crc = 0
        size = 0
        async for chunk in _iter_entry_chunks(entry):
            if not chunk:
                continue
            crc = zlib.crc32(chunk, crc)
            size += len(chunk)
            offset += len(chunk)
            yield chunk
        crc &= _UINT32_MAX

        use_zip64_entry = size > _UINT32_MAX or local_header_offset > _UINT32_MAX
        if use_zip64_entry:
            descriptor = struct.pack("<4sIQQ", b"PK\x07\x08", crc, size, size)
        else:
            descriptor = struct.pack("<4sIII", b"PK\x07\x08", crc, size, size)
        yield descriptor
        offset += len(descriptor)

        extra = b""
        cd_comp_size = size
        cd_uncomp_size = size
        cd_offset = local_header_offset
        if use_zip64_entry:
            z64_fields = b""
            if size > _UINT32_MAX:
                z64_fields += struct.pack("<QQ", size, size)
                cd_comp_size = _UINT32_MAX
                cd_uncomp_size = _UINT32_MAX
            if local_header_offset > _UINT32_MAX:
                z64_fields += struct.pack("<Q", local_header_offset)
                cd_offset = _UINT32_MAX
            extra = struct.pack("<HH", 0x0001, len(z64_fields)) + z64_fields

        cd_header = struct.pack(
            "<4sHHHHHHIIIHHHHHII",
            b"PK\x01\x02",
            45 if use_zip64_entry else 20,
            45 if use_zip64_entry else 20,
            flags,
            _ZIP_METHOD_STORED,
            dos_time,
            dos_date,
            crc,
            cd_comp_size,
            cd_uncomp_size,
            len(name_bytes),
            len(extra),
            0,  # file comment length
            0,  # disk number start
            0,  # internal file attrs
            0o644 << 16,  # external file attrs (regular file)
            cd_offset,
        )
        central_records.append(cd_header + name_bytes + extra)

    cd_start = offset
    cd_size = 0
    for rec in central_records:
        yield rec
        cd_size += len(rec)
    offset += cd_size

    entry_count = len(central_records)
    need_zip64_eocd = (
        entry_count >= _UINT16_MAX
        or cd_size > _UINT32_MAX
        or cd_start > _UINT32_MAX
    )

    if need_zip64_eocd:
        eocd64_offset = offset
        eocd64 = struct.pack(
            "<4sQHHIIQQQQ",
            b"PK\x06\x06",
            44,
            45,
            45,
            0,
            0,
            entry_count,
            entry_count,
            cd_size,
            cd_start,
        )
        locator = struct.pack(
            "<4sIQI",
            b"PK\x06\x07",
            0,
            eocd64_offset,
            1,
        )
        yield eocd64
        yield locator

    eocd = struct.pack(
        "<4sHHHHIIH",
        b"PK\x05\x06",
        0,
        0,
        min(entry_count, _UINT16_MAX),
        min(entry_count, _UINT16_MAX),
        min(cd_size, _UINT32_MAX),
        min(cd_start, _UINT32_MAX),
        0,
    )
    yield eocd
