#!/usr/bin/env python3
"""Make verified Filmkorn Technical RGB v1 copies of legacy Filmkorn PiDNG sequences."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import shutil
import sqlite3
import sys
import tempfile

from filmkorn_dng_profile import EDITS, PROFILE, inspect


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
