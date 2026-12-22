"""What the agent checks about a picture before it pays to keep it: the bytes must really be a PNG, JPEG or WebP, of a real size.

The platform opens no image decoder on what is uploaded (it reads the first bytes and measures size and hash), and the validator decodes
later; a picture that fails there fails the whole book. So the agent reads the file's own headers here, cheaply, and draws again while
it still has repairs left.
"""

from __future__ import annotations

import base64
import binascii
import os
import re
import struct
import zlib
from pathlib import Path

from src.logs import log

_ID_CHARS = re.compile(r"[^A-Za-z0-9._:-]")
_EXTENSION = {"png": "png", "jpeg": "jpg", "webp": "webp"}


def image_info(data: bytes) -> tuple[str, int, int, str] | None:
    """``(mime type, width, height, signature name)`` read from the bytes themselves, or ``None`` if they are not a whole, readable image."""
    try:
        if data.startswith(b"\x89PNG\r\n\x1a\n") and data[12:16] == b"IHDR":
            width, height = struct.unpack(">II", data[16:24])
            if zlib.crc32(data[12:29]) & 0xFFFFFFFF != int.from_bytes(data[29:33], "big") or data[-8:-4] != b"IEND":
                return None
            return "image/png", width, height, "png"
        if data.startswith(b"\xff\xd8"):
            position = 2
            while position + 9 < len(data):
                if data[position] != 0xFF:
                    return None
                marker = data[position + 1]
                if marker in range(0xC0, 0xD0) and marker not in (0xC4, 0xC8, 0xCC):
                    height, width = struct.unpack(">HH", data[position + 5 : position + 9])
                    return ("image/jpeg", width, height, "jpeg") if data.rstrip(b"\x00")[-2:] == b"\xff\xd9" else None
                position += 2 + int.from_bytes(data[position + 2 : position + 4], "big")
        if data[:4] == b"RIFF" and data[8:12] == b"WEBP" and len(data) >= 30:
            kind = data[12:16]
            if kind == b"VP8X":
                return (
                    "image/webp",
                    1 + int.from_bytes(data[24:27], "little"),
                    1 + int.from_bytes(data[27:30], "little"),
                    "webp",
                )
            if kind == b"VP8L":
                bits = int.from_bytes(data[21:25], "little")
                return "image/webp", (bits & 0x3FFF) + 1, ((bits >> 14) & 0x3FFF) + 1, "webp"
            if kind == b"VP8 ":
                return (
                    "image/webp",
                    int.from_bytes(data[26:28], "little") & 0x3FFF,
                    int.from_bytes(data[28:30], "little") & 0x3FFF,
                    "webp",
                )
    except (struct.error, IndexError):
        return None
    return None


def decode_data_url(url: str, max_bytes: int) -> bytes | None:
    """The bytes inside a ``data:image/...;base64,...`` URL, or ``None`` if it is not one or would be bigger than ``max_bytes``.

    A provider's answer is never fetched from a URL it names: there is no route out of the sandbox but the platform's own."""
    if not url.startswith("data:") or "," not in url:
        return None
    header, _, payload = url.partition(",")
    if ";base64" not in header.lower() or len(payload) > max_bytes * 4 // 3 + 16:
        return None
    try:
        return base64.b64decode(payload, validate=True)
    except (binascii.Error, ValueError):
        return None


def extension(signature: str) -> str:
    return _EXTENSION.get(signature, "bin")


def asset_ids(task_id: str, page_ids: list[str]) -> dict[str, str]:
    """One artifact id per page: ``image_<task id>_<page id>`` with every character the store does not allow replaced, unique, at most 128 long.

    Ids are unique per run and a replaced asset needs a new id, so an id is never reused for different bytes: the task id is in it so that
    a container that is asked for a second task (screening does that) cannot collide with the first."""
    taken: set[str] = set()
    ids: dict[str, str] = {}
    prefix = "image_" + _ID_CHARS.sub("_", task_id)[:40] + "_"
    for page_id in page_ids:
        base = (prefix + _ID_CHARS.sub("_", page_id))[:120]
        candidate, number = base, 1
        while candidate in taken:
            number += 1
            candidate = f"{base}_{number}"
        taken.add(candidate)
        ids[page_id] = candidate
    return ids


def write_local(path: Path, data: bytes) -> None:
    """Keep a local copy of a delivered file for a person or a checker to open, written so that nobody can ever see half of it: the bytes go
    to a temporary name beside it and are renamed into place. Best effort: the delivered file is the one that counts, so a disk that
    will not take it is one line of log, not a failed book."""
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        partial = path.with_name(f".{path.name}.{os.getpid()}.part")
        partial.write_bytes(data)
        os.replace(partial, path)
    except OSError as error:
        log("output.not_written", level="warning", asset_id=path.stem, error=type(error).__name__)
