"""Reading and writing pictures on the standard library alone: every PNG colour type and filter, shrinking, measuring, contact sheets.

The decoder is checked against PNGs these tests write themselves, with each row filter applied explicitly, so that a wrong Paeth or Average
shows up as wrong pixels and not as a crash. Pictures come from models and are never trusted: damaged, interlaced, oversized and
decompression-bomb files must give ``None``, never an exception and never a big allocation.
"""

from __future__ import annotations

import random
import struct
import zlib

import pytest
from src import pixels

from tools.virtual_platform import make_photo_png, make_png


# --------------------------------------------------------------------------------------- a PNG writer
def _chunk(kind: bytes, payload: bytes) -> bytes:
    return struct.pack(">I", len(payload)) + kind + payload + struct.pack(">I", zlib.crc32(kind + payload) & 0xFFFFFFFF)


def _paeth(a: int, b: int, c: int) -> int:
    p = a + b - c
    pa, pb, pc = abs(p - a), abs(p - b), abs(p - c)
    return a if pa <= pb and pa <= pc else b if pb <= pc else c


def _filtered(kind: int, row: bytes, previous: bytes, bpp: int) -> bytes:
    """The row as a PNG writer would store it with filter ``kind`` (the inverse of what the decoder undoes)."""
    out = bytearray([kind])
    for i, value in enumerate(row):
        left = row[i - bpp] if i >= bpp else 0
        up = previous[i]
        upper_left = previous[i - bpp] if i >= bpp else 0
        predictor = {0: 0, 1: left, 2: up, 3: (left + up) // 2, 4: _paeth(left, up, upper_left)}[kind]
        out.append((value - predictor) & 255)
    return bytes(out)


def write_png(
    width: int,
    height: int,
    rows: list[bytes],
    *,
    color: int = 2,
    depth: int = 8,
    filters: tuple[int, ...] = (0,),
    palette: bytes | None = None,
    interlace: int = 0,
    extra: bytes = b"",
) -> bytes:
    channels = {0: 1, 2: 3, 3: 1, 4: 2, 6: 4}[color]
    bpp = max(1, channels * depth // 8)
    raw = bytearray()
    previous = bytes(len(rows[0]))
    for y, row in enumerate(rows):
        raw += _filtered(filters[y % len(filters)], row, previous, bpp)
        previous = row
    header = struct.pack(">IIBBBBB", width, height, depth, color, 0, 0, interlace)
    body = _chunk(b"IHDR", header) + (_chunk(b"PLTE", palette) if palette else b"") + extra
    return pixels._SIGNATURE + body + _chunk(b"IDAT", zlib.compress(bytes(raw))) + _chunk(b"IEND", b"")


def noise_rows(width: int, height: int, channels: int, seed: int = 1, depth_bytes: int = 1) -> list[bytes]:
    rng = random.Random(seed)
    return [bytes(rng.randrange(256) for _ in range(width * channels * depth_bytes)) for _ in range(height)]


# ------------------------------------------------------------------------------------------ reading
@pytest.mark.parametrize("kind", [0, 1, 2, 3, 4])
def test_every_row_filter_is_undone_exactly(kind: int) -> None:
    rows = noise_rows(13, 9, 3)

    raster = pixels.decode_png(write_png(13, 9, rows, filters=(kind,)))

    assert raster is not None and (raster.width, raster.height) == (13, 9)
    assert raster.pixels == b"".join(rows)


def test_a_picture_may_use_a_different_filter_on_every_row() -> None:
    rows = noise_rows(20, 10, 3, seed=5)

    raster = pixels.decode_png(write_png(20, 10, rows, filters=(4, 3, 0, 1, 2)))

    assert raster is not None and raster.pixels == b"".join(rows)


def test_a_real_looking_picture_survives_the_round_trip() -> None:
    original = make_photo_png(96, "round-trip")

    raster = pixels.decode_png(original)
    assert raster is not None
    again = pixels.decode_png(pixels.encode_png(raster))

    assert again == raster


def test_rgba_loses_its_alpha_and_keeps_its_colour() -> None:
    rows = noise_rows(7, 5, 4, seed=2)

    raster = pixels.decode_png(write_png(7, 5, rows, color=6, filters=(4,)))

    expected = b"".join(bytes(v for i, v in enumerate(row) if i % 4 != 3) for row in rows)
    assert raster is not None and raster.pixels == expected


def test_grey_is_spread_over_all_three_channels() -> None:
    rows = noise_rows(6, 4, 1, seed=3)

    raster = pixels.decode_png(write_png(6, 4, rows, color=0, filters=(1,)))

    assert raster is not None
    assert raster.pixels == b"".join(bytes(v for g in row for v in (g, g, g)) for row in rows)


def test_grey_with_alpha_uses_the_grey() -> None:
    rows = noise_rows(5, 3, 2, seed=4)

    raster = pixels.decode_png(write_png(5, 3, rows, color=4, filters=(3,)))

    grey = [row[0::2] for row in rows]
    assert raster is not None and raster.pixels == b"".join(bytes(v for g in row for v in (g, g, g)) for row in grey)


def test_a_palette_picture_is_looked_up() -> None:
    palette = bytes(v for i in range(256) for v in (i, 255 - i, (i * 7) % 256))
    rows = [bytes(range(10)), bytes(range(10, 20))]

    raster = pixels.decode_png(write_png(10, 2, rows, color=3, palette=palette, filters=(2,)))

    expected = b"".join(bytes(palette[3 * i + c] for i in row for c in range(3)) for row in rows)
    assert raster is not None and raster.pixels == expected


@pytest.mark.parametrize(("depth", "values"), [(1, [0, 1, 1, 0, 1, 0, 0, 1]), (2, [0, 1, 2, 3]), (4, [0, 5, 10, 15])])
def test_grey_of_fewer_than_eight_bits_is_scaled_to_the_full_range(depth: int, values: list[int]) -> None:
    packed = 0
    for v in values:
        packed = (packed << depth) | v
    nbytes = (len(values) * depth + 7) // 8
    row = (packed << (nbytes * 8 - len(values) * depth)).to_bytes(nbytes, "big")

    raster = pixels.decode_png(write_png(len(values), 1, [row], color=0, depth=depth))

    top = (1 << depth) - 1
    assert raster is not None
    assert list(raster.pixels[0::3]) == [v * 255 // top for v in values]


def test_a_sixteen_bit_picture_keeps_its_high_bytes() -> None:
    rows = noise_rows(6, 3, 3, seed=8, depth_bytes=2)

    raster = pixels.decode_png(write_png(6, 3, rows, depth=16, filters=(4,)))

    assert raster is not None and raster.pixels == b"".join(row[0::2] for row in rows)


@pytest.mark.parametrize(
    "damage",
    [
        lambda d: d[:40],  # cut off in the middle
        lambda d: d[: len(d) // 2],
        lambda d: b"\x89PNG\r\n\x1a\n" + b"\x00" * 40,
        lambda d: d.replace(b"IDAT", b"IDAX"),  # no picture data
        lambda d: b"GIF89a" + d[6:],
        lambda d: b"",
        lambda d: d[:8],
    ],
)
def test_a_damaged_file_gives_nothing_not_an_exception(damage) -> None:  # type: ignore[no-untyped-def]
    assert pixels.decode_png(damage(write_png(8, 8, noise_rows(8, 8, 3)))) is None


def test_an_interlaced_picture_is_not_read() -> None:
    assert pixels.decode_png(write_png(8, 8, noise_rows(8, 8, 3), interlace=1)) is None


def test_a_picture_that_claims_to_be_enormous_is_refused_before_anything_is_allocated() -> None:
    header = struct.pack(">IIBBBBB", 60000, 60000, 8, 2, 0, 0, 0)
    data = (
        pixels._SIGNATURE
        + _chunk(b"IHDR", header)
        + _chunk(b"IDAT", zlib.compress(b"\x00" * 100))
        + _chunk(b"IEND", b"")
    )

    assert pixels.decode_png(data) is None


def test_a_decompression_bomb_is_stopped() -> None:
    header = struct.pack(">IIBBBBB", 4, 4, 8, 2, 0, 0, 0)
    bomb = zlib.compress(b"\x00" * 50_000_000)  # inflates to far more than a 4 x 4 picture holds
    data = pixels._SIGNATURE + _chunk(b"IHDR", header) + _chunk(b"IDAT", bomb) + _chunk(b"IEND", b"")

    assert len(bomb) < 100_000 and pixels.decode_png(data) is None


def test_an_unknown_filter_byte_gives_nothing() -> None:
    header = struct.pack(">IIBBBBB", 2, 1, 8, 2, 0, 0, 0)
    data = (
        pixels._SIGNATURE
        + _chunk(b"IHDR", header)
        + _chunk(b"IDAT", zlib.compress(b"\x09" + b"\x00" * 6))
        + _chunk(b"IEND", b"")
    )

    assert pixels.decode_png(data) is None


def test_a_raster_must_have_the_right_number_of_bytes() -> None:
    with pytest.raises(ValueError):
        pixels.Raster(2, 2, b"\x00" * 11)


# --------------------------------------------------------------------------------------- shrinking
def test_shrinking_averages_blocks_and_drops_a_remainder() -> None:
    # a 5 x 4 picture of one channel's worth of values: blocks of 2 x 2 are averaged, the 5th column is cut
    rows = [[0, 10, 100, 100, 7], [10, 20, 100, 100, 7], [50, 50, 0, 8, 7], [50, 50, 8, 0, 7]]
    raster = pixels.Raster(5, 4, b"".join(bytes(v for g in row for v in (g, g, g)) for row in rows))

    small = pixels.downscale(raster, 2)

    assert (small.width, small.height) == (2, 2)
    assert list(small.pixels[0::3]) == [10, 100, 50, 4]


def test_shrinking_by_one_or_by_more_than_the_picture_changes_nothing() -> None:
    raster = pixels.Raster(3, 3, bytes(range(27)))

    assert pixels.downscale(raster, 1) is raster and pixels.downscale(raster, 9) is raster


def test_fit_uses_the_smallest_whole_factor_that_brings_the_long_side_in() -> None:
    wide = pixels.Raster(1000, 400, bytes(1000 * 400 * 3))

    assert (pixels.fit(wide, 512).width, pixels.fit(wide, 512).height) == (500, 200)
    assert pixels.fit(wide, 2000) is wide


# ---------------------------------------------------------------------------------------- measuring
def _flat(width: int = 64, height: int = 64, colour: tuple[int, int, int] = (250, 250, 250)) -> pixels.Raster:
    return pixels.Raster(width, height, bytes(colour) * (width * height))


def test_a_blank_sheet_has_no_spread_no_entropy_and_one_colour() -> None:
    look = pixels.look_at(_flat())

    assert look.luma_spread == 0 and look.entropy == 0 and look.dominant_share == 1.0


def test_a_painted_picture_has_all_three() -> None:
    raster = pixels.decode_png(make_photo_png(128, "painted"))
    assert raster is not None

    look = pixels.look_at(raster)

    assert look.luma_spread > 10 and look.entropy > 2 and look.dominant_share < 0.7


def test_the_same_picture_has_the_same_fingerprint_and_another_picture_a_different_one() -> None:
    a = pixels.decode_png(make_png(64, "one"))
    b = pixels.decode_png(make_png(64, "another seed entirely"))
    assert a is not None and b is not None

    first, again, other = pixels.look_at(a), pixels.look_at(a), pixels.look_at(b)

    assert first.fingerprint == again.fingerprint and pixels.distance(first.fingerprint, again.fingerprint) == 0
    assert pixels.distance(first.fingerprint, other.fingerprint) > 3
    assert pixels.mean_difference(first.grid, again.grid) == 0 and pixels.mean_difference(first.grid, other.grid) > 5


def test_a_slightly_changed_picture_is_still_near_its_original() -> None:
    raster = pixels.decode_png(make_photo_png(128, "near"))
    assert raster is not None
    brighter = pixels.Raster(raster.width, raster.height, bytes(min(255, v + 2) for v in raster.pixels))

    a, b = pixels.look_at(raster), pixels.look_at(brighter)

    assert pixels.distance(a.fingerprint, b.fingerprint) <= 3 and pixels.mean_difference(a.grid, b.grid) < 5


def test_grids_of_different_sizes_cannot_be_compared() -> None:
    assert pixels.mean_difference(b"\x01" * 16, b"\x01" * 256) == 255.0 and pixels.mean_difference(b"", b"") == 255.0


# ------------------------------------------------------------------------------------- contact sheet
def test_a_contact_sheet_puts_the_pictures_in_reading_order_each_in_its_cell_with_its_number() -> None:
    red, blue = _flat(40, 40, (200, 0, 0)), _flat(40, 40, (0, 0, 200))

    sheet = pixels.contact_sheet([red, blue, red], 64, 2, [1, 12, 13])

    assert (sheet.width, sheet.height) == (128, 128)

    def at(x: int, y: int) -> tuple[int, int, int]:
        i = (y * sheet.width + x) * 3
        return tuple(sheet.pixels[i : i + 3])  # type: ignore[return-value]

    assert at(64 + 32, 48) == (0, 0, 200) and at(32, 64 + 48) == (
        200,
        0,
        0,
    )  # second picture right of the first, third below it
    assert at(127, 127) == (255, 255, 255)  # the empty fourth cell is paper
    corner = [at(4 + x, 4 + y) for y in range(12) for x in range(12)]
    assert (0, 0, 0) in corner  # a number is printed in the corner of the first cell


def test_the_label_for_every_digit_is_a_box_with_black_marks() -> None:
    for number in (0, 7, 10, 25, 1234567890):
        box = pixels.label(number)

        assert box.pixels.count(b"\x00\x00\x00") > 0 and box.height == 35
    assert pixels.label(11).width > pixels.label(1).width


def test_a_picture_that_is_larger_than_its_cell_is_shrunk_to_fit() -> None:
    big = pixels.Raster(200, 100, bytes(200 * 100 * 3))

    sheet = pixels.contact_sheet([big], 64, 1)

    assert (sheet.width, sheet.height) == (64, 64)
