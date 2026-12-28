"""Round-trip and recovery checks for the standalone legacy scan converter."""
import hashlib
from pathlib import Path
import sqlite3
import struct
import subprocess
import sys
import tempfile
import unittest

TOOL = Path(__file__).resolve().parents[1] / "tools" / "filmkorn_dng_normalize.py"


def fixture(*, model=None, uid=bytes(range(16))):
    # Build a synthetic single-strip frame with deliberately nonstandard offsets.
    # No camera footage, acquisition IDs or filesystem paths are required.
    fields = {}
    formats = {1: "B", 3: "H", 4: "I", 5: "II", 10: "ii"}

    def put(tag, kind, *numbers):
        if kind == 2:
            payload = numbers[0].encode("ascii") + b"\0"
            count = len(payload)
        else:
            count = len(numbers) // len(formats[kind])
            payload = struct.pack("<" + formats[kind] * count, *numbers)
        fields[tag] = (kind, count, payload)

    for t, v in [(254, 0), (256, 2028), (257, 1520), (273, 4096), (279, 2028*1520*3//2), (50941, 3)]:
        put(t, 4, v)
    for t, v in [(258, 12), (259, 1), (262, 32803), (274, 1), (277, 1), (339, 1),
                 (34855, 100), (50717, 4095), (50778, 21)]:
        put(t, 3, v)
    for t, v in [(271, "RaspberryPi"), (272, "imx477"), (305, "PiDNG"), (50936, "PiDNG / PiCamera2 Profile")]:
        put(t, 2, v)
    put(33421, 3, 2, 2)
    put(33422, 1, 1, 0, 2, 1)
    put(33434, 5, 1, 48)
    put(50706, 1, 1, 4, 0, 0)
    put(50707, 1, 1, 0, 0, 0)
    if model is not None:
        put(50708, 2, model)
    put(50713, 3, 2, 2)
    put(50714, 3, 256, 256, 256, 256)
    for tag in [50721, 50723, 50724]:
        put(tag, 10, *(v for i in range(9) for v in (int(i % 4 == 0), 1)))
    put(50728, 5, 2, 3, 1, 1, 3, 5)
    put(50730, 10, 1, 1)
    put(50781, 1, *uid)

    header = bytearray(4096)
    header[:10] = struct.pack("<2sHIH", b"II", 42, 8, len(fields))
    cursor = 1024
    offsets = {}
    for i, (tag, (kind, count, payload)) in enumerate(sorted(fields.items())):
        at = 10 + 12*i
        struct.pack_into("<HHI", header, at, tag, kind, count)
        if len(payload) <= 4:
            header[at+8:at+8+len(payload)] = payload
        else:
            offsets[tag] = cursor
            struct.pack_into("<I", header, at+8, cursor)
            header[cursor:cursor+len(payload)] = payload
            cursor += len(payload) + 2
    return bytes(header) + bytes.fromhex("123456") * (2028*1520//2), offsets


class Conversion(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.source = self.root / "source"
        self.source.mkdir()
        self.dest = self.root / "converted"
        self.frame = self.source / "00000009.dng"
        self.original, self.offsets = fixture()
        self.frame.write_bytes(self.original)

    def invoke(self, *args, error=None):
        result = subprocess.run([sys.executable, "-B", str(TOOL), str(self.source), *map(str, args)],
                                capture_output=True, text=True)
        if error is None:
            self.assertEqual(result.returncode, 0, result.stderr)
        else:
            self.assertNotEqual(result.returncode, 0)
            self.assertIn(error, result.stderr)

    def test_conversion_and_resume(self):
        self.invoke("--check")
        self.assertFalse(self.dest.exists())
        self.invoke(self.dest)
        out = self.dest / "frames" / self.frame.name
        saved = out.read_bytes()
        restored = bytearray(saved)
        for tag, size in [(50721, 72), (50728, 24), (50936, 26)]:
            p = self.offsets[tag]
            self.assertNotEqual(saved[p:p+size], self.original[p:p+size])
            restored[p:p+size] = self.original[p:p+size]
        self.assertEqual(restored, self.original)
        self.assertEqual(self.frame.read_bytes(), self.original)
        db = sqlite3.connect(self.dest / "manifest.sqlite3")
        try:
            self.assertEqual(db.execute("SELECT source_sha256, output_sha256, raw_sha256 FROM frames").fetchone(),
                             tuple(hashlib.sha256(v).hexdigest() for v in (self.original, saved, saved[4096:])))
        finally:
            db.close()
        mtime = out.stat().st_mtime_ns
        self.invoke(self.dest)
        self.assertEqual(out.stat().st_mtime_ns, mtime)
        out.unlink()
        self.invoke(self.dest)
        self.assertEqual(out.read_bytes(), saved)
        changed = bytearray(self.original)
        changed[-1] ^= 1
        self.frame.write_bytes(changed)
        self.invoke(self.dest, error="source changed")
        self.assertEqual(out.read_bytes(), saved)
        self.frame.write_bytes(self.original)
        out.write_bytes(b"damaged")
        self.invoke(self.dest, error="checksum")
        self.assertEqual(out.read_bytes(), b"damaged")

    def test_incompatible_inputs(self):
        self.invoke(self.source, error="separate destination")
        self.frame.with_suffix(".xmp").touch()
        self.invoke(self.dest, error="sidecar")
        self.frame.with_suffix(".xmp").unlink()
        altered = bytearray(self.original)
        struct.pack_into("<ii", altered, self.offsets[50730], 0, 1)
        self.frame.write_bytes(altered)
        self.invoke(self.dest, error="50730")
        self.frame.write_bytes(self.original[:-1])
        self.invoke(self.dest, error="extent")
        altered = bytearray(self.original)
        count, = struct.unpack_from("<H", altered, 8)
        for i in range(count):
            entry = 10 + 12*i
            if struct.unpack_from("<H", altered, entry)[0] == 50721:
                struct.pack_into("<I", altered, entry+8, self.offsets[50723])
        self.frame.write_bytes(altered)
        self.invoke(self.dest, error="overlapping")
        self.assertFalse(self.dest.exists())


if __name__ == "__main__":
    unittest.main()
