"""Simulate Linux mount events without touching the system mount table."""

from pathlib import Path
import json
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import storage_guard


class Mount(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)

    def test_wake_only_restarts_scan_drive_mounts_when_needed(self):
        script = (ROOT / "scanner-helpers/filmkorn-wake.sh").read_text()
        script = script.replace("/sys/", str(self.root) + "/")
        block = self.root / "block"
        block.mkdir()
        for name in ("mmcblk0", "mmcblk0p1", "mmcblk0p2", "loop0", "nvme0n1", "sda1"):
            (block / name).touch()
        stubs = """
mountpoint() { [[ "$*" == "-q /mnt/usb" && $mounted == yes ]]; }
systemctl() { echo "$*"; }
udevadm() { echo "unexpected udev event: $*"; }
"""
        for mounted, disks in (("no", []), ("no", ["sda", "sdb"]), ("yes", [])):
            for name in disks:
                (block / name).touch()
            result = subprocess.run(["/bin/bash", "-c", stubs + script], check=True,
                                    env={"PATH": str(self.root), "mounted": mounted},
                                    capture_output=True, text=True)
            calls = [line for line in result.stdout.splitlines() if not line.startswith("[filmkorn-wake]")]
            self.assertEqual(calls, [f"--no-block restart usb-mount-largest@{name}.service" for name in disks]
                             + ["start filmkorn-lsyncd.service filmkorn-scanner.service"])

    def test_only_the_owner_can_remove_a_mount(self):
        script = (ROOT / "scanner-helpers/mount-largest-usb.sh").read_text()
        script = script.replace("/run/", str(self.root) + "/")
        for disk, expected in (("sda", ""), ("sdb", "/mnt/usb"), ("sdb2", "/mnt/usb")):
            result = subprocess.run(["bash", "-c", """
flock() { true; }
findmnt() { echo /dev/sdb2; }
umount() { echo "$*"; }
""" + script, "bash", disk, "remove"], capture_output=True, check=True, text=True)
            self.assertEqual(result.stdout.strip(), expected)

    def test_failed_check_never_mounts_or_repairs(self):
        script = (ROOT / "scanner-helpers/mount-largest-usb.sh").read_text()
        script = script.replace("/run/", str(self.root) + "/").replace("-b ", "-n ")
        stubs = """
flock() { true; }
mkdir() { true; }
lsblk() {
  case "$*" in
    *PKNAME*) ;;
    *SIZE*) echo 'sda2 999 part exfat';;
    *TYPE,FSTYPE*) echo 'part exfat';;
    *) echo exfat;;
  esac
}
findmnt() {
  case "$*" in
    *-S*) return 1;;
    *SOURCE*) echo /dev/sda2;;
    *ID*) echo 17;;
  esac
}
mountpoint() { return 1; }
blkid() { case "$*" in *TYPE*) echo exfat;; *) echo ABC;; esac; }
runuser() { true; }
fsck.exfat() { echo "check $(cat "$CHECKING") $*"; return "$code"; }
mount() { echo mount; }
"""
        for code in (4, 8, 1, 0):
            result = subprocess.run(["bash", "-c", f"code={code}\n" + stubs + script, "bash", "sda"],
                                    capture_output=True, text=True)
            self.assertEqual(result.returncode == 0, code == 0, result.stderr)
            self.assertEqual(result.stdout.strip().splitlines(),
                             ["check sda -n /dev/sda2"] + ([] if code else ["mount"]))
            self.assertFalse((self.root / "filmkorn-usb.checking").exists())
            self.assertEqual((self.root / "filmkorn-usb.checked").exists(), code == 0)

    def test_only_original_volume_can_reconnect_with_pending_frames(self):
        roll = self.root / "2026-12-22 at 14_32_05 @4K"
        roll.mkdir()
        (roll / ".filmkorn-roll").write_text(json.dumps(dict(id="a"*32, target="usb:ABC")))
        frame = roll / "00000002.dng"
        frame.touch()
        with patch.multiple(storage_guard.manage, LOCK=self.root / "lock", RAMDISK=self.root), \
                patch.object(Path, "is_mount", return_value=True):
            with self.assertRaises(ValueError):
                storage_guard.check_usb("DEF")
            storage_guard.check_usb("ABC")
            frame.unlink()
            storage_guard.check_usb("DEF")
