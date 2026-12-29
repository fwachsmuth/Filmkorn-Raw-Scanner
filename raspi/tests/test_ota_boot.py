"""OTA boot settings on a disposable card."""

from contextlib import redirect_stderr
import importlib.util
import io
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import Mock, patch


spec = importlib.util.spec_from_file_location(
    "boot_settings", Path(__file__).resolve().parents[1] / "ota-updating/boot_settings.py")
boot = importlib.util.module_from_spec(spec)
spec.loader.exec_module(boot)


class CM4Camera(unittest.TestCase):
    def test_only_cm4_gets_the_hq_camera_once(self):
        prefix = b"camera_auto_detect=1\r\n[cm4]\r\n# dtoverlay=imx477,cam0\r\notg_mode=1\r\n"
        suffix = b"\r\n[cm5]\r\ndtoverlay=dwc2,dr_mode=host\r\n[all]\r\ndtparam=i2c_arm=on"
        updated = boot.cm4_camera(prefix + suffix)
        self.assertEqual(updated, prefix + b"camera_auto_detect=0\r\ndtoverlay=imx477\r\n" + suffix)
        self.assertEqual(boot.cm4_camera(updated), updated)

    def test_older_config_without_a_cm4_section_resets_filters(self):
        original = b"camera_auto_detect=1\n[pi5]\ndtoverlay=imx477,cam0"
        self.assertEqual(boot.cm4_camera(original), original +
                         b"\n[all]\n[cm4]\ncamera_auto_detect=0\ndtoverlay=imx477\n[all]\n")

    def test_partial_configuration_only_gets_the_missing_setting(self):
        for line, missing in ((b"dtoverlay=imx477", b"camera_auto_detect=0"),
                              (b"camera_auto_detect = 0 # manual", b"dtoverlay=imx477")):
            prefix = b"camera_auto_detect=1\n[cm4]\n" + line
            updated = boot.cm4_camera(prefix)
            self.assertEqual(updated, prefix + b"\n" + missing + b"\n")
            self.assertEqual(boot.cm4_camera(updated), updated)

    def test_preserve_existing_settings_and_custom_ports(self):
        for original in (b"[cm4]\ndtoverlay = imx477 # HQ\ncamera_auto_detect=0\n[all]\n",
                         b"[cm4]\ndtoverlay=imx477,cam0 # custom carrier\n[all]\n",
                         b"[pi4]\ndtoverlay=imx477\n[cm4]\notg_mode=1\n",
                         b"camera_auto_detect=0\n[cm4]\ndtoverlay=imx477"):
            self.assertEqual(boot.cm4_camera(original), original)

    def test_disable_autodetection_only_on_cm4(self):
        prefix = b"camera_auto_detect=1\n[cm4]\n"
        original = prefix + b"camera_auto_detect = 1  # 1 camera\n[all]\n"
        self.assertEqual(boot.cm4_camera(original), prefix +
                         b"camera_auto_detect = 0  # 1 camera\ndtoverlay=imx477\n[all]\n")
        original = b"[cm4]\notg_mode=1\n[all]\ncamera_auto_detect=1\n"
        updated = boot.cm4_camera(original)
        self.assertTrue(updated.startswith(original))
        self.assertTrue(updated.endswith(b"[cm4]\ncamera_auto_detect=0\ndtoverlay=imx477\n[all]\n"))
        self.assertEqual(boot.cm4_camera(updated), updated)


class BootSettings(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        self.path = root / "firmware/cmdline.txt"
        self.path.parent.mkdir()
        self.backups = root / "backups"
        self.original = b'console=tty1 root=PARTUUID=abc-02 rootwait\r\n'
        self.path.write_bytes(self.original)

    def migrate(self, mounted=True, restored=False):
        log = io.StringIO()
        with patch.multiple(boot, BOOT=self.path.parent, BACKUPS=self.backups), \
                patch.object(Path, "is_mount", side_effect=[mounted, restored]), redirect_stderr(log):
            boot.migrate()
        return log.getvalue()

    def sd_card(self):
        root = Mock()
        root.stat.return_value.st_rdev = Path("/").stat().st_dev
        firmware = Mock()
        firmware.stat.return_value.st_rdev = self.path.stat().st_dev
        devices = {"/dev/mmcblk0p2": root, "/dev/mmcblk0p1": firmware}
        self.enterContext(patch.object(boot, "Path", side_effect=lambda name: devices.get(name, Path(name))))
        return root, firmware

    def test_restore_standard_sd_boot_after_an_older_wake(self):
        self.sd_card()
        with patch.object(boot.subprocess, "run") as run:
            run.return_value.stdout = "/dev/mmcblk0p1 vfat defaults\n"
            self.assertIn("next boot", self.migrate(mounted=False, restored=True))
            self.assertEqual(run.call_args.args[0], ["systemctl", "start", "boot-firmware.mount"])
            self.assertEqual(self.path.read_bytes(), self.original.rstrip() + b" systemd.show_status=false\n")
            saved, = self.backups.iterdir()
            self.assertEqual(saved.read_bytes(), self.original)

    def test_custom_or_failed_boot_mount_never_writes_to_the_root_filesystem(self):
        root, firmware = self.sd_card()
        with patch.object(boot.subprocess, "run") as run:
            root.is_block_device.return_value = False
            self.assertIn("not mounted", self.migrate(False))
            run.assert_not_called()
            root.is_block_device.return_value = True
            for entry in ("/dev/sda1 vfat defaults", "/dev/mmcblk0p1 vfat noauto"):
                run.return_value.stdout = entry
                self.assertIn("not mounted", self.migrate(False))
                self.assertEqual(run.call_args.args[0][0], "findmnt")
            run.return_value.stdout = "/dev/mmcblk0p1 vfat defaults"
            self.assertIn("not mounted", self.migrate(False))
            firmware.stat.return_value.st_rdev += 1
            self.assertIn("not mounted", self.migrate(mounted=False, restored=True))
            run.side_effect = [run.return_value, subprocess.TimeoutExpired("systemctl", 15)]
            self.assertIn("Warning", self.migrate(False))
        self.assertEqual(self.path.read_bytes(), self.original)
        self.assertFalse(self.backups.exists())

    def test_duplicates_quotes_and_init_arguments(self):
        line = (b'systemd.show_status\troot=/dev/mmcblk0p2 systemd.show_status=auto '
                b'label="film  systemd.show_status=on" quiet nosystemd.show_status=1 '
                b'systemd.show_status=true -- initarg=1\r\n')
        expected = (b'root=/dev/mmcblk0p2 label="film  systemd.show_status=on" quiet '
                    b'nosystemd.show_status=1 systemd.show_status=false -- initarg=1\n')
        self.assertEqual(boot.quiet_cmdline(line), expected)
        self.assertEqual(boot.quiet_cmdline(expected), expected)

    def test_repeat_install_leaves_correct_file_and_first_backup_alone(self):
        config = self.path.with_name("config.txt")
        original = b"camera_auto_detect=1\n[cm4]\notg_mode=1\n[all]\n"
        config.write_bytes(original)
        self.assertIn("next boot", self.migrate())
        self.assertEqual(self.path.read_bytes(), self.original.rstrip() + b" systemd.show_status=false\n")
        self.assertEqual(config.read_bytes(), b"camera_auto_detect=1\n[cm4]\notg_mode=1\n"
                                              b"camera_auto_detect=0\ndtoverlay=imx477\n[all]\n")
        files = [self.path, config]
        inodes = [file.stat().st_ino for file in files]
        saved = set(self.backups.iterdir())
        self.assertEqual(len(saved), 2)
        for file, data in zip(files, (self.original, original)):
            backup, = self.backups.glob(file.stem + ".*.bak")
            self.assertEqual(backup.read_bytes(), data)
            self.assertEqual(backup.stat().st_mode & 0o077, 0)
        self.assertEqual(self.migrate(), "")
        self.assertEqual([file.stat().st_ino for file in files], inodes)
        self.path.write_bytes(b"quiet systemd.show_status=false root=PARTUUID=other")
        self.assertEqual(self.migrate(), "")
        self.assertEqual(set(self.backups.iterdir()), saved)

    def test_manual_overlay_on_a_card_with_quiet_console(self):
        self.path.write_bytes(boot.quiet_cmdline(self.original))
        config = self.path.with_name("config.txt")
        original = b"camera_auto_detect=1\n[cm4]\ndtoverlay=imx477\n[all]\n"
        config.write_bytes(original)
        self.assertIn("config.txt", self.migrate())
        self.assertEqual(config.read_bytes(), b"camera_auto_detect=1\n[cm4]\ndtoverlay=imx477\n"
                                              b"camera_auto_detect=0\n[all]\n")
        self.assertEqual(self.migrate(), "")
        saved, = self.backups.iterdir()
        self.assertEqual(saved.read_bytes(), original)

    def test_invalid_or_unwritable_config_is_preserved(self):
        self.path.write_bytes(boot.quiet_cmdline(self.original))
        config = self.path.with_name("config.txt")
        config.symlink_to(self.path)
        self.assertIn("regular config.txt", self.migrate())
        self.assertTrue(config.is_symlink())
        config.unlink()
        for data in (b"", b"camera_auto_detect=1\0", b"[cm4\n", b"camera_auto_detect=\n"):
            config.write_bytes(data)
            self.assertIn("Warning", self.migrate())
            self.assertEqual(config.read_bytes(), data)
        self.assertFalse(self.backups.exists())
        original = b"[cm4]\notg_mode=1\n[all]\n"
        config.write_bytes(original)
        with patch.object(boot.os, "replace", side_effect=PermissionError("read only")):
            self.assertIn("read only", self.migrate())
        self.assertEqual(config.read_bytes(), original)
        saved, = self.backups.iterdir()
        self.assertEqual(saved.read_bytes(), original)

    def test_unmounted_missing_linked_or_unrecognized_file_is_untouched(self):
        with patch.object(boot, "_restore_sd_boot", return_value=False):
            self.assertIn("not mounted", self.migrate(mounted=False))
        target = self.path.with_name("custom")
        self.path.rename(target)
        self.assertIn("Warning", self.migrate())
        self.assertFalse(self.path.exists())
        self.path.symlink_to(target)
        self.assertIn("Warning", self.migrate())
        self.assertTrue(self.path.is_symlink())
        self.assertEqual(target.read_bytes(), self.original)
        self.path.unlink()
        for value in (b"", b"console=tty1", b"root=x\nother=1", b'root=x foo="a', b"root=x\0", b"# root=x"):
            self.path.write_bytes(value)
            self.assertIn("Warning", self.migrate())
            self.assertEqual(self.path.read_bytes(), value)
        self.assertFalse(self.backups.exists())

    def test_backup_or_replace_failure_never_truncates_boot_file(self):
        with patch.object(boot, "_save", side_effect=OSError("disk full")):
            self.assertIn("disk full", self.migrate())
        self.assertEqual(self.path.read_bytes(), self.original)
        self.assertFalse(list(self.backups.iterdir()))
        with patch.object(boot.os, "replace", side_effect=PermissionError("read only")):
            self.assertIn("read only", self.migrate())
        self.assertEqual(list(self.path.parent.iterdir()), [self.path])
        self.assertEqual(self.path.read_bytes(), self.original)
        self.assertIn(self.original, [f.read_bytes() for f in self.backups.iterdir()])
