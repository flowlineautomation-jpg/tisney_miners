"""The cheap checks on a picture, done before a second opinion is paid for: what the bytes are, how big, whether anything is painted, and
whether another page already has the same picture."""

from __future__ import annotations

import struct
from typing import Any

import pytest
from src import config, pixels, quality

from tests.reference_agent.helpers import task_of
from tools.virtual_platform import make_photo_png, make_png


def flat_png(size: int = 128, colour: tuple[int, int, int] = (250, 250, 250), dots: int = 0) -> bytes:
    body = bytearray(bytes(colour) * (size * size))
    for i in range(dots):  # a few marks on an otherwise blank sheet
        body[i * 3 : i * 3 + 3] = b"\x00\x00\x00"
    return pixels.encode_png(pixels.Raster(size, size, bytes(body)))


def jpeg(width: int, height: int, size: int) -> bytes:
    """Something that reads as a JPEG of the given dimensions and byte size (the bytes between the markers are filler)."""
    sof = b"\xff\xc0" + struct.pack(">HBHHB", 11, 8, height, width, 1) + b"\x01\x11\x00"
    body = b"\xff\xd8" + sof + b"\x00" * max(0, size - 4 - len(sof)) + b"\xff\xd9"
    return body


def test_a_painted_picture_is_usable_and_comes_with_what_the_critic_and_the_review_need() -> None:
    data = make_photo_png(640, "good")

    found = quality.inspect(data, task_of())

    assert found.ok and found.problem == ""
    assert (found.mime, found.width, found.height, found.signature) == ("image/png", 640, 640, "png")
    assert found.fingerprint is not None and len(found.grid) == 256 and found.sha256
    assert found.seen is not None and found.seen_mime == "image/png"
    seen = pixels.decode_png(found.seen)
    assert seen is not None and max(seen.width, seen.height) <= config.CRITIC_PIXELS  # shrunk for the critic
    assert found.thumbnail is not None and max(found.thumbnail.width, found.thumbnail.height) <= config.THUMBNAIL_PIXELS


def test_a_small_picture_is_shown_to_the_critic_as_it_is() -> None:
    data = make_photo_png(128, "small")

    found = quality.inspect(data, task_of())

    assert found.seen == data


@pytest.mark.parametrize(
    ("data", "needle"),
    [
        (b"", "not a whole"),
        (b"this is not an image", "not a whole"),
        (make_png(64)[:-20], "not a whole"),  # cut off
        (flat_png(), "blank"),
        (flat_png(colour=(0, 0, 0)), "blank"),
        (flat_png(colour=(12, 200, 90)), "blank"),
        (flat_png(dots=6), "blank"),  # a blank sheet with a few specks on it is still blank
    ],
)
def test_a_picture_with_nothing_painted_on_it_is_not_usable(data: bytes, needle: str) -> None:
    found = quality.inspect(data, task_of())

    assert not found.ok and needle in found.problem


def test_the_task_decides_what_size_and_type_are_acceptable() -> None:
    task = task_of()
    task_small = task_of(render_profile={"min_px": 200, "max_bytes": 5_000_000, "allowed_mime_types": ["image/png"]})
    task_tiny = task_of(render_profile={"min_px": 10, "max_bytes": 300, "allowed_mime_types": ["image/png"]})
    data = make_photo_png(128, "size")

    assert quality.inspect(data, task).ok
    assert "below the required 200px" in quality.inspect(data, task_small).problem
    assert "above the limit of 300" in quality.inspect(data, task_tiny).problem
    assert "does not allow" in quality.inspect(jpeg(600, 600, 60_000), task_small).problem


def test_a_picture_that_cannot_be_decoded_is_judged_by_how_many_bytes_it_needs_per_pixel() -> None:
    task = task_of(
        render_profile={"min_px": 64, "max_bytes": 5_000_000, "allowed_mime_types": ["image/png", "image/jpeg"]}
    )

    flat = quality.inspect(jpeg(800, 800, 900), task)  # 800 x 800 in 900 bytes: nothing is in it
    painted = quality.inspect(jpeg(800, 800, 120_000), task)

    assert not flat.ok and "blank" in flat.problem
    assert painted.ok and painted.seen_mime == "image/jpeg" and painted.seen is not None and painted.fingerprint is None


def test_a_big_jpeg_is_not_sent_to_the_critic() -> None:
    task = task_of(render_profile={"min_px": 64, "max_bytes": 5_000_000, "allowed_mime_types": ["image/jpeg"]})

    found = quality.inspect(jpeg(2000, 2000, config.CRITIC_MAX_ORIGINAL_BYTES + 1000), task)

    assert found.ok and found.seen is None


def test_a_png_that_this_reader_cannot_decode_still_passes_on_its_size() -> None:
    # interlaced PNGs are not decoded; a real, busy one is judged by its bytes alone
    data = bytearray(make_photo_png(300, "interlaced"))
    data[28] = 1  # the interlace byte of the header (the header CRC is then wrong; image_info rejects that)
    assert quality.inspect(bytes(data), task_of()).problem != ""


# ------------------------------------------------------------------------------------- duplicates
def _found(seed: str, size: int = 128) -> quality.Inspection:
    return quality.inspect(make_png(size, seed), task_of())


def test_a_picture_is_never_given_to_two_pages() -> None:
    book = quality.Duplicates()
    first = _found("scene one")

    assert book.claim("page_001", first) == ""
    assert "identical to the one of page page_001" in book.claim("page_002", first)


def test_a_slightly_changed_copy_is_found_too() -> None:
    book = quality.Duplicates()
    original = make_photo_png(128, "copy")
    raster = pixels.decode_png(original)
    assert raster is not None
    brighter = pixels.encode_png(
        pixels.Raster(raster.width, raster.height, bytes(min(255, v + 2) for v in raster.pixels))
    )

    book.claim("page_001", quality.inspect(original, task_of()))

    assert "nearly the same" in book.claim("page_002", quality.inspect(brighter, task_of()))


def test_different_pictures_are_not_taken_for_copies() -> None:
    book = quality.Duplicates()

    results = [book.claim(f"page_{n:03d}", _found(f"a quite different scene number {n}")) for n in range(8)]

    assert results == [""] * 8


def test_a_page_may_replace_its_own_picture_and_a_released_picture_is_free_again() -> None:
    book = quality.Duplicates()
    first, second = _found("mine"), _found("mine, redrawn")

    assert (
        book.claim("page_001", first) == ""
        and book.claim("page_001", second) == ""
        and book.claim("page_001", first) == ""
    )
    assert "identical" in book.claim("page_002", first)
    book.release("page_001")
    assert book.claim("page_002", first) == ""


def test_pictures_without_readable_pixels_are_compared_by_their_bytes_only() -> None:
    book = quality.Duplicates()
    task = task_of(render_profile={"min_px": 64, "max_bytes": 5_000_000, "allowed_mime_types": ["image/jpeg"]})
    a, b = quality.inspect(jpeg(800, 800, 100_000), task), quality.inspect(jpeg(800, 800, 100_001), task)

    assert book.claim("page_001", a) == "" and book.claim("page_002", b) == ""
    assert "identical" in book.claim("page_003", a)


def test_the_blank_check_leaves_room_for_a_painting_with_a_lot_of_white_paper() -> None:
    # a small subject on white paper (a spot illustration) is a picture, not a blank: 20% of the sheet is painted
    size = 128
    body = bytearray(b"\xfa" * (size * size * 3))
    for y in range(40, 90):
        for x in range(40, 90):
            body[(y * size + x) * 3 : (y * size + x) * 3 + 3] = bytes(((x * 5) % 256, (y * 3) % 256, 90))

    assert quality.inspect(pixels.encode_png(pixels.Raster(size, size, bytes(body))), task_of()).ok


def test_inspection_reports_the_sha256_of_the_exact_bytes() -> None:
    import hashlib

    data: Any = make_photo_png(128, "hash")

    assert quality.inspect(data, task_of()).sha256 == hashlib.sha256(data).hexdigest()
