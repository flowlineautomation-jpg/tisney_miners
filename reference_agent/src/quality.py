"""The cheap checks on a finished picture, done before anything is paid for a second opinion: what the bytes are, how big, whether anything is
painted on it at all, and whether it is a copy of another page.

Order matters and costs nothing: the format and size rules of the task first (a picture the task cannot accept is not worth looking at),
then the pixels. A picture model can hand back a blank sheet, one flat colour, or the very same picture it drew for another page; any of
those fails a page at the validator, so they are found here and the page is drawn again while repairs are left.

Pixels are read for PNG (what picture models send). A JPEG or WebP is judged from its header and from how many bytes it needs per pixel:
a flat picture compresses to almost nothing, a painted one never does.
"""

from __future__ import annotations

import hashlib
import threading
from dataclasses import dataclass

from src import config, images, pixels
from src.task import Task


@dataclass(frozen=True)
class Inspection:
    """What is known about one picture's bytes. ``problem`` is empty when it is usable, else says what is wrong (it becomes the repair note)."""

    problem: str
    mime: str = ""
    width: int = 0
    height: int = 0
    signature: str = ""
    sha256: str = ""
    fingerprint: int | None = None  # for telling two pictures apart; only where pixels could be read
    grid: bytes = b""  # brightness on a 16 x 16 grid, to tell a copy from a different picture
    seen: bytes | None = (
        None  # what the critic is shown: a PNG of at most ``CRITIC_PIXELS``, or the original if it is small enough
    )
    seen_mime: str = "image/png"
    thumbnail: pixels.Raster | None = None  # a small copy for the contact sheet of the cross-page review

    @property
    def ok(self) -> bool:
        return not self.problem


def _bytes_per_pixel_floor(mime: str) -> float:
    return config.MIN_BYTES_PER_PIXEL.get(mime, 0.0)


def inspect(data: bytes, task: Task) -> Inspection:
    """Everything that can be said about ``data`` as a picture for this task, without a model."""
    info = images.image_info(data)
    if info is None:
        return Inspection("the provider returned something that is not a whole PNG, JPEG or WebP image")
    mime, width, height, signature = info
    digest = hashlib.sha256(data).hexdigest()
    base = {"mime": mime, "width": width, "height": height, "signature": signature, "sha256": digest}
    if mime not in task.mime_types:
        return Inspection(f"the image is {mime}, which this task does not allow", **base)
    if min(width, height) < task.min_px:
        return Inspection(f"the image is {width}x{height}, below the required {task.min_px}px", **base)
    if len(data) > task.max_image_bytes:
        return Inspection(f"the image is {len(data)} bytes, above the limit of {task.max_image_bytes}", **base)

    raster = pixels.decode_png(data) if mime == "image/png" else None
    if raster is None:
        if len(data) / (width * height) < _bytes_per_pixel_floor(mime):
            return Inspection(
                "the picture is almost certainly blank or one flat colour (it is far too small for its size)", **base
            )
        seen = data if len(data) <= config.CRITIC_MAX_ORIGINAL_BYTES else None
        return Inspection("", seen=seen, seen_mime=mime, **base)

    look = pixels.look_at(pixels.fit(raster, config.LOOK_PIXELS))
    if (look.luma_spread < config.FLAT_LUMA_SPREAD and look.entropy < config.FLAT_ENTROPY) or (
        look.dominant_share > config.EMPTY_SHARE
    ):
        return Inspection("the picture is blank or one flat colour: nothing is painted on it", **base)
    shown = pixels.fit(raster, config.CRITIC_PIXELS)
    seen = data if shown is raster and len(data) <= config.CRITIC_MAX_ORIGINAL_BYTES else pixels.encode_png(shown)
    thumbnail = pixels.fit(shown, config.THUMBNAIL_PIXELS)
    return Inspection("", fingerprint=look.fingerprint, grid=look.grid, seen=seen, thumbnail=thumbnail, **base)


class Duplicates:
    """The pictures already accepted for the book, so that a page never gets a picture another page has (the platform flags a book that
    holds the same file twice, and a person must then decide about it). One lock: pages are drawn at the same time."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._taken: dict[str, tuple[str, int | None, bytes]] = {}  # page id -> (sha256, fingerprint, brightness grid)

    def claim(self, page_id: str, found: Inspection) -> str:
        """Records the picture as page ``page_id``'s and returns ``""``, or returns the reason it cannot be (it is another page's)."""
        with self._lock:
            for other, (digest, fingerprint, grid) in self._taken.items():
                if other == page_id:
                    continue
                if digest == found.sha256:
                    return f"the picture is identical to the one of page {other}"
                if (
                    fingerprint is not None
                    and found.fingerprint is not None
                    and pixels.distance(fingerprint, found.fingerprint) <= config.DUPLICATE_DISTANCE
                    and pixels.mean_difference(grid, found.grid) <= config.DUPLICATE_MEAN_DIFFERENCE
                ):
                    return f"the picture is nearly the same as the one of page {other}; paint a clearly different scene"
            self._taken[page_id] = (found.sha256, found.fingerprint, found.grid)
        return ""

    def release(self, page_id: str) -> None:
        with self._lock:
            self._taken.pop(page_id, None)
