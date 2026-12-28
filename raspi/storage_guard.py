"""Check the transfer queue as the scanner user before maintenance."""

import fcntl
import os
import subprocess
import sys

from pairing import manage
from roll_receiver import Conflict, FRAME, MARKER, ROLL, queued_roll


def check_usb(volume):
    # A roll may have no queued frames between exposures.
    active = False
    try:
        with manage.LOCK.open("rb") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except FileNotFoundError:
        pass
    except BlockingIOError:
        active = True
    if not manage.RAMDISK.is_mount():
        return
    for folder in manage.RAMDISK.iterdir():
        if not ROLL.fullmatch(folder.name) or folder.is_symlink():
            continue
        if not active and not any(FRAME.fullmatch(p.name) for p in folder.iterdir()):
            continue
        if (folder / MARKER).exists():
            expected = queued_roll(folder)["target"]
            if expected.startswith("usb:") and expected != "usb:" + volume:
                raise ValueError("Reconnect the original USB drive.")


def require_tmpfs():
    mount = manage.RAMDISK
    if mount.is_symlink() or not mount.is_mount():
        raise OSError("The scanner RAM disk is unavailable.")
    result = subprocess.run(["findmnt", "-rn", "-M", str(mount), "-o", "FSTYPE,FSROOT"],
                            capture_output=True, text=True, timeout=3, check=True)
    if result.stdout.split() != ["tmpfs", "/"]:
        raise OSError("Expected a dedicated tmpfs at the scanner RAM disk.")


def check(install=False):
    mount = manage.RAMDISK
    if install and not mount.is_mount():
        # A first installation can create the mount. Never hide existing files.
        if mount.is_symlink():
            raise OSError("Unexpected RAM disk link.")
        try:
            if any(mount.iterdir()):
                raise OSError("The unmounted RAM disk directory contains files.")
        except FileNotFoundError:
            pass
        return
    require_tmpfs()
    manage._require_empty(mount)


if __name__ == "__main__":
    try:
        if sys.argv[1] == "usb":
            check_usb(sys.argv[2])
        elif sys.argv[1] == "lock":
            # Never create the scanner's lock as root.
            fd = os.open(manage.LOCK, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
            os.close(fd)
        else:
            check(install=sys.argv[1] == "install")
    except (ValueError, Conflict) as exc:
        print(f"Maintenance blocked. {exc}", file=sys.stderr)
        sys.exit(75)
    except (OSError, subprocess.SubprocessError) as exc:
        sys.exit(f"Maintenance blocked. {exc}")
