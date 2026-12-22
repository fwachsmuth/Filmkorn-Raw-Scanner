#!/usr/bin/env python3
"""Make verified Filmkorn Technical RGB v1 copies of legacy Filmkorn PiDNG sequences."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import shutil
import sqlite3
import struct
import sys
import tempfile

PROFILE = "Filmkorn Technical RGB v1"
MATRIX = (3240970, -1537383, -498611, -969244, 1875968, 41555, 55630, -203977, 1056972)
EDITS = {
    50721: b"".join(struct.pack("<ii", n, 1000000) for n in MATRIX),
    50728: struct.pack("<II", 1, 1) * 3,
    50936: PROFILE.encode("ascii") + b"\0",
}
# Single raw IFD emitted by the supported 2K/4K PiDNG writer.
LAYOUT = {
    254: (4, 1), 256: (4, 1), 257: (4, 1), 258: (3, 1), 259: (3, 1), 262: (3, 1),
    271: (2, 12), 272: (2, 7), 273: (4, 1), 274: (3, 1), 277: (3, 1), 279: (4, 1),
    305: (2, 6), 339: (3, 1), 33421: (3, 2), 33422: (1, 4), 33434: (5, 1), 34855: (3, 1),
    50706: (1, 4), 50707: (1, 4), 50713: (3, 2), 50714: (3, 4), 50717: (3, 1),
    50721: (10, 9), 50723: (10, 9), 50724: (10, 9), 50728: (5, 3), 50730: (10, 1),
    50778: (3, 1), 50781: (1, None), 50936: (2, 26), 50941: (4, 1),
}
UNITS = {1: 1, 2: 1, 3: 2, 4: 4, 5: 8, 10: 8}
IDENTITY = b"".join(struct.pack("<ii", int(i in (0, 4, 8)), 1) for i in range(9))
EXPECTED = {
    254: bytes(4), 258: struct.pack("<H", 12), 259: struct.pack("<H", 1),
    262: struct.pack("<H", 32803), 271: b"RaspberryPi\0", 272: b"imx477\0",
    274: b"\x01\0", 277: b"\x01\0", 305: b"PiDNG\0", 339: b"\x01\0",
    33421: b"\x02\0\x02\0", 33422: b"\x01\0\x02\x01",
    50706: b"\x01\x04\0\0", 50707: b"\x01\0\0\0", 50713: b"\x02\0\x02\0",
    50714: struct.pack("<4H", 256, 256, 256, 256), 50717: struct.pack("<H", 4095),
    50723: IDENTITY, 50724: IDENTITY, 50730: struct.pack("<ii", 1, 1),
    50778: struct.pack("<H", 21), 50936: b"PiDNG / PiCamera2 Profile\0",
}


def inspect(header, size):
    if header[:4] != b"II\x2a\0" or len(header) < 10:
        raise ValueError("expected little-endian classic TIFF")
    ifd, = struct.unpack_from("<I", header, 4)
    if not 8 <= ifd <= len(header)-2:
        raise ValueError("unsupported IFD location")
    count, = struct.unpack_from("<H", header, ifd)
    end = ifd + 2 + count*12 + 4
    if end > len(header) or header[end-4:end] != bytes(4):
        raise ValueError("unsupported or incomplete IFD chain")
    fields, locations = {}, {}
    spans = [(0, 8), (ifd, end)]
    for i in range(count):
        entry = ifd + 2 + i*12
        tag, kind, n, pointer = struct.unpack_from("<HHII", header, entry)
        if tag == 700:
            raise ValueError("embedded XMP requires separate review")
        if tag in fields:
            raise ValueError(f"duplicate TIFF tag {tag}")
        if tag not in LAYOUT:
            raise ValueError(f"unsupported TIFF tag {tag} (0x{tag:04x})")
        expected_kind, expected_n = LAYOUT[tag]
        count_ok = n == expected_n if expected_n is not None else 1 <= n <= 16
        if kind != expected_kind or not count_ok:
            raise ValueError(f"unsupported encoding for tag {tag}")
        length = n*UNITS[kind]
        pos = pointer if length > 4 else entry+8
        if pos+length > len(header):
            raise ValueError(f"tag {tag} outside supported header")
        if length > 4:
            spans.append((pos, pos+length))
        fields[tag] = header[pos:pos+length]
        locations[tag] = pos
    if fields.keys() != LAYOUT.keys():
        raise ValueError(f"missing TIFF tags {sorted(LAYOUT.keys()-fields.keys())}")
    for tag, value in EXPECTED.items():
        if fields[tag] != value:
            raise ValueError(f"unsupported value for tag {tag}")
    for tag, fmt in ((50721, "<ii"), (50728, "<II"), (33434, "<II")):
        for a, b in struct.iter_unpack(fmt, fields[tag]):
            if b <= 0 or (tag == 50728 and a == 0):
                raise ValueError(f"invalid rational in tag {tag}")
    width, height, strip, length = (int.from_bytes(fields[t], "little") for t in (256, 257, 273, 279))
    if (width, height) not in ((4056, 3040), (2028, 1520)) or length != width*height*3//2:
        raise ValueError("unsupported geometry or raw strip size")
    spans.sort()
    if any(b > c for (_, b), (c, _) in zip(spans, spans[1:])) or spans[-1][1] > strip:
        raise ValueError("overlapping TIFF fields or raw strip")
    if strip > len(header) or strip + length != size:
        raise ValueError("raw strip does not cover the expected file extent")
    return (width, height), strip, {tag: locations[tag] for tag in EDITS}


def inventory(source):
    frames = []
    geometry = None
    for p in sorted(source.iterdir()):
        if p.suffix.lower() == ".xmp":
            raise ValueError(f"development sidecar requires separate review: {p.name}")
        if p.suffix.lower() != ".dng" or p.name.startswith("._"):
            continue
        if p.is_symlink() or not p.is_file():
            raise ValueError(f"expected regular DNG: {p}")
        size = p.stat().st_size
        with p.open("rb") as f:
            try:
                shape, _, _ = inspect(f.read(4096), size)
            except ValueError as exc:
                raise ValueError(f"{p.name}: {exc}") from exc
        if geometry and geometry != shape:
            raise ValueError(f"mixed capture geometries at {p.name}")
        geometry = shape
        frames.append((p, size))
    if not frames:
        raise ValueError("no DNG frames found")
    if len({p.name.casefold() for p, _ in frames}) != len(frames):
        raise ValueError("case-insensitive filename collision")
    return frames, geometry


def digest(data):
    return hashlib.sha256(data).hexdigest()


def file_digest(path):
    h = hashlib.sha256()
    with path.open("rb") as f:
        for block in iter(lambda: f.read(1024*1024), b""):
            h.update(block)
    return h.hexdigest()


def convert_frame(db, src, size, target):
    # A writer transaction also serializes concurrent converters for this folder.
    with db:
        db.execute("BEGIN IMMEDIATE")
        row = db.execute("SELECT source_sha256, output_sha256 FROM frames WHERE name=?",
                         (src.name,)).fetchone()
        data = src.read_bytes()
        if len(data) != size:
            raise ValueError("source size changed since preflight")
        _, strip, offsets = inspect(data[:4096], size)
        original = digest(data)
        if row and row[0] != original:
            raise ValueError("source changed since the previous run")
        if target.is_symlink():
            raise ValueError("refusing symlink output")
        header = bytearray(data[:strip])
        before = {}
        for tag, payload in EDITS.items():
            pos = offsets[tag]
            before[tag] = header[pos:pos+len(payload)].hex()
            header[pos:pos+len(payload)] = payload
        raw = memoryview(data)[strip:]
        h = hashlib.sha256(header)
        h.update(raw)
        expected = h.hexdigest()
        if row and row[1] != expected:
            raise ValueError("manifest disagrees with computed derivative")
        if target.exists():
            # A crash can publish a verified frame before the SQLite commit.
            if not target.is_file() or file_digest(target) != expected:
                raise ValueError("existing derivative failed checksum; refusing overwrite")
            if row:
                return
        else:
            tmp = tempfile.NamedTemporaryFile(dir=target.parent, suffix=".part", delete=False)
            stage = Path(tmp.name)
            try:
                with tmp:
                    tmp.write(header)
                    tmp.write(raw)
                if file_digest(stage) != expected:
                    raise ValueError("written derivative differs from expected bytes")
                os.replace(stage, target)
            finally:
                stage.unlink(missing_ok=True)
        if not row:
            db.execute("INSERT INTO frames VALUES (?,?,?,?,?,?,?,?)",
                       (src.name, size, original, expected, digest(raw), strip,
                        json.dumps(offsets, sort_keys=True), json.dumps(before, sort_keys=True)))


def convert(source, dest, frames, geometry):
    if source == dest or source in dest.parents or dest in source.parents:
        raise ValueError("choose a separate destination outside the source tree")
    dest.mkdir(parents=True, exist_ok=True)
    manifest = dest/"manifest.sqlite3"
    media = dest/"frames"
    if manifest.is_symlink() or media.is_symlink():
        raise ValueError("refusing symlink manifest or frames directory")
    if not manifest.exists() and any(dest.iterdir()):
        raise ValueError("destination must be empty or belong to an earlier run")
    identity = (PROFILE, str(source), digest(json.dumps([p.name for p, _ in frames]).encode()))
    db = sqlite3.connect(manifest, timeout=60)
    try:
        with db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("CREATE TABLE IF NOT EXISTS roll(profile TEXT, source TEXT, names_sha256 TEXT)")
            db.execute("""CREATE TABLE IF NOT EXISTS frames(name TEXT PRIMARY KEY, bytes INTEGER,
                source_sha256 TEXT, output_sha256 TEXT, raw_sha256 TEXT, strip_offset INTEGER,
                patch_offsets_json TEXT, original_tag_bytes_json TEXT)""")
            stored = db.execute("SELECT * FROM roll").fetchall()
            if stored and stored != [identity]:
                raise ValueError("manifest belongs to a different source, frame list or profile")
            if not stored:
                db.execute("INSERT INTO roll VALUES (?,?,?)", identity)
        media.mkdir(exist_ok=True)
        names = {p.name for p, _ in frames}
        if any(p.suffix.lower() == ".dng" and p.name not in names for p in media.iterdir()):
            raise ValueError("unexpected DNG in destination sequence")
        missing = sum(size for p, size in frames if not (media/p.name).exists())
        if shutil.disk_usage(dest).free < missing:
            raise ValueError(f"insufficient free space for {missing:,} bytes")
        for i, (p, size) in enumerate(frames, 1):
            try:
                convert_frame(db, p, size, media/p.name)
            except (ValueError, OSError) as exc:
                raise ValueError(f"{p.name}: {exc}") from exc
            if i == 1 or i % 200 == 0 or i == len(frames):
                print(f"Verified {i}/{len(frames)}", flush=True)
    finally:
        db.close()
    print(f"Complete: {geometry[0]} x {geometry[1]}, {len(frames)} frames in {media}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path, help="legacy 2K or 4K IMX477 PiDNG sequence folder")
    parser.add_argument("destination", type=Path, nargs="?",
                        help="new output folder, or the same folder to resume")
    parser.add_argument("--check", action="store_true",
                        help="inspect all frame headers without writing anything")
    args = parser.parse_args()
    if not args.check and not args.destination:
        parser.error("provide a destination or use --check")
    source = args.source.resolve(strict=True)
    frames, geometry = inventory(source)
    print(f"Eligible: {len(frames)} DNGs, {sum(n for _,n in frames):,} bytes", flush=True)
    if not args.check:
        convert(source, args.destination.resolve(), frames, geometry)


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, sqlite3.Error) as exc:
        sys.exit(f"Conversion stopped: {exc}")
