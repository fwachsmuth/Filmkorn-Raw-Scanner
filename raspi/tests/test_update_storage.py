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
        self.clock = stack.enter_context(patch.object(scanner.time, "monotonic", return_value=1.0))
        self.launch = stack.enter_context(patch.object(scanner.subprocess, "Popen"))
        self.release = scanner.releases.Release("v1.1.0", "1" * 40)
        self.screen = MagicMock()
        stack.enter_context(patch.multiple(
            scanner, create=True, state=scanner.State(), logs_in_progress=False,
            menu_mode=False, update_mode=True, update_in_progress=False, update_process=None,
            update_dialog=scanner.UpdateDialog(tags=(self.release,), choice=self.release, confirmation=1),
            sleep_mode=False, unpair_in_progress=False, shutting_down=False, show_update_screen=self.screen,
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
        self.assertIsNone(scanner.update_dialog.deadline)
        self.screen.assert_called_once()

    def test_update_refused_without_automatic_retry(self):
        self.frame.write_bytes(b"keep")
        with self.assertLogs(level="WARNING"):
            scanner._update_confirm()
        self.frame.unlink()
        self.assertIsNone(scanner.update_dialog.deadline)
        self.screen.assert_called_once()
        self.assertFalse(scanner.update_in_progress)
        self.assertEqual(self.cache.read_text(), "old")

    def test_scan_lock_blocks_update_and_export_obeys_maintenance_lock(self):
        with manage.LOCK.open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_SH)
            with self.assertLogs(level="WARNING"):
                scanner._update_confirm()
            self.assertIsNone(scanner.update_dialog.deadline)
            fcntl.flock(lock, fcntl.LOCK_EX)
            with self.assertRaises(BlockingIOError):
                scanner._export_logs()

    def test_log_export_cannot_pin_an_unpaired_route(self):
        with patch.multiple(scanner, storage_location=None, ethernet_sync_ready=False), \
                patch.object(scanner.subprocess, "run") as run:
            with self.assertRaisesRegex(RuntimeError, "destination"):
                scanner._export_logs()
            run.assert_not_called()

    def test_recheck_after_warning(self):
        scanner._update_confirm()
        self.assertEqual(scanner.update_dialog.deadline, 6.0)
        self.frame.write_bytes(b"late")
        self.clock.return_value = 6.0
        with self.assertLogs(level="WARNING"):
            scanner._poll_update()
        self.assertFalse(scanner.update_in_progress)
        self.launch.assert_not_called()
        self.assertEqual(self.frame.read_bytes(), b"late")

    def test_cancel_during_warning(self):
        scanner._update_confirm()
        scanner._update_cancel()
        self.clock.return_value = 6.0
        scanner._poll_update()
        self.assertIsNone(scanner.update_dialog.deadline)
        self.assertFalse(scanner.update_in_progress)
        self.launch.assert_not_called()

    def test_sleep_shutdown_and_scan_prevent_handoff(self):
        for owner, attr in ((scanner, "sleep_mode"), (scanner, "shutting_down"),
                            (scanner.state, "scanning"), (scanner.state.transfer, "draining")):
            self.clock.return_value = 1.0
            scanner.update_dialog.choice = self.release
            scanner.update_dialog.confirmation = 1
            scanner._update_confirm()
            with patch.object(owner, attr, True):
                self.clock.return_value = 6.0
                scanner._poll_update()
            scanner._poll_update()
            self.assertIsNone(scanner.update_dialog.deadline)
            self.launch.assert_not_called()

    def test_privileged_refusal_releases_menu_and_preserves_cache(self):
        scanner._update_confirm()
        self.clock.return_value = 6.0
        scanner._poll_update()
        args = self.launch.call_args.args[0]
        self.assertIn("systemd-run", args)
        self.assertIn("--wait", args)
        self.assertEqual(args[-2:], list(self.release))
        self.assertTrue(scanner.update_in_progress)
        self.launch.return_value.poll.return_value = 75
        scanner._poll_update()
        self.assertFalse(scanner.update_in_progress)
        self.assertEqual(self.cache.read_text(), "old")
        self.screen.assert_called_with([scanner._("update.busy"), scanner._("update.retry")])

    def test_local_launch_failure_releases_reservation(self):
        self.launch.side_effect = OSError
        scanner._update_confirm()
        self.clock.return_value = 6.0
        with self.assertLogs(level="ERROR"):
            scanner._poll_update()
        self.assertIsNone(scanner.update_dialog.deadline)
        self.assertFalse(scanner.update_in_progress)

    def visit(self, new):
        with patch.object(scanner.releases, "list_tags", side_effect=[(self.release,), new]), \
                patch.object(scanner.releases, "current_tag", return_value=None), \
                patch.object(scanner.threading, "Thread") as thread, \
                patch.object(scanner, "_show_update_selection"):
            scanner._enter_update_mode()
            scanner._update_confirm()
            scanner._move_update_selection(1)
            thread.call_args.kwargs["target"]()
            self.assertEqual(scanner.update_dialog.tags, (self.release,))
            self.assertEqual(scanner.update_dialog.confirmation, 1)

    def test_package_preview_binds_size_to_one_confirmation_and_rechecks_motor(self):
        choice = scanner.releases.Release("v1.5.1", "3" * 40)
        scanner.update_dialog = scanner.UpdateDialog(tags=(choice,))
        with patch.object(scanner.threading, "Thread") as thread, \
                patch.object(scanner.releases, "download_size", return_value=479932), \
                patch.object(scanner, "_show_settings_page") as page, \
                patch.object(scanner, "_transport_stopped", return_value=True) as idle:
            scanner._update_confirm()
            scanner._move_update_selection(1)
            scanner._update_confirm()
            self.assertEqual(scanner.update_dialog.confirmation, 0)
            thread.call_args.kwargs["target"]()
            scanner._poll_update()
            self.assertIn("480 kB", page.call_args.kwargs["note"])
            scanner._move_update_selection(1)
            scanner._update_confirm()
            self.clock.return_value = 6
            scanner._poll_update()
            self.assertEqual(idle.call_count, 2)
            self.assertEqual(self.launch.call_args.args[0][-3:], [*choice, "479932"])

    def test_cannot_launch_when_motor_status_is_unknown(self):
        scanner.update_dialog.download = 479932
        with patch.object(scanner, "_transport_stopped", return_value=None), self.assertLogs(level="WARNING"):
            scanner._update_confirm()
        self.assertIsNone(scanner.update_dialog.deadline)
        self.launch.assert_not_called()

    def test_confirmation_keeps_revision_and_single_warning_deadline(self):
        self.visit((self.release, scanner.releases.Release("v1.2.0", "2" * 40)))
        scanner._poll_update()
        with patch.object(scanner.overlays, "menu") as menu, \
                patch.multiple(scanner, preview_started=True, _apply_overlay_if_ready=MagicMock(),
                               current_screen=None, pending_overlay=None), \
                patch.object(scanner.threading, "Timer"):
            scanner._show_update_selection()
            lines = menu.call_args.kwargs["note"]
            self.assertIn(self.release.tag, lines)
            self.assertIn(self.release.revision[:12], lines)
        scanner._update_confirm()
        self.clock.return_value = 5
        scanner._update_confirm()
        scanner._poll_update()
        self.launch.assert_not_called()
        self.clock.return_value = 6
        scanner._poll_update()
        self.launch.assert_called_once()
        self.assertEqual(self.launch.call_args.args[0][-2:], list(self.release))

    def test_removed_changed_or_unavailable_tag_requires_another_choice(self):
        for result in ((), (scanner.releases.Release(self.release.tag, "3" * 40),), OSError()):
            with self.subTest(result=result), patch.object(scanner, "_show_update_selection"):
                self.visit(result)
                scanner._poll_update()
                self.assertIsNone(scanner.update_dialog.confirmation)
                scanner._update_confirm()
                self.assertIsNone(scanner.update_dialog.deadline)
                self.launch.assert_not_called()

    def test_refresh_invalidates_moved_tag_before_warning_expires(self):
        moved = scanner.releases.Release(self.release.tag, "3" * 40)
        self.visit((moved,))
        scanner._update_confirm()
        self.assertEqual(scanner.update_dialog.deadline, 6.0)
        self.clock.return_value = 6.0
        with patch.object(scanner, "_show_update_selection") as draw:
            scanner._poll_update()
            draw.assert_called_once()
        self.assertEqual(scanner.update_dialog.tags, (moved,))
        self.assertIsNone(scanner.update_dialog.choice)
        self.assertIsNone(scanner.update_dialog.deadline)
        self.launch.assert_not_called()

    def test_late_worker_cannot_write_into_reopened_dialog(self):
        tags = (self.release,)
        with patch.object(scanner.releases, "list_tags", side_effect=[tags, tags, ()]), \
                patch.object(scanner.releases, "current_tag", return_value=None), \
                patch.object(scanner.threading, "Thread") as thread, \
                patch.object(scanner, "_show_update_selection"):
            scanner._enter_update_mode()
            old_worker = thread.call_args.kwargs["target"]
            scanner._update_cancel()
            scanner._enter_update_mode()
            old_worker()
            scanner._poll_update()
            self.assertEqual(scanner.update_dialog.tags, tags)

    def test_completion_cannot_cross_sleep_or_another_visit(self):
        with patch.object(scanner, "_show_update_selection") as draw:
            self.visit(())
            scanner.sleep_mode = True
            scanner._poll_update()
            scanner.sleep_mode = False
            self.assertIsNone(scanner.update_dialog.mailbox)
            self.visit(())
            old = scanner.update_dialog.mailbox
            self.visit((self.release,))
            self.assertIsNot(old, scanner.update_dialog.mailbox)
            scanner._poll_update()
            self.assertEqual(scanner.update_dialog.tags, (self.release,))
            draw.assert_not_called()


class ServiceInstallation(unittest.TestCase):
    def install(self, busy=False, args=()):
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
            return subprocess.run(["/bin/bash", str(script), *args], text=True, capture_output=True,
                                  cwd=folder, env={"PATH": str(folder)})

    def test_refusal_precedes_any_installer_action(self):
        result = self.install(busy=True)
        self.assertEqual(result.returncode, 75)
        self.assertEqual(result.stdout.strip(), "guard install")

    def test_only_managed_updates_defer_the_boot_file_until_healthy(self):
        for args in ((), ("--defer-boot",)):
            result = self.install(args=args)
            self.assertEqual(result.returncode, 0, result.stderr)
            calls = [line for line in result.stdout.splitlines() if line.startswith("sudo ")]
            updates = [line for line in calls if line.endswith("/boot_settings.py")]
            self.assertEqual(updates, [] if args else [calls[-1]])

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
