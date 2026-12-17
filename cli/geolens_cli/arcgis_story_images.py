# SPDX-License-Identifier: Apache-2.0
"""Story images as the GeoLens stories API takes them.

Hand-maintained, standard library only. GeoLens takes PNG, JPEG and WebP, so
a GIF is sent as a PNG of its first frame. The decoder reads one frame,
refuses a canvas over the PNG pixel cap the server applies, and never reads
past the data it was given.
"""

from __future__ import annotations

import struct
import zlib

# The server refuses a PNG over this many pixels (backend stories/images.py).
MAX_PIXELS = 12_000_000
_MAX_CODES = 4096


def image_format(data: bytes) -> str | None:
    """``png``, ``jpeg``, ``webp`` or ``gif`` from the leading bytes, else None."""
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "png"
    if data.startswith(b"\xff\xd8\xff"):
        return "jpeg"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "webp"
    if data[:6] in (b"GIF87a", b"GIF89a"):
        return "gif"
    return None


class _Reader:
    def __init__(self, data: bytes) -> None:
        self.data = data
        self.pos = 0

    def take(self, size: int) -> bytes:
        if self.pos + size > len(self.data):
            raise ValueError("truncated GIF")
        chunk = self.data[self.pos : self.pos + size]
        self.pos += size
        return chunk

    def byte(self) -> int:
        return self.take(1)[0]

    def sub_blocks(self) -> bytes:
        parts = []
        while size := self.byte():
            parts.append(self.take(size))
        return b"".join(parts)


def _lzw(data: bytes, min_size: int, count: int) -> bytes:
    """The first *count* color indexes of a GIF image's LZW data."""
    if not 2 <= min_size <= 8:
        raise ValueError("bad LZW code size")
    clear, end = 1 << min_size, (1 << min_size) + 1
    base = [bytes([i]) for i in range(clear)] + [b"", b""]
    table = list(base)
    size = min_size + 1
    out = bytearray()
    prev: bytes | None = None
    bits = nbits = idle = 0
    for byte in data:
        bits |= byte << nbits
        nbits += 8
        while nbits >= size:
            code = bits & ((1 << size) - 1)
            bits >>= size
            nbits -= size
            if code == clear:
                # Clear codes write nothing, so a run of them bounds no work.
                idle += 1
                if idle > _MAX_CODES:
                    raise ValueError("bad LZW data")
                table, size, prev = list(base), min_size + 1, None
                continue
            idle = 0
            if code == end:
                return bytes(out[:count])
            if code < len(table):
                entry = table[code]
                if prev is not None and len(table) < _MAX_CODES:
                    table.append(prev + entry[:1])
            elif code == len(table) and prev is not None:
                entry = prev + prev[:1]
                if len(table) < _MAX_CODES:
                    table.append(entry)
            else:
                raise ValueError("bad LZW code")
            out += entry
            prev = entry
            if len(table) == 1 << size and size < 12:
                size += 1
            if len(out) >= count:
                return bytes(out[:count])
    return bytes(out[:count])


def _deinterlace(pixels: bytes, width: int, height: int) -> bytes:
    rows = [pixels[i * width : (i + 1) * width] for i in range(height)]
    order = [
        *range(0, height, 8),
        *range(4, height, 8),
        *range(2, height, 4),
        *range(1, height, 2),
    ]
    placed = [b""] * height
    for source, target in enumerate(order):
        placed[target] = rows[source]
    return b"".join(placed)


def _chunk(kind: bytes, body: bytes) -> bytes:
    return (
        struct.pack(">I", len(body))
        + kind
        + body
        + struct.pack(">I", zlib.crc32(kind + body) & 0xFFFFFFFF)
    )


def _png(
    width: int, height: int, pixels: bytes, palette: bytes, transparent: int | None
) -> bytes:
    """An 8-bit palette PNG; the palette is padded to 256 colors so a stray
    index still names one."""
    palette = palette.ljust(768, b"\x00")
    rows = b"".join(
        b"\x00" + pixels[y * width : (y + 1) * width] for y in range(height)
    )
    parts = [
        b"\x89PNG\r\n\x1a\n",
        _chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 3, 0, 0, 0)),
        _chunk(b"PLTE", palette),
    ]
    if transparent is not None:
        parts.append(_chunk(b"tRNS", b"\xff" * transparent + b"\x00"))
    parts += [_chunk(b"IDAT", zlib.compress(rows, 6)), _chunk(b"IEND", b"")]
    return b"".join(parts)


def gif_first_frame(data: bytes) -> bytes:
    """A PNG of the GIF's first frame; ``ValueError`` when it can't be read
    or is over ``MAX_PIXELS``."""
    reader = _Reader(data)
    if reader.take(6) not in (b"GIF87a", b"GIF89a"):
        raise ValueError("not a GIF")
    _, _, packed, _, _ = struct.unpack("<HHBBB", reader.take(7))
    palette = reader.take(3 << ((packed & 7) + 1)) if packed & 0x80 else b""
    transparent = None
    while True:
        marker = reader.byte()
        if marker == 0x21:
            label = reader.byte()
            body = reader.sub_blocks()
            if label == 0xF9 and len(body) >= 4 and body[0] & 1:
                transparent = body[3]
        elif marker == 0x2C:
            break
        else:
            raise ValueError("the GIF has no image")
    _, _, width, height, packed = struct.unpack("<HHHHB", reader.take(9))
    if not width or not height or width * height > MAX_PIXELS:
        raise ValueError("the GIF frame is empty or too large")
    if packed & 0x80:
        palette = reader.take(3 << ((packed & 7) + 1))
    min_size = reader.byte()
    pixels = _lzw(reader.sub_blocks(), min_size, width * height)
    if len(pixels) < width * height:
        raise ValueError("the GIF frame holds fewer pixels than it declares")
    if packed & 0x40:
        pixels = _deinterlace(pixels, width, height)
    if not palette:
        palette = b"".join(bytes((i, i, i)) for i in range(256))
    return _png(width, height, pixels, palette, transparent)
