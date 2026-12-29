"""Configure the console and CM4 camera on new images and existing scanners."""

import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile


BOOT = Path("/boot/firmware")
BACKUPS = Path("/var/lib/filmkorn/boot")
SETTING = b"systemd.show_status=false"


def cm4_camera(original):
    # CM4 carriers choose the camera wiring. The CM4-to-Pi4 adapter uses CAM1.
    if not original.strip() or b"\0" in original:
        raise ValueError("Invalid config.txt")
    lines = original.splitlines(keepends=True)
    section = b"[all]"
    insert = None
    has_overlay = False
    auto_disabled = False
    cm4_auto_line = None
    for index, raw in enumerate(lines):
        line = raw.partition(b"#")[0].strip()
        if line.startswith(b"["):
            if not line.endswith(b"]"):
                raise ValueError("Incomplete section in config.txt")
            section = line
        if section == b"[cm4]" and line:
            insert = index + 1
        if section not in (b"[all]", b"[pi4]", b"[cm4]"):
            continue
        key, _, value = line.partition(b"=")
        key, value = key.strip(), value.strip()
        if key == b"camera_auto_detect":
            if value not in (b"0", b"1"):
                raise ValueError("Unexpected camera_auto_detect value")
            auto_disabled = value == b"0"
            cm4_auto_line = index if section == b"[cm4]" else None
            if not auto_disabled and section != b"[cm4]":
                # Put the CM4 override after the last shared setting.
                insert = None
        if key == b"dtoverlay" and value.partition(b",")[0].strip() == b"imx477":
            # Leave shared overlays and custom wiring such as imx477,cam0 alone.
            if section != b"[cm4]" or value != b"imx477":
                return original
            has_overlay = True

    settings = []
    if not auto_disabled:
        if cm4_auto_line is None:
            settings.append(b"camera_auto_detect=0")
        else:
            lines[cm4_auto_line] = lines[cm4_auto_line].replace(b"1", b"0", 1)
    if not has_overlay:
        settings.append(b"dtoverlay=imx477")
    if not settings:
        return b"".join(lines)
    newline = b"\r\n" if b"\r\n" in original else b"\n"
    if insert is None:
        return newline.join((original, b"[all]", b"[cm4]", *settings, b"[all]", b""))
    if not lines[insert - 1].endswith(b"\n"):
        lines[insert - 1] += newline
    lines.insert(insert, newline.join(settings) + newline)
    return b"".join(lines)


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


def apply(path, backups, transform):
    if path.is_symlink() or not path.is_file():
        raise ValueError(f"Expected a regular {path.name}")
    original = path.read_bytes()
    updated = transform(original)
    if updated == original:
        return
    if backups is not None:
        # Scanner-specific backups stay on the root filesystem, outside SD images.
        backups.mkdir(mode=0o700, parents=True, exist_ok=True)
        copy = tempfile.NamedTemporaryFile(dir=backups, prefix=path.stem + ".", suffix=".bak", delete=False)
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
    print(f"Updated {path.name}. Changes take effect on the next boot.", file=sys.stderr)


def configure(boot, backups):
    for name, transform in (("cmdline.txt", quiet_cmdline), ("config.txt", cm4_camera)):
        try:
            apply(boot / name, backups, transform)
        except (OSError, ValueError) as error:
            if backups is None:
                raise  # An incomplete image must not ship.
            print(f"Warning: Could not update {name}. {error}", file=sys.stderr)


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
        configure(BOOT, BACKUPS)
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        print(f"Warning: Could not access the boot partition. {error}", file=sys.stderr)


if __name__ == "__main__":
    if sys.argv[1:] == ["--image"]:
        configure(Path("/tree/boot/firmware"), None)
    elif len(sys.argv) == 1:
        migrate()
    else:
        sys.exit("Usage: boot_settings.py [--image]")
