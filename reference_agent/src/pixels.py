"""Pixels without a library: read a PNG, shrink it, measure it, write a PNG again.

Why the agent looks at pixels at all: a picture model can answer with a blank sheet, a flat colour, or the same picture twice, and every one
of those fails a page. Finding that costs nothing here and costs a whole paid redraw if the validator finds it later. The same decoded
picture gives a small copy for the vision critic (a thumbnail is far cheaper to send than a megapixel PNG) and a contact sheet of the book
for the cross-page review.

Only what this needs, on the standard library alone (``zlib`` and ``struct``): non-interlaced PNG of every colour type and bit depth, a
box-filter shrink by a whole factor, a few statistics, a 64-bit difference hash, and a PNG writer. A JPEG or a WebP is not decoded: the
caller falls back to what it can say from the file alone. Everything here is bounded (pixels, bytes) because a picture comes from a model
and is never trusted to be small.
"""

from __future__ import annotations

import math
import struct
import zlib
from collections import Counter
from dataclasses import dataclass

_SIGNATURE = b"\x89PNG\r\n\x1a\n"
_CHANNELS = {0: 1, 2: 3, 3: 1, 4: 2, 6: 4}
_DEPTHS = {0: (1, 2, 4, 8, 16), 2: (8, 16), 3: (1, 2, 4, 8), 4: (8, 16), 6: (8, 16)}
#: the largest picture that is decoded (a model's picture is about one megapixel; this keeps a hostile one from filling the memory)
MAX_DECODED_PIXELS = 36_000_000


@dataclass(frozen=True)
class Raster:
    """An 8-bit RGB picture: ``pixels`` holds 3 bytes per pixel, row by row."""

    width: int
    height: int
    pixels: bytes

    def __post_init__(self) -> None:
        if self.width < 1 or self.height < 1 or len(self.pixels) != self.width * self.height * 3:
            raise ValueError("a raster needs width * height * 3 bytes")


# ------------------------------------------------------------------------------------------- reading
def _unfilter(raw: bytes, height: int, stride: int, bpp: int) -> list[bytearray]:
    """Undo the PNG row filters (None, Sub, Up, Average, Paeth); the rows come back without their filter byte."""
    rows: list[bytearray] = []
    previous = bytearray(stride)
    position = 0
    for _ in range(height):
        kind = raw[position]
        row = bytearray(raw[position + 1 : position + 1 + stride])
        position += 1 + stride
        if kind == 1:
            for i in range(bpp, stride):
                row[i] = (row[i] + row[i - bpp]) & 255
        elif kind == 2:
            for i in range(stride):
                row[i] = (row[i] + previous[i]) & 255
        elif kind == 3:
            for i in range(min(bpp, stride)):
                row[i] = (row[i] + (previous[i] >> 1)) & 255
            for i in range(bpp, stride):
                row[i] = (row[i] + ((row[i - bpp] + previous[i]) >> 1)) & 255
        elif kind == 4:
            for i in range(min(bpp, stride)):
                row[i] = (row[i] + previous[i]) & 255
            for i in range(bpp, stride):
                a, b, c = row[i - bpp], previous[i], previous[i - bpp]
                pa, pb, pc = abs(b - c), abs(a - c), abs(a + b - 2 * c)
                row[i] = (row[i] + (a if pa <= pb and pa <= pc else b if pb <= pc else c)) & 255
        elif kind != 0:
            raise ValueError("unknown PNG filter")
        rows.append(row)
        previous = row
    return rows


def _unpack(table: list[bytes], row: bytearray, count: int) -> bytearray:
    """The ``count`` samples of a row of 1, 2 or 4 bit samples, one per byte."""
    out = bytearray(b"".join(table[b] for b in row))
    return out[:count]


def _unpack_table(depth: int, scale: bool) -> list[bytes]:
    per_byte = 8 // depth
    top = (1 << depth) - 1
    table = []
    for value in range(256):
        samples = [(value >> (8 - depth * (i + 1))) & top for i in range(per_byte)]
        table.append(bytes(s * 255 // top if scale else s for s in samples))
    return table


def _chunks(data: bytes) -> list[tuple[bytes, bytes]]:
    out: list[tuple[bytes, bytes]] = []
    position = 8
    while position + 8 <= len(data):
        length = struct.unpack(">I", data[position : position + 4])[0]
        kind = data[position + 4 : position + 8]
        end = position + 8 + length
        if end + 4 > len(data):
            raise ValueError("a PNG chunk runs past the end of the file")
        out.append((kind, data[position + 8 : end]))
        position = end + 4
        if kind == b"IEND":
            break
    return out


def decode_png(data: bytes, max_pixels: int = MAX_DECODED_PIXELS) -> Raster | None:
    """The picture in ``data`` as RGB, or ``None`` if it is not a PNG this reader handles (interlaced, damaged, too big, not a PNG)."""
    if not data.startswith(_SIGNATURE):
        return None
    try:
        return _decode(data, max_pixels)
    except (ValueError, struct.error, zlib.error, IndexError):
        return None


def _decode(data: bytes, max_pixels: int) -> Raster | None:
    header: bytes | None = None
    palette = b""
    compressed = bytearray()
    for kind, body in _chunks(data):
        if kind == b"IHDR":
            header = body
        elif kind == b"PLTE":
            palette = body
        elif kind == b"IDAT":
            compressed += body
    if header is None or len(header) != 13:
        return None
    width, height, depth, color, method, filtering, interlace = struct.unpack(">IIBBBBB", header)
    if method or filtering or interlace or depth not in _DEPTHS.get(color, ()):
        return None
    if width < 1 or height < 1 or width * height > max_pixels:
        return None
    channels = _CHANNELS[color]
    bits = channels * depth
    stride = (width * bits + 7) // 8
    expected = (stride + 1) * height
    decompressor = zlib.decompressobj()
    raw = decompressor.decompress(bytes(compressed), expected + 1)
    if len(raw) != expected:
        return None
    rows = _unfilter(raw, height, stride, max(1, bits // 8))

    if color == 3 and (not palette or len(palette) % 3):
        return None
    palette_rgb = [palette[i : i + 3] for i in range(0, len(palette), 3)]
    # one table per colour channel, so that a row of palette indices becomes a row of one channel by a single translate
    tables = [bytes(entry[c] if entry else 0 for entry in (palette_rgb + [b""] * 256)[:256]) for c in range(3)]
    unpack = _unpack_table(depth, scale=color != 3) if depth < 8 else []

    out = bytearray(width * height * 3)
    for y, row in enumerate(rows):
        samples = _unpack(unpack, row, width * channels) if depth < 8 else (row[0::2] if depth == 16 else row)
        target = slice(y * width * 3, (y + 1) * width * 3)
        line = bytearray(width * 3)
        if color == 3:
            for c in range(3):
                line[c::3] = samples.translate(tables[c])
        elif color in (0, 4):
            gray = samples[0::2] if color == 4 else samples
            line[0::3] = line[1::3] = line[2::3] = gray
        else:  # RGB or RGBA: the alpha channel of a picture is dropped
            for c in range(3):
                line[c::3] = samples[c::channels]
        out[target] = line
    return Raster(width, height, bytes(out))


# ------------------------------------------------------------------------------------------ shrinking
def downscale(raster: Raster, factor: int) -> Raster:
    """The picture shrunk by a whole ``factor`` (each output pixel is the average of a ``factor`` x ``factor`` block; a remainder is cut)."""
    if factor <= 1:
        return raster
    width, height = raster.width // factor, raster.height // factor
    if width < 1 or height < 1:
        return raster
    block = factor * factor
    stride = raster.width * 3
    out = bytearray(width * height * 3)
    for y in range(height):
        rows = [raster.pixels[(y * factor + r) * stride : (y * factor + r + 1) * stride] for r in range(factor)]
        line = bytearray(width * 3)
        for c in range(3):
            lanes = [row[c + 3 * j :: 3 * factor][:width] for row in rows for j in range(factor)]
            line[c::3] = bytes((sum(values) + block // 2) // block for values in zip(*lanes, strict=True))
        out[y * width * 3 : (y + 1) * width * 3] = line
    return Raster(width, height, bytes(out))


def fit(raster: Raster, longest: int) -> Raster:
    """The picture shrunk by the smallest whole factor that brings its longer side to ``longest`` pixels or fewer."""
    return downscale(raster, max(1, math.ceil(max(raster.width, raster.height) / longest)))


# ------------------------------------------------------------------------------------------- writing
def encode_png(raster: Raster) -> bytes:
    """The picture as a PNG (no row filter, standard compression): small pictures only, this is for thumbnails."""
    stride = raster.width * 3
    rows = b"".join(b"\x00" + raster.pixels[y * stride : (y + 1) * stride] for y in range(raster.height))

    def chunk(kind: bytes, payload: bytes) -> bytes:
        return (
            struct.pack(">I", len(payload))
            + kind
            + payload
            + struct.pack(">I", zlib.crc32(kind + payload) & 0xFFFFFFFF)
        )

    header = struct.pack(">IIBBBBB", raster.width, raster.height, 8, 2, 0, 0, 0)
    return _SIGNATURE + chunk(b"IHDR", header) + chunk(b"IDAT", zlib.compress(rows, 6)) + chunk(b"IEND", b"")


# ------------------------------------------------------------------------------------------ measuring
@dataclass(frozen=True)
class Look:
    """What a small copy of a picture says about it: how much is going on, and a fingerprint to tell two pictures apart."""

    luma_spread: float  # standard deviation of the brightness, 0 (one flat tone) to about 80
    entropy: float  # bits of information in the brightness histogram, 0 (one tone) to 8
    dominant_share: float  # share of the pixels that fall in the single most common colour bucket
    fingerprint: int  # a 64-bit difference hash: two pictures that differ in few bits may be the same picture
    grid: bytes  # the brightness on a 16 x 16 grid: two pictures that also differ little here are the same picture


def _luma(raster: Raster) -> bytes:
    r, g, b = raster.pixels[0::3], raster.pixels[1::3], raster.pixels[2::3]
    return bytes((x + 2 * y + z) >> 2 for x, y, z in zip(r, g, b, strict=True))


def _difference_hash(luma: bytes, width: int, height: int) -> int:
    """Brightness of a 9 x 8 grid of cells, one bit per neighbouring pair: it survives re-encoding and small changes, not a new picture."""
    cells = []
    for row in range(8):
        y0, y1 = row * height // 8, max(row * height // 8 + 1, (row + 1) * height // 8)
        cells.append([])
        for col in range(9):
            x0, x1 = col * width // 9, max(col * width // 9 + 1, (col + 1) * width // 9)
            total = sum(sum(luma[y * width + x0 : y * width + x1]) for y in range(y0, y1))
            cells[-1].append(total / ((y1 - y0) * (x1 - x0)))
    bits = 0
    for row in cells:
        for left, right in zip(row, row[1:], strict=False):
            bits = (bits << 1) | (1 if left < right else 0)
    return bits


def look_at(small: Raster) -> Look:
    """Measure a small picture (about 128 pixels on a side is enough: use :func:`fit`)."""
    luma = _luma(small)
    count = len(luma)
    mean = sum(luma) / count
    spread = math.sqrt(sum((v - mean) ** 2 for v in luma) / count)
    histogram = Counter(luma)
    entropy = -sum((n / count) * math.log2(n / count) for n in histogram.values())
    buckets = Counter(
        (r >> 4, g >> 4, b >> 4)
        for r, g, b in zip(small.pixels[0::3], small.pixels[1::3], small.pixels[2::3], strict=True)
    )
    coarse = _luma(downscale(small, max(1, min(small.width, small.height) // 16)))
    return Look(
        spread, entropy, buckets.most_common(1)[0][1] / count, _difference_hash(luma, small.width, small.height), coarse
    )


def distance(a: int, b: int) -> int:
    """How many of the 64 fingerprint bits differ."""
    return (a ^ b).bit_count()


def mean_difference(a: bytes, b: bytes) -> float:
    """The average brightness difference (0 to 255) between two grids; pictures of different sizes cannot be compared (255)."""
    if len(a) != len(b) or not a:
        return 255.0
    return sum(abs(x - y) for x, y in zip(a, b, strict=True)) / len(a)


# -------------------------------------------------------------------------------------- contact sheet
_DIGITS = {
    "0": ("111", "101", "101", "101", "111"),
    "1": ("010", "110", "010", "010", "111"),
    "2": ("111", "001", "111", "100", "111"),
    "3": ("111", "001", "111", "001", "111"),
    "4": ("101", "101", "111", "001", "001"),
    "5": ("111", "100", "111", "001", "111"),
    "6": ("111", "100", "111", "101", "111"),
    "7": ("111", "001", "001", "001", "001"),
    "8": ("111", "101", "111", "101", "111"),
    "9": ("111", "101", "111", "001", "111"),
}


def label(number: int, scale: int = 5) -> Raster:
    """A white box with the number in black, in a 3 x 5 dot font: a model reads a printed page number far more reliably than it counts cells."""
    glyphs = [_DIGITS[d] for d in str(number)]
    pad = scale
    width = pad * 2 + len(glyphs) * 3 * scale + (len(glyphs) - 1) * scale
    height = pad * 2 + 5 * scale
    box = bytearray(b"\xff" * (width * height * 3))

    def fill(x0: int, y0: int, x1: int, y1: int) -> None:
        for y in range(y0, y1):
            box[(y * width + x0) * 3 : (y * width + x1) * 3] = b"\x00" * ((x1 - x0) * 3)

    fill(0, 0, width, 1), fill(0, height - 1, width, height), fill(0, 0, 1, height), fill(width - 1, 0, width, height)
    for g, glyph in enumerate(glyphs):
        left = pad + g * 4 * scale
        for row, bits in enumerate(glyph):
            for col, bit in enumerate(bits):
                if bit == "1":
                    fill(left + col * scale, pad + row * scale, left + (col + 1) * scale, pad + (row + 1) * scale)
    return Raster(width, height, bytes(box))


def contact_sheet(cells: list[Raster], cell: int, columns: int, labels: list[int] | None = None) -> Raster:
    """The pictures side by side in reading order (left to right, top to bottom), each fitted to a ``cell`` square on white, each with its
    number (``labels``, in the same order) printed in the top-left corner."""
    rows = math.ceil(len(cells) / columns)
    width, height = columns * cell, rows * cell
    sheet = bytearray(b"\xff" * (width * height * 3))

    def paste(picture: Raster, left: int, top: int) -> None:
        for y in range(picture.height):
            start = ((top + y) * width + left) * 3
            sheet[start : start + picture.width * 3] = picture.pixels[
                y * picture.width * 3 : (y + 1) * picture.width * 3
            ]

    for index, picture in enumerate(cells):
        small = fit(picture, cell)
        left, top = (index % columns) * cell, (index // columns) * cell
        paste(small, left + (cell - small.width) // 2, top + (cell - small.height) // 2)
        if labels is not None:
            paste(label(labels[index]), left + 4, top + 4)
    return Raster(width, height, bytes(sheet))
