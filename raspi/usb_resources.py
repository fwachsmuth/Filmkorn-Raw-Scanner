"""Install scanner resources on a mounted drive without touching the scan folders."""

import hashlib
import logging
import os
from pathlib import Path
import re
import shlex
import shutil
import subprocess
import tempfile
import stat
import secrets
import time
import threading

from pairing import manage
import scan_transfer

ROOT = Path(__file__).resolve().parents[1]
USB = Path("/mnt/usb")
TOOLS = Path("Filmkorn Tools")
LEGACY = Path("Filmkorn")
MAC = TOOLS / "macOS"
WINDOWS = TOOLS / "Windows"
PAIR = Path("Pair Filmkorn-Scanner (Mac).app")
PAIR_HELPERS = LEGACY / "macOS" / PAIR / "Contents/Resources/install/helper"
# Scanner 1.1.1 shipped these files before the drive folder changed names.
LEGACY_FILES = {
    LEGACY / "macOS/Filmkorn Decoder Installer.pkg": "7e24648c0f90d84c0c854c40e315ffac252245d1edbea32e4d622730c3e779bb",
    LEGACY / "Windows/Filmkorn Decoder Installer.msi": "e23caa6e826ff5200b2c351eb1252e04f71bbfc3fe64474bfeb86965dfc4f22a",
    PAIR_HELPERS / "pair.sh": "c8937506601519ab2e8e50c22ca81cdd45a6778804ce9b5ca2960499aa8e2294",
    PAIR_HELPERS / "set_scan_destination.sh": "2e082ed185701abcca5d4bbb3ca4b9f467ef58a50a035f2d59c747e193c753ab",
    PAIR_HELPERS / "unpair.sh": "dd1affc8deab9fafbe2bf0f15690c970f0ae150dc5399c2503304e3f8abcc0a1",
}
DNG = Path("Filmkorn DNG Tool")
PARTS = Path("3D-printable Parts")
_lock = threading.Lock()
_last_mount = None
_retry_at = 0.0


def _scanner_guides(folder):
    # Refresh the latest edition only. Earlier copies may have readers' notes.
    editions = {}
    for guide in folder.glob("Filmkorn Scanner *.pdf"):
        match = re.fullmatch(r"Filmkorn Scanner (\d+\.\d+\.\d+) - (User Guide|Bedienungsanleitung)\.pdf", guide.name)
        if match:
            version = tuple(map(int, match[1].split(".")))
            editions.setdefault(version, {})[match[2]] = guide
    for version in sorted(editions, reverse=True):
        if len(editions[version]) == 2:
            yield from sorted(editions[version].values())
            return


def _resources(repo, drive, paired):
    host = repo / "host-computer"
    helper = host / "helper"
    tools = helper / "tools"
    yield tools / "Filmkorn Decoder/Read Me.html", TOOLS / "Read Me.html"
    for guide in _scanner_guides(tools / "guides"):
        yield guide, TOOLS / guide.name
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

    # The app also manages destinations and additional scanners.
    for item in ("Info.plist", "MacOS/InstallRemoteScanning", "PkgInfo", "Resources/AppIcon.icns"):
        name = PAIR / "Contents" / item
        yield helper / name, MAC / name
    for item in ("install_remote_scanning.command", "install_remote_scanning.sh",
                 "helper/wired_scanner.py", "helper/pair.sh", "helper/set_scan_destination.sh",
                 "helper/unpair.sh", "helper/unpair-locally.sh", "helper/registry.py",
                 "helper/scanner_connection.py", "helper/scanners.py", "helper/setup_mac.sh",
                 "helper/terminal_input.py", "helper/pairing_code.py", "helper/vendor/srp-1.0.22-py3-none-any.whl",
                 "helper/vendor/six-1.17.0-py2.py3-none-any.whl"):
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
    retired = list(LEGACY_FILES.items())
    ok = True
    for source, relative in _resources(repo, drive, paired):
        try:
            _install(source, _destination(drive, relative))
            if relative.is_relative_to(MAC) or relative.is_relative_to(WINDOWS):
                old = LEGACY / relative.relative_to(TOOLS)
                digest = _digest(source)
                if LEGACY_FILES.get(old) != digest:
                    retired.append((old, digest))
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


def sync_host_resources(user_and_host, destination):
    """Send the paired drive contents over the same cable as the scans."""
    try:
        options = manage.active_ssh_options(user_and_host, destination)
        shell = ["ssh", "-i", "/home/pi/.ssh/id_filmkorn-scanner_ed25519",
                 "-o", "BatchMode=yes", "-o", "ConnectTimeout=5", *options]
        # Stage only links. rsync follows them locally and replaces each changed
        # file on the Mac after the transfer completes. Never delete host files.
        with tempfile.TemporaryDirectory() as temp:
            stage = Path(temp)
            for source, relative in _resources(ROOT, stage, paired=True):
                if source.is_symlink() or not source.is_file():
                    raise OSError(f"Missing regular file {source}")
                target = stage / relative
                target.parent.mkdir(parents=True, exist_ok=True)
                target.symlink_to(source)
            scan_transfer.Destination(False).check_host_folder(user_and_host, destination)
            subprocess.run([
                "rsync", "-rLtcE", "--protect-args", "--rsync-path=" + manage.rsync_command(destination),
                "-e", shlex.join(shell), "--", str(stage / TOOLS), str(stage / PARTS),
                f"{user_and_host}:{destination.rstrip('/')}/",
            ], check=True, timeout=30)
        logging.info("Updated Filmkorn Tools and 3D-printable parts on the host")
    except (OSError, ValueError, subprocess.SubprocessError, scan_transfer.Conflict) as exc:
        logging.warning("Could not update host resources: %s", exc)


def sync_usb_resources(paired, *, force=False, on_start=None):
    """Return the current mount's copy result, or None when no drive is mounted."""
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
                    if on_start:
                        on_start()
                    if (_sync(ROOT, Path(f"/proc/self/fd/{fd}"), paired)
                            and os.path.samestat(os.fstat(fd), USB.stat())):
                        _retry_at = float("inf")
                return _retry_at == float("inf")
            finally:
                os.close(fd)
        except (OSError, StopIteration) as exc:
            logging.warning("USB resource update failed: %s", exc)
            return False
