"""Install scanner resources on a mounted drive without touching the scan folders."""

import hashlib
import logging
import os
from pathlib import Path
import shutil
import stat
import secrets
import time
import threading

ROOT = Path(__file__).resolve().parents[1]
USB = Path("/mnt/usb")
MAC = Path("Filmkorn/macOS")
WINDOWS = Path("Filmkorn/Windows")
PAIR = Path("Pair Filmkorn-Scanner (Mac).app")
DNG = Path("Filmkorn DNG Tool")
PARTS = Path("3D-printable Parts")
_lock = threading.Lock()
_last_mount = None
_retry_at = 0.0


def _resources(repo, drive, paired):
    host = repo / "host-computer"
    helper = host / "helper"
    tools = helper / "tools"
    for folder, suffix in ((MAC, "pkg"), (WINDOWS, "msi")):
        name = "Filmkorn Decoder Installer." + suffix
        yield tools / "Filmkorn Decoder" / name, folder / name
    for arch in ("x64", "ARM64", "x86"):
        name = f"Filmkorn DNG Tool (Windows {arch}).exe"
        yield tools / DNG / name, WINDOWS / name
    for item in ("CodeResources", "Info.plist", "MacOS/FilmkornDNG",
                 "Resources/FilmkornDNG.icns", "_CodeSignature/CodeResources"):
        name = Path("Filmkorn DNG Tool.app/Contents") / item
        yield tools / DNG / name, MAC / name

    # Keep an existing pairing app usable on a paired scanner too.
    if not paired or (drive / MAC / PAIR).is_dir() or (drive / PAIR).is_dir():
        for item in ("Info.plist", "MacOS/InstallRemoteScanning", "PkgInfo", "Resources/AppIcon.icns"):
            name = PAIR / "Contents" / item
            yield helper / name, MAC / name
        for item in ("install_remote_scanning.command", "install_remote_scanning.sh",
                     "helper/wired_scanner.py", "helper/pair.sh", "helper/set_scan_destination.sh", "helper/unpair.sh"):
            yield host / item, MAC / PAIR / "Contents/Resources/install" / item

    for source in (repo / PARTS).rglob("*"):
        relative = source.relative_to(repo)
        if source.is_file() and not any(p.startswith(".") or p.endswith("\r") for p in relative.parts):
            yield source, relative


def _digest(path):
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(256 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _destination(drive, relative):
    if relative.is_absolute() or ".." in relative.parts:
        raise ValueError(relative)
    path = drive
    for part in relative.parts:
        path /= part
        if path.is_symlink():
            raise OSError(f"Skipping USB symlink {path}")
    if path.exists() and not path.is_file():
        raise OSError(f"Expected a regular file at {path}")
    return path


def _install(source, dest):
    if not source.is_file() or source.is_symlink():
        raise OSError(f"Missing regular file {source}")
    mode = stat.S_IMODE(source.stat().st_mode) & 0o755
    if dest.exists() and dest.stat().st_size == source.stat().st_size and _digest(dest) == _digest(source):
        if mode & 0o111 and not dest.stat().st_mode & 0o111:
            dest.chmod(mode)
        return
    dest.parent.mkdir(parents=True, exist_ok=True)
    # A failed write must leave the previous installer usable.
    path = dest.with_name(".filmkorn-" + secrets.token_hex(8))
    fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, mode)
    try:
        with os.fdopen(fd, "wb") as temp, source.open("rb") as src:
            shutil.copyfileobj(src, temp)
            temp.flush()
            os.fsync(temp.fileno())
        os.replace(path, dest)
    finally:
        path.unlink(missing_ok=True)
    logging.info("USB updated %s", dest.name)


def _remove_legacy(drive, entries):
    # Only remove exact copies. Users may have edited a preset or added their own grades.
    folders = set()
    for relative, expected in entries:
        try:
            path = _destination(drive, relative)
            if path.is_file() and _digest(path) == expected:
                path.unlink()
                logging.info("USB removed legacy file %s", relative)
            folders.update(p for p in relative.parents if p.parts)
        except OSError as exc:
            logging.warning("USB cleanup skipped %s: %s", relative, exc)
    for folder in sorted(folders, key=lambda p: len(p.parts), reverse=True):
        try:
            (drive / folder).rmdir()
        except OSError:
            pass  # Keep nonempty directories.


def _sync(repo, drive, paired):
    retired = []
    ok = True
    for source, relative in _resources(repo, drive, paired):
        try:
            _install(source, _destination(drive, relative))
            if relative.is_relative_to(MAC / PAIR):
                retired.append((relative.relative_to(MAC), _digest(source)))
            elif source.is_relative_to(repo / "host-computer/helper/tools" / DNG):
                retired.append((source.relative_to(repo / "host-computer/helper/tools"), _digest(source)))
        except OSError as exc:
            ok = False
            logging.warning("USB could not update %s: %s", relative, exc)
    if not ok:
        retired.clear()  # Keep the old apps until their replacements are complete.
    for line in (repo / "raspi/legacy-resolve.sha256").read_text().splitlines():
        digest, name = line.split("  ", 1)
        retired.append((Path(name), digest))
    _remove_legacy(drive, retired)
    return ok


def sync_usb_resources(paired, *, force=False):
    """Refresh each new mount, including a drive present when the scanner restarts."""
    global _last_mount, _retry_at
    with _lock:
        try:
            if not os.path.ismount(USB):
                _last_mount = None
                return
            # Keep writes on this filesystem even if the drive is removed mid-copy.
            fd = os.open(USB, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            try:
                if os.fstat(fd).st_dev == USB.parent.stat().st_dev:
                    return
                info = Path(f"/proc/self/fdinfo/{fd}").read_text()
                mount = next(line for line in info.splitlines() if line.startswith("mnt_id:"))
                if force or mount != _last_mount or time.monotonic() >= _retry_at:
                    _last_mount = mount
                    _retry_at = time.monotonic() + 60
                    if _sync(ROOT, Path(f"/proc/self/fd/{fd}"), paired):
                        _retry_at = float("inf")
            finally:
                os.close(fd)
        except (OSError, StopIteration) as exc:
            logging.warning("USB resource update failed: %s", exc)
