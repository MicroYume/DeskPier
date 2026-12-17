"""Synthetic PNG validation only; no screenshots, files, or real image data."""

import base64
import struct
import unittest
import zlib
from binascii import crc32

from gateway.config import UserError
from gateway.workspace.image import validate_png

SIGNATURE = b"\x89PNG\r\n\x1a\n"
PREFIX = "data:image/png;base64,"
LIMIT = 2 * 1024 * 1024


def chunk(kind, payload=b""):
    return struct.pack(">I", len(payload)) + kind + payload + struct.pack(">I", crc32(kind + payload) & 0xFFFFFFFF)


def header(width=2, height=2, color=6, depth=8, compression=0, filtering=0, interlace=0):
    return chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, depth, color, compression, filtering, interlace))


def from_zlib(compressed, *, before=(), after=(), split=False, **dimensions):
    parts = [SIGNATURE, header(**dimensions), *(chunk(kind, data) for kind, data in before)]
    if split:
        middle = len(compressed) // 2
        parts.extend((chunk(b"IDAT", compressed[:middle]), chunk(b"IDAT", compressed[middle:])))
    else:
        parts.append(chunk(b"IDAT", compressed))
    parts.extend(chunk(kind, data) for kind, data in after)
    parts.append(chunk(b"IEND"))
    return b"".join(parts)


def make_png(width=2, height=2, color=6, raw=None, **kwargs):
    if raw is None:
        bytes_per_pixel = {2: 3, 6: 4}.get(color, 1)
        row_bytes = width * bytes_per_pixel
        raw = b"".join(
            bytes([row % 5]) + bytes((row * 31 + column) % 256 for column in range(row_bytes))
            for row in range(height)
        )
    return from_zlib(zlib.compress(raw), width=width, height=height, color=color, **kwargs)


def url(data):
    return PREFIX + base64.b64encode(data).decode("ascii")


def parts(data):
    offset = len(SIGNATURE)
    result = []
    while offset < len(data):
        length = struct.unpack_from(">I", data, offset)[0]
        kind = data[offset + 4:offset + 8]
        payload = data[offset + 8:offset + 8 + length]
        result.append((kind, payload))
        offset += length + 12
    return result


class ImageTests(unittest.TestCase):
    def setUp(self):
        self.messages = set()

    def assert_invalid(self, value):
        with self.assertRaises(UserError) as caught:
            validate_png(value)
        self.messages.add(str(caught.exception))
        self.assertNotIn("PRIVATE", str(caught.exception))

    def test_rgb_and_rgba_round_trip_all_row_filters(self):
        for color in (2, 6):
            with self.subTest(color=color):
                source = make_png(width=3, height=5, color=color, split=True)
                expected_raw = zlib.decompress(b"".join(data for kind, data in parts(source) if kind == b"IDAT"))
                found = validate_png(url(source))
                self.assertEqual(set(found), {"data", "width", "height"})
                self.assertEqual((found["width"], found["height"]), (3, 5))
                self.assertFalse(found["data"].startswith("data:"))
                clean = base64.b64decode(found["data"], validate=True)
                self.assertEqual([kind for kind, _ in parts(clean)], [b"IHDR", b"IDAT", b"IEND"])
                self.assertEqual(zlib.decompress(parts(clean)[1][1]), expected_raw)
                self.assertEqual(validate_png(PREFIX + found["data"]), found)

    def test_exact_binary_limit_and_metadata_are_stripped(self):
        base = make_png(
            width=1,
            height=1,
            color=2,
            before=((b"tEXt", b"title=PRIVATE_TITLE"), (b"pHYs", b"\0" * 9)),
            after=((b"eXIf", b"PRIVATE_EXIF"),),
        )
        filler_size = LIMIT - len(base) - 12
        source = base[:-12] + chunk(b"prVt", b"x" * filler_size) + base[-12:]
        self.assertEqual(len(source), LIMIT)
        found = validate_png(url(source))
        clean = base64.b64decode(found["data"])
        self.assertLess(len(clean), 200)
        self.assertNotIn(b"PRIVATE", clean)
        self.assertEqual([kind for kind, _ in parts(clean)], [b"IHDR", b"IDAT", b"IEND"])
        self.assert_invalid(url(source + b"x"))

    def test_structure_crc_order_and_multiple_images_are_rejected(self):
        valid = make_png(split=True)
        compressed = zlib.compress(b"\0" * 9)
        first, second = compressed[:3], compressed[3:]
        noncontiguous = b"".join(
            (
                SIGNATURE,
                header(width=1, height=1, color=2),
                chunk(b"IDAT", first),
                chunk(b"tEXt", b"between"),
                chunk(b"IDAT", second),
                chunk(b"IEND"),
            )
        )
        damaged = bytearray(valid)
        damaged[-1] ^= 1
        damaged_idat = bytearray(valid)
        idat_type = damaged_idat.index(b"IDAT")
        damaged_idat[idat_type + 4] ^= 1
        private = make_png(after=((b"tEXt", b"PRIVATE_META"),))
        damaged_private = bytearray(private)
        private_type = damaged_private.index(b"tEXt")
        damaged_private[private_type + 4] ^= 1
        cases = {
            "empty": b"",
            "signature": b"not a png" + valid[9:],
            "crc": bytes(damaged),
            "idat_crc": bytes(damaged_idat),
            "removed_chunk_crc": bytes(damaged_private),
            "truncated": valid[:-1],
            "trailing": valid + b"x",
            "multiple_files": valid + valid,
            "missing_iend": valid[:-12],
            "noncontiguous_idat": noncontiguous,
            "no_idat": SIGNATURE + header() + chunk(b"IEND"),
            "duplicate_ihdr": valid[:33] + header() + valid[33:],
            "unknown_critical": valid[:-12] + chunk(b"ABCD", b"bad") + valid[-12:],
            "palette": valid[:-12] + chunk(b"PLTE", b"\0\0\0") + valid[-12:],
            "transparency": valid[:-12] + chunk(b"tRNS", b"\0\0") + valid[-12:],
            "animation_control": valid[:-12] + chunk(b"acTL", b"\0" * 8) + valid[-12:],
            "animation_frame": valid[:-12] + chunk(b"fcTL", b"\0" * 26) + valid[-12:],
            "animation_data": valid[:-12] + chunk(b"fdAT", b"\0" * 4) + valid[-12:],
            "invalid_chunk_name": valid[:-12] + chunk(b"12AB") + valid[-12:],
            "reserved_chunk_bit": valid[:-12] + chunk(b"abcd") + valid[-12:],
            "nonempty_iend": valid[:-12] + chunk(b"IEND", b"x"),
        }
        for name, data in cases.items():
            with self.subTest(name=name):
                self.assert_invalid(url(data))
        self.assertEqual(len(self.messages), 1)

    def test_dimensions_and_non_canvas_formats_are_rejected(self):
        cases = {
            "zero_width": {"width": 0},
            "zero_height": {"height": 0},
            "wide": {"width": 1601},
            "tall": {"height": 1201},
            "16bit": {"depth": 16},
            "gray": {"color": 0},
            "palette": {"color": 3},
            "compression": {"compression": 1},
            "filter_method": {"filtering": 1},
            "interlace": {"interlace": 1},
        }
        for name, dimensions in cases.items():
            with self.subTest(name=name):
                self.assert_invalid(url(make_png(**dimensions)))
        self.assertEqual(len(self.messages), 1)

    def test_exact_decompression_bound_and_filter_bytes(self):
        width, height = 1600, 1200
        raw = b"\0" * ((width * 3 + 1) * height)
        found = validate_png(url(make_png(width=width, height=height, color=2, raw=raw)))
        self.assertEqual((found["width"], found["height"]), (width, height))
        cases = {
            "short": make_png(width=1, height=1, raw=b"\0" * 4),
            "long": make_png(width=1, height=1, raw=b"\0" * 6),
            "zip_bomb": make_png(width=1, height=1, raw=b"\0" * 1_000_000),
            "filter": make_png(width=1, height=1, raw=b"\x05" + b"\0" * 4),
            "not_zlib": from_zlib(b"not zlib", width=1, height=1),
            "zlib_trailing": from_zlib(zlib.compress(b"\0" * 5) + b"extra", width=1, height=1),
            "two_zlib_streams": from_zlib(zlib.compress(b"\0" * 5) * 2, width=1, height=1),
        }
        for name, data in cases.items():
            with self.subTest(name=name):
                self.assert_invalid(url(data))
        self.assertEqual(len(self.messages), 1)

    def test_data_url_contract_and_fixed_errors(self):
        valid = make_png()
        values = [
            None,
            b"data:image/png;base64,AA==",
            "",
            "data:image/jpeg;base64," + base64.b64encode(valid).decode("ascii"),
            PREFIX + "not base64!",
            PREFIX + base64.b64encode(valid).decode("ascii") + "\n",
            PREFIX,
            PREFIX + base64.b64encode(b"plain text").decode("ascii"),
        ]
        for value in values:
            with self.subTest(value=repr(value)[:60]):
                self.assert_invalid(value)
        self.assertEqual(len(self.messages), 1)


if __name__ == "__main__":
    unittest.main()
