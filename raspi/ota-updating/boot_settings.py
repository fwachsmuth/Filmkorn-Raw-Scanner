"""Keep systemd status messages off the scanner's preview console."""

import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile


BOOT = Path("/boot/firmware")
BACKUPS = Path("/var/lib/filmkorn/boot")
SETTING = b"systemd.show_status=false"


def quiet_cmdline(original):
    line = original.removesuffix(b"\n").removesuffix(b"\r")
    if any(c in line for c in (b"\r", b"\n", b"\0")) or line.count(b'"') % 2 or line.lstrip().startswith(b"#"):
        raise ValueError("Expected one kernel command line")
    # Keep quoted values intact. Everything after -- belongs to init.
    args = re.findall(rb'(?:[^ \t"]+|"[^"]*")+', line)
    split = args.index(b"--") if b"--" in args else len(args)
    kernel = args[:split]
    if not any(arg.startswith(b"root=") and len(arg) > 5 for arg in kernel):
        raise ValueError("Missing root device")
    status = [arg for arg in kernel if arg.partition(b"=")[0] == b"systemd.show_status"]
    if status == [SETTING]:
        return original
    kept = [arg for arg in kernel if arg not in status]
    return b" ".join([*kept, SETTING, *args[split:]]) + b"\n"


def _sync_directory(path):
    fd = os.open(path, os.O_DIRECTORY | os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _save(file, data):
    file.write(data)
    file.flush()
    os.fsync(file.fileno())


def apply(path, backups):
    if path.is_symlink() or not path.is_file():
        raise ValueError("Expected a regular cmdline.txt")
    original = path.read_bytes()
    updated = quiet_cmdline(original)
    if updated == original:
        return
    if backups is not None:
        # Scanner-specific backups stay on the root filesystem, outside SD images.
        backups.mkdir(mode=0o700, parents=True, exist_ok=True)
        copy = tempfile.NamedTemporaryFile(dir=backups, prefix="cmdline.", suffix=".bak", delete=False)
        try:
            with copy:
                _save(copy, original)
        except OSError:
            Path(copy.name).unlink(missing_ok=True)
            raise
        _sync_directory(backups)
        print(f"Saved the original boot settings in {copy.name}", file=sys.stderr)
    output = tempfile.NamedTemporaryFile(dir=path.parent, delete=False)
    temp = Path(output.name)
    try:
        with output:
            _save(output, updated)
        if temp.read_bytes() != updated:
            raise OSError("Could not verify the new boot settings")
        if path.is_symlink() or path.read_bytes() != original:
            raise ValueError("Boot settings changed during installation")
        os.replace(temp, path)
        _sync_directory(path.parent)
    finally:
        temp.unlink(missing_ok=True)
    print("Systemd status messages will be hidden on the next boot.", file=sys.stderr)


def _restore_sd_boot():
    # Older wake scripts could leave the boot partition unmounted before OTA.
    # Only start the automatic mount from a standard scanner SD card.
    root = Path("/dev/mmcblk0p2")
    if not root.is_block_device() or root.stat().st_rdev != Path("/").stat().st_dev:
        return False
    entry = subprocess.run(
        ["findmnt", "-rn", "--fstab", "--evaluate", "--mountpoint", BOOT, "-o", "SOURCE,FSTYPE,OPTIONS"],
        capture_output=True, text=True, timeout=5, check=True)
    if entry.stdout.split() != ["/dev/mmcblk0p1", "vfat", "defaults"]:
        return False
    subprocess.run(["systemctl", "start", "boot-firmware.mount"], timeout=15, check=True)
    return BOOT.is_mount() and BOOT.stat().st_dev == Path("/dev/mmcblk0p1").stat().st_rdev


def migrate():
    try:
        if not BOOT.is_mount() and not _restore_sd_boot():
            raise ValueError(f"{BOOT} is not mounted")
        apply(BOOT / "cmdline.txt", BACKUPS)
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        print(f"Warning: Could not configure the boot display. {error}", file=sys.stderr)


if __name__ == "__main__":
    if sys.argv[1:] == ["--image"]:
        apply(Path("/tree/boot/firmware/cmdline.txt"), None)
    elif len(sys.argv) == 1:
        migrate()
    else:
        sys.exit("Usage: boot_settings.py [--image]")
