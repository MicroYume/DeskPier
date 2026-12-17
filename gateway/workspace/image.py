"""Validate and strip user-selected canvas PNG data without reading any external data."""

import base64
import struct
import zlib
from binascii import crc32

from ..config import UserError

SIGNATURE = b"\x89PNG\r\n\x1a\n"
PREFIX = "data:image/png;base64,"
BINARY_LIMIT = 2 * 1024 * 1024
ENCODED_LIMIT = 4 * ((BINARY_LIMIT + 2) // 3)
WIDTH_LIMIT = 1600
HEIGHT_LIMIT = 1200
CHUNK_LIMIT = 4096
ERROR = "图片格式不受支持或已损坏。"
FORBIDDEN = {b"tRNS", b"acTL", b"fcTL", b"fdAT"}


def _chunk(kind, payload=b""):
    checksum = crc32(payload, crc32(kind)) & 0xFFFFFFFF
    return struct.pack(">I", len(payload)) + kind + payload + struct.pack(">I", checksum)


def _validate(value):
    if not isinstance(value, str) or not value.startswith(PREFIX):
        raise ValueError("Not a canvas PNG data URL")
    encoded = value[len(PREFIX):]
    if len(encoded) > ENCODED_LIMIT:
        raise ValueError("Encoded PNG is too large")
    data = base64.b64decode(encoded, validate=True)
    if len(data) > BINARY_LIMIT or not data.startswith(SIGNATURE):
        raise ValueError("Invalid PNG size or signature")

    offset = len(SIGNATURE)
    ihdr = None
    dimensions = None
    compressed_parts = []
    idat_finished = False
    count = 0
    while offset < len(data):
        if count >= CHUNK_LIMIT or len(data) - offset < 12:
            raise ValueError("Invalid PNG chunk structure")
        count += 1
        length = struct.unpack_from(">I", data, offset)[0]
        if length > len(data) - offset - 12:
            raise ValueError("Truncated PNG chunk")
        kind = data[offset + 4:offset + 8]
        payload = data[offset + 8:offset + 8 + length]
        expected_crc = struct.unpack_from(">I", data, offset + 8 + length)[0]
        actual_crc = crc32(payload, crc32(kind)) & 0xFFFFFFFF
        if not kind.isalpha() or kind[2] & 32 or actual_crc != expected_crc:
            raise ValueError("Invalid PNG chunk name or CRC")
        offset += length + 12

        if ihdr is None:
            if kind != b"IHDR" or len(payload) != 13:
                raise ValueError("IHDR must be first")
            dimensions = struct.unpack(">IIBBBBB", payload)
            width, height, depth, color, compression, filtering, interlace = dimensions
            if (
                not 1 <= width <= WIDTH_LIMIT
                or not 1 <= height <= HEIGHT_LIMIT
                or depth != 8
                or color not in (2, 6)
                or compression != 0
                or filtering != 0
                or interlace != 0
            ):
                raise ValueError("Unsupported canvas PNG format")
            ihdr = payload
            continue
        if kind == b"IHDR":
            raise ValueError("Duplicate IHDR")
        if kind == b"IEND":
            if payload or not compressed_parts or offset != len(data):
                raise ValueError("Invalid IEND or trailing data")
            break
        if kind == b"IDAT":
            if idat_finished:
                raise ValueError("IDAT chunks must be consecutive")
            compressed_parts.append(payload)
            continue
        if compressed_parts:
            idat_finished = True
        if kind in FORBIDDEN or not kind[0] & 32:
            raise ValueError("Unsupported critical or multi-image PNG chunk")

    else:
        raise ValueError("Missing IEND")

    width, height, _, color, _, _, _ = dimensions
    row_bytes = width * (3 if color == 2 else 4)
    expected = (row_bytes + 1) * height
    compressed = b"".join(compressed_parts)
    decoder = zlib.decompressobj()
    scanlines = decoder.decompress(compressed, expected + 1)
    if len(scanlines) > expected:
        raise ValueError("PNG expands beyond its exact scanline size")
    scanlines += decoder.flush(expected + 1 - len(scanlines))
    if (
        len(scanlines) != expected
        or not decoder.eof
        or decoder.unused_data
        or decoder.unconsumed_tail
    ):
        raise ValueError("Invalid compressed PNG stream")
    stride = row_bytes + 1
    for row in range(height):
        if scanlines[row * stride] > 4:
            raise ValueError("Invalid PNG row filter")

    clean = SIGNATURE + _chunk(b"IHDR", ihdr) + _chunk(b"IDAT", compressed) + _chunk(b"IEND")
    return {
        "data": base64.b64encode(clean).decode("ascii"),
        "width": width,
        "height": height,
    }


def validate_png(value):
    """Return a metadata-free RGB/RGBA PNG, or one fixed safe error for every invalid input."""
    try:
        return _validate(value)
    except Exception:
        raise UserError(ERROR) from None
