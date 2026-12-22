"""Update admission and queue checks without starting services or accessing a Pi."""

from contextlib import ExitStack
import fcntl
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import MagicMock, patch

from test_capture import scanner

guard = scanner.storage_guard
manage = scanner.manage


class Maintenance(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        root = Path(stack.enter_context(tempfile.TemporaryDirectory()))
        self.queue = root / "ramdisk"
        self.roll = self.queue / "2026-12-22 at 14_35_02 @4K"
        self.roll.mkdir(parents=True)
        self.frame = self.roll / "00000001.dng"
        self.marker = self.roll / ".filmkorn-roll"
        self.marker.write_text("a" * 32)
        stack.enter_context(patch.multiple(manage, RAMDISK=self.queue, LOCK=root / "scan.lock"))
        self.mount = stack.enter_context(patch.object(Path, "is_mount", return_value=True))
        self.run = stack.enter_context(patch.object(scanner.subprocess, "run"))
        self.run.return_value = MagicMock(stdout="tmpfs /\n", returncode=0)
        self.timer = stack.enter_context(patch.object(scanner.threading, "Timer"))
        self.screen = MagicMock()
        stack.enter_context(patch.multiple(
            scanner, create=True, state=MagicMock(scanning=False, draining=False), logs_in_progress=False,
            menu_mode=False, update_mode=True, update_in_progress=False, update_timer=None,
            update_tags=["vTest"], update_selected=0, update_confirmation_mode=True,
            update_confirmation_selected=1, shutting_down=False, show_update_screen=self.screen,
            clear_overlay=MagicMock(), show_ready_to_scan=MagicMock(),
            MCU_HEX_HASH_FILE=str(root / "hash")))
        self.cache = Path(scanner.MCU_HEX_HASH_FILE)
        self.cache.write_text("old")

    def test_only_empty_directories_and_roll_metadata_are_idle(self):
        (self.queue / "empty").mkdir()
        guard.check()
        for file in (self.frame, self.roll / "00000000.dng", self.queue / ".filmkorn-conflict",
                     self.queue / "scan-log-20261222-1435.zip", self.roll / ".partial",
                     self.queue / ".filmkorn-roll"):
            with self.subTest(file=file):
                file.write_bytes(b"keep")
                for install in (False, True):
                    with self.assertRaises(ValueError):
                        guard.check(install)
                self.assertEqual(file.read_bytes(), b"keep")
                file.unlink()
        self.marker.unlink()
        self.marker.symlink_to(self.cache)
        with self.assertRaises(ValueError):
            guard.check()

    def test_missing_mount_allowed_only_for_empty_first_install(self):
        self.mount.return_value = False
        with self.assertRaises(OSError):
            guard.check()
        with self.assertRaises(OSError):
            guard.check(install=True)
        self.marker.unlink()
        self.roll.rmdir()
        guard.check(install=True)
        self.queue.rmdir()
        guard.check(install=True)
        with self.assertRaises(OSError):
            guard.check()

    def test_wrong_mount_and_unreadable_queue_fail_closed(self):
        for output in ("ext4 /", "tmpfs /other", ""):
            self.run.return_value.stdout = output
            with self.assertRaises(OSError):
                guard.check(install=True)
        self.run.return_value.stdout = "tmpfs /"
        with patch.object(Path, "iterdir", side_effect=PermissionError):
            with self.assertRaises(PermissionError):
                guard.check()
            with self.assertLogs(level="ERROR"):
                scanner._update_confirm()
        self.timer.assert_not_called()
        self.screen.assert_called_once()

    def test_update_refused_without_automatic_retry(self):
        self.frame.write_bytes(b"keep")
        with self.assertLogs(level="WARNING"):
            scanner._update_confirm()
        self.frame.unlink()
        self.timer.assert_not_called()
        self.screen.assert_called_once()
        self.assertFalse(scanner.update_in_progress)
        self.assertEqual(self.cache.read_text(), "old")

    def test_scan_lock_blocks_update_and_export_obeys_maintenance_lock(self):
        with manage.LOCK.open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_SH)
            with self.assertLogs(level="WARNING"):
                scanner._update_confirm()
            self.timer.assert_not_called()
            fcntl.flock(lock, fcntl.LOCK_EX)
            with self.assertRaises(BlockingIOError):
                scanner._export_logs()

    def test_recheck_after_warning(self):
        scanner._update_confirm()
        seconds, callback = self.timer.call_args.args
        self.assertEqual(seconds, 5)
        self.frame.write_bytes(b"late")
        with self.assertLogs(level="WARNING"):
            callback()
        self.assertFalse(scanner.update_in_progress)
        self.assertFalse(any("systemd-run" in c.args[0] for c in self.run.call_args_list))
        self.assertEqual(self.frame.read_bytes(), b"late")

    def test_cancel_during_warning_invalidates_callback(self):
        scanner._update_confirm()
        callback = self.timer.call_args.args[1]
        scanner._update_cancel()
        callback()
        self.timer.return_value.cancel.assert_called_once()
        self.assertFalse(scanner.update_in_progress)
        self.assertFalse(any("systemd-run" in c.args[0] for c in self.run.call_args_list))

    def test_privileged_refusal_releases_menu_and_preserves_cache(self):
        scanner._update_confirm()
        self.run.return_value.returncode = 75
        self.timer.call_args.args[1]()
        args = self.run.call_args.args[0]
        self.assertIn("systemd-run", args)
        self.assertIn("--wait", args)
        self.assertFalse(scanner.update_in_progress)
        self.assertEqual(self.cache.read_text(), "old")
        self.screen.assert_called_with([scanner._("update.busy"), scanner._("update.retry")])


class ServiceInstallation(unittest.TestCase):
    def install(self, busy=False):
        # Record the installer commands in an isolated shell with no real sudo.
        with tempfile.TemporaryDirectory() as temp:
            folder = Path(temp)
            source = Path(__file__).resolve().parents[1] / "systemd"
            script = folder / "install_services.sh"
            script.write_bytes((source / script.name).read_bytes())
            (folder / "filmkorn-scanner.service").touch()
            (folder / "storage-guard.sh").write_text(
                'storage_guard() { echo "guard $1"; return ' + ("75" if busy else "0") + '; }\n')
            (folder / "sudo").write_text('#!/bin/bash\necho "sudo $*"\n')
            (folder / "sudo").chmod(0o700)
            (folder / "dirname").symlink_to("/usr/bin/dirname")
            return subprocess.run(["/bin/bash", str(script)], text=True, capture_output=True,
                                  cwd=folder, env={"PATH": str(folder)})

    def test_refusal_precedes_any_installer_action(self):
        result = self.install(busy=True)
        self.assertEqual(result.returncode, 75)
        self.assertEqual(result.stdout.strip(), "guard install")

    def test_installer_preserves_active_ramdisk_and_checks_before_restarting(self):
        result = self.install()
        self.assertEqual(result.returncode, 0, result.stderr)
        commands = result.stdout.splitlines()
        ramdisk = "filmkorn-ramdisk.service"
        self.assertFalse(any("restart " + ramdisk in s or "stop " + ramdisk in s for s in commands))
        ready = commands.index("guard update")
        self.assertLess(commands.index("sudo systemctl start " + ramdisk), ready)
        self.assertLess(ready, commands.index("sudo systemctl restart filmkorn-lsyncd.service"))
        self.assertLess(ready, commands.index("sudo systemctl try-restart filmkorn-scanner.service"))
