"""Receive a batch on USB or over SSH. Runs in a private process on either machine."""

import base64
import ctypes
import errno
import json
import os
from pathlib import Path
import re
import shutil
import signal
import stat
import struct
import subprocess
import sys
import tempfile
import uuid

MARKER = ".filmkorn-roll"
ROLL = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2} at [0-9]{2}_[0-9]{2}_[0-9]{2}(?: \([0-9]+\))? @[24]K")
FRAME = re.compile(r"[0-9]{8}\.dng")
PART_SIZE = 10_000
LOG = re.compile(r"scan-log-[0-9]{8}-[0-9]{4}\.zip")


class Conflict(Exception):
    """The queue and destination disagree. Keep the originals for inspection."""


def frame_part(filename):
    # Frame zero is the optional empty gate. It takes no picture slot.
    return (max(1, int(filename[:8])) - 1) // PART_SIZE + 1


def clip_prefix(roll_id, part):
    # Narrow Resolve thumbnails show only the first eight characters.
    # Keep the remaining roll digits after the part to distinguish similar rolls.
    code = base64.b32encode(bytes.fromhex(roll_id))[:6].decode("ascii")
    return f"R{code[:3]}-P{part:02d}_{code[3:]}_"


def _marker(folder):
    try:
        with open(folder / MARKER, "rb", opener=_open_regular) as marker:
            data = marker.read(1025)
        if re.fullmatch(b"[0-9a-f]{32}", data):
            return data.decode("ascii"), None
        if data.startswith(b"{") and len(data) <= 1024:
            record = json.loads(data)
            if (re.fullmatch("[0-9a-f]{32}", str(record.get("id", "")))
                    and isinstance(record.get("target"), str) and record["target"]):
                return record["id"], record["target"]
    except ValueError:
        pass
    except OSError as exc:
        if exc.errno not in (errno.ENOENT, errno.ELOOP):
            raise
    raise Conflict(f"Missing or invalid roll ID in {folder}")


def identity(folder):
    return _marker(folder)[0]


def queued_target(folder):
    target = _marker(folder)[1]
    if not target:
        raise Conflict(f"Missing destination for {folder}")
    return target


def usb_volume(root):
    # The helper checks the unmounted partition and records this specific mount.
    with open("/run/filmkorn-usb.checked") as proof:
        fields = proof.read().split()
    fd = os.open(root, os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        info = Path(f"/proc/self/fdinfo/{fd}").read_text()
        mount = re.search(r"^mnt_id:\s*([0-9]+)$", info, re.MULTILINE)
        if (len(fields) != 2 or not mount or mount[1] != fields[0]
                or not re.fullmatch("[a-fA-F0-9-]+", fields[1])):
            raise OSError("USB filesystem check required")
        return fields[1]
    finally:
        os.close(fd)


def check_space(required):
    info = os.statvfs(".")
    if info.f_bavail * info.f_frsize < required:
        raise OSError(errno.ENOSPC, "Not enough space on the scan destination")


def destination_id(root, usb):
    info = os.stat(".")
    if not os.path.samestat(info, os.stat(root)):
        raise Conflict("The destination changed while opening it")
    if usb:
        if not os.path.ismount(root):
            raise OSError("USB drive disconnected")
        volume = usb_volume(".")
        # exFAT inode numbers can change on remount. The roll ID identifies the folder.
        return "usb:" + volume
    parts = Path(root).parts
    if parts[:2] == ("/", "Volumes") and not Path(*parts[:3]).is_mount():
        raise OSError("The Mac drive is not mounted")
    if sys.platform == "darwin":
        # getattrlist returns the volume UUID without starting diskutil for each batch.
        attrs = struct.pack("=HHIIIII", 5, 0, 0, 0x80040000, 0, 0, 0)
        buf = ctypes.create_string_buffer(20)
        if ctypes.CDLL(None).getattrlist(b".", attrs, buf, len(buf), 0) != 0 or not any(buf.raw[4:]):
            raise OSError("Cannot identify the Mac volume")
        volume = buf.raw[4:].hex()
    else:
        volume = str(info.st_dev)
    return f"net:{volume}:{info.st_ino}"


def _open_regular(path, flags):
    fd = os.open(path, flags | os.O_NOFOLLOW | os.O_NONBLOCK)
    if not stat.S_ISREG(os.fstat(fd).st_mode):
        os.close(fd)
        raise Conflict(f"Expected a regular file at {path}")
    return fd


def reserve(name, roll_id):
    stem, resolution = name.rsplit(" ", 1)
    candidate = name
    number = 1
    while True:
        try:
            os.mkdir(candidate)
            break
        except FileExistsError:
            number += 1
            candidate = f"{stem} ({number}) {resolution}"
    # A crash can leave an empty reservation. Never adopt an existing directory.
    _enter(candidate)
    with open(MARKER, "xb") as marker:
        marker.write(roll_id.encode("ascii"))
    return candidate


def _enter(name):
    fd = os.open(name, os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fchdir(fd)
    finally:
        os.close(fd)


def _check_roll(root, name, roll_id, part=None):
    roll = Path("..") if part else Path(".")
    try:
        if (not os.path.samestat(roll.stat(), os.lstat(os.path.join(root, name)))
                or os.stat(".").st_dev != os.stat(root).st_dev
                or _marker(roll) != (roll_id, None)):
            raise Conflict(f"Different roll at {name}")
        if part and (not os.path.samestat(os.stat("."), (roll / part).lstat())
                     or _marker(Path(".")) != (_part_id(roll_id, part), None)):
            raise Conflict(f"Different folder at {name}/{part}")
    except FileNotFoundError as exc:
        raise Conflict(f"Missing roll at {name}") from exc


def _part_id(roll_id, part):
    return uuid.uuid5(uuid.UUID(hex=roll_id), part).hex


def _enter_part(roll_id, number, files):
    part = f"Part {number:02d}"
    first = (number - 1) * PART_SIZE + 1
    # Only the first batch can start a part. Publish the marker and directory
    # together so an interrupted transfer can't leave an unmarked part.
    if f"{first:08d}.dng" in files or (number == 1 and "00000000.dng" in files):
        with tempfile.TemporaryDirectory(dir=".", prefix=".filmkorn-") as stage:
            new = Path(stage) / part
            new.mkdir()
            (new / MARKER).write_text(_part_id(roll_id, part))
            try:
                _rename_exclusive(new, part)
            except FileExistsError:
                pass  # A retry must pass the same ID checks as any other batch.
    try:
        _enter(part)
    except OSError as exc:
        if exc.errno not in (errno.ENOENT, errno.ENOTDIR, errno.ELOOP):
            raise
        raise Conflict(f"Missing or invalid folder at {part}") from exc
    return part


def _rename_exclusive(source, name):
    # exFAT has no hard links. Both operations fail atomically if the name exists.
    libc = ctypes.CDLL(None, use_errno=True)
    src, dst = os.fsencode(source), os.fsencode(name)
    if sys.platform == "darwin":
        result = libc.renamex_np(src, dst, 4)  # RENAME_EXCL
    else:
        result = libc.renameat2(-100, src, -100, dst, 1)  # AT_FDCWD, RENAME_NOREPLACE
    if result:
        error = ctypes.get_errno()
        raise OSError(error, os.strerror(error), name)


def _publish(source, name):
    try:
        _rename_exclusive(source, name)
        return
    except FileExistsError:
        pass

    # A lost acknowledgement can leave two complete copies of the same frame.
    if not stat.S_ISREG(os.lstat(name).st_mode):
        raise Conflict(f"Unexpected file at {name}")
    with source.open("rb") as new, open(name, "rb", opener=_open_regular) as old:
        before = os.fstat(old.fileno())
        while True:
            data = new.read(1024 * 1024)
            if data != old.read(1024 * 1024):
                raise Conflict(f"Different contents at {name}")
            if not data:
                break
        after = os.lstat(name)
        if (not os.path.samestat(before, after) or before.st_size != after.st_size
                or before.st_mtime_ns != after.st_mtime_ns):
            raise Conflict(f"File changed during comparison at {name}")


def _publish_log(source):
    filename = source.name
    number = 1
    while True:
        try:
            _publish(source, filename)
            return
        except Conflict:
            number += 1
            filename = f"{source.stem} ({number}).zip"


def probe_mac(root, expected, writable):
    """Check the same volume and folder as a new roll before testing writes."""
    parts = Path(root).parts
    try:
        if parts[:2] == ("/", "Volumes") and not Path(*parts[:3]).is_mount():
            return "mac-drive-missing"
        _enter(root)
        actual = destination_id(root, False)
        if expected and actual != expected:
            return "mac-folder-changed"
        check_space(64 * 1024**2)
        if writable:
            with tempfile.TemporaryFile(dir=".") as probe:
                probe.write(b"test")
        elif not os.access(".", os.W_OK):
            return "mac-write-failed"
    except (FileNotFoundError, NotADirectoryError):
        return "mac-folder-missing"
    except Conflict:
        return "mac-folder-changed"
    except OSError as exc:
        if exc.errno in (errno.ENOSPC, errno.EDQUOT):
            return "mac-full"
        if exc.errno in (errno.EACCES, errno.EPERM, errno.EROFS):
            return "mac-write-failed"
        raise
    return "ready"


def receive(request, args):
    root, name, roll_id = request["root"], request["name"], request["id"]
    if not os.path.isabs(root):
        raise ValueError("Expected an absolute destination")
    if request["action"] == "probe" and not request["usb"]:
        print(probe_mac(root, request.get("target"), request["writable"]))
        return
    _enter(root)
    target = destination_id(root, request["usb"])
    if request.get("target") and request["target"] != target:
        raise Conflict("Reconnect the original drive and scan folder")
    if request["action"] == "identify":
        print(target)
        return
    if name:
        if not ROLL.fullmatch(name) or not re.fullmatch("[0-9a-f]{32}", roll_id):
            raise ValueError("Invalid roll")
        if request["action"] == "reserve":
            check_space(64 * 1024**2)
            reserved = reserve(name, roll_id)
            _check_roll(root, reserved, roll_id)
            if not request["usb"]:
                target += f":{os.stat('.').st_ino}"
            print(json.dumps([reserved, target]))
            return
        try:
            _enter(name)
        except (FileNotFoundError, NotADirectoryError) as exc:
            raise Conflict(f"Missing roll at {name}") from exc
        _check_roll(root, name, roll_id)
        if not request["usb"] and str(os.stat(".").st_ino) != request.get("roll_inode"):
            raise Conflict("The reserved roll folder has been replaced")

    files = request["files"]
    pattern = FRAME if name else LOG
    if request["action"] != "receive" or not files or not all(pattern.fullmatch(p) for p in files):
        raise ValueError("Invalid batch")
    check_space(sum(files.values()) + 4 * 1024**2)
    if name:
        number = request["part"]
        if any(frame_part(filename) != number for filename in files):
            raise ValueError("Wrong part for this batch")
        prefix = clip_prefix(roll_id, number)
        part = _enter_part(roll_id, number, files)
        _check_roll(root, name, roll_id, part)
    # Keep the working directory on this mount, even across a lazy unmount.
    stage = Path(".filmkorn-" + uuid.uuid4().hex)
    stage.mkdir(mode=0o700)
    try:
        if request["usb"]:
            args = ["-tW", "--", *[os.path.join(request["source"], p) for p in files], "."]
        subprocess.run([request["rsync"], *args], cwd=stage, check=True)
        if name:
            _check_roll(root, name, roll_id, part)
        for filename, size in files.items():
            source = stage / filename
            info = source.lstat()
            if not stat.S_ISREG(info.st_mode) or info.st_size != size:
                raise OSError(f"Incomplete transfer of {filename}")
            if name:
                _publish(source, prefix + filename)
            else:
                # The log exporter uses minute precision. Two exports in one
                # minute must never block the next scan.
                _publish_log(source)
        if name:
            _check_roll(root, name, roll_id, part)
    finally:
        shutil.rmtree(stage)
    # stdout carries the rsync protocol. The sender needs a separate positive
    # acknowledgement because the remote rsync can exit before publication.
    print("published " + request["batch"], file=sys.stderr)


def _interrupted(signum, frame):
    # Let the receive block remove its staging directory on service stop.
    raise SystemExit(128 + signum)


if __name__ == "__main__":
    signal.signal(signal.SIGTERM, _interrupted)
    signal.signal(signal.SIGHUP, _interrupted)
    request = json.loads(sys.argv[1])
    try:
        receive(request, sys.argv[2:])
    except OSError as exc:
        sys.exit(f"Destination unavailable. {exc}")
    except Conflict as exc:
        print(f"conflict {request.get('batch', '')} {exc}", file=sys.stderr)
        sys.exit(1)
