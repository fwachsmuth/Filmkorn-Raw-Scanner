"""Only the live controller loop may activate a transfer target."""

import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch, MagicMock

from test_capture import scanner as pi


class Lifecycle(unittest.TestCase):
    def test_only_pi5_with_explicit_low_usb_limit_gets_the_notice(self):
        limited = pi.scanner_identity.usb_power_limited
        with tempfile.TemporaryDirectory() as temp:
            tree = Path(temp)
            limit = tree / "chosen/power/usb_max_current_enable"
            limit.parent.mkdir(parents=True)
            self.assertFalse(limited(tree))
            for model in ("4 Model B Rev 1.5", "500 Rev 1.0", "Compute Module 5", "5 Model B Rev 1.1"):
                (tree / "model").write_bytes(f"Raspberry Pi {model}\0".encode())
                for value in (b"", b"0", bytes(3), bytes(5), (1).to_bytes(4, "big"), bytes(4)):
                    with self.subTest(model=model, limit=value):
                        limit.write_bytes(value)
                        self.assertEqual(limited(tree), model.startswith("5 ") and value == bytes(4))
            limit.unlink()
            self.assertFalse(limited(tree))

    def test_mount_probe_does_not_queue_behind_hotplug_check(self):
        with tempfile.TemporaryDirectory() as temp, patch.multiple(
                pi, USB_CHECKING=Path(temp) / "checking", USB_FAILED=Path(temp) / "failed",
                sleep_mode=False, _usb_checked=lambda: False, _find_usb_disk_name=lambda: "sda"), \
                patch.object(pi.subprocess, "run") as run:
            pi.USB_CHECKING.write_text("sda\n")
            self.assertFalse(pi._ensure_usb_mount())
            run.assert_not_called()
            pi.USB_CHECKING.unlink()
            run.return_value.returncode = 0
            self.assertFalse(pi._ensure_usb_mount())
            self.assertEqual(run.call_args.kwargs["timeout"], 30 * 60)

    def test_driver_load_precedes_shutdown_handler_and_power_up(self):
        drivers = {"RPi": MagicMock(), "RPi.GPIO": MagicMock(), "smbus2": MagicMock(), "picamera2": None}
        with tempfile.TemporaryDirectory() as temp, patch.object(pi, "_instance", None), \
                patch.object(pi, "PID_FILE_PATH", str(Path(temp) / "pid")), \
                patch.object(pi.signal, "signal") as install, patch.object(pi, "clear_tty1") as tty, \
                patch.multiple(pi, create=True, GPIO=None, SMBus=None), patch.dict(sys.modules, drivers):
            with self.assertRaises(ImportError):
                pi.setup()
            with pi._instance:
                install.assert_not_called()
                tty.assert_not_called()

    def test_instance_lock_through_shutdown(self):
        with tempfile.TemporaryDirectory() as temp, patch.object(pi, "_instance", None), \
                patch.object(pi, "PID_FILE_PATH", str(Path(temp) / "pid")), \
                patch.object(pi.signal, "signal"), patch.object(pi, "shutting_down", False), \
                patch.object(pi, "shutdown_requested_at", None):
            claim = ["python3", "-c", "import fcntl,sys; f=open(sys.argv[1]); "
                     "fcntl.flock(f,fcntl.LOCK_EX|fcntl.LOCK_NB)", pi.PID_FILE_PATH]
            pi._claim_instance()
            with pi._instance:
                self.assertEqual(Path(pi.PID_FILE_PATH).read_text(), str(os.getpid()))
                with patch.object(pi, "clear_tty1") as tty, self.assertRaises(SystemExit):
                    pi.setup()
                tty.assert_not_called()
                pi._request_shutdown()
                self.assertNotEqual(subprocess.run(claim, capture_output=True).returncode, 0)
            subprocess.run(claim, check=True)

    def test_host_test_uses_pinned_ethernet_and_has_deadline(self):
        with tempfile.TemporaryDirectory() as temp, patch.object(pi, "_is_paired", return_value=True), \
                patch.object(pi.ethernet_recovery, "link_issue", return_value=None), \
                patch.multiple(pi.manage, APP=Path(temp), SSH=Path(temp)), \
                patch.object(pi.manage, "is_paired", return_value=True) as paired, \
                patch.object(pi.subprocess, "run") as run:
            (Path(temp) / ".user_and_host").write_text("user@mac.local")
            (Path(temp) / ".scan_destination").write_text("/Volumes/My Film")
            run.return_value.returncode = 0
            run.return_value.stdout = "ready\n"
            self.assertIsNone(pi._validate_host_target())
            paired.assert_called_once_with("user@mac.local", "/Volumes/My Film")
            command = run.call_args.args[0]
            self.assertEqual(command[0], "ssh")
            self.assertIn("ProxyUseFdpass=yes", command)
            self.assertIn("StrictHostKeyChecking=yes", command)
            self.assertLessEqual(run.call_args.kwargs["timeout"], 10)
            run.side_effect = subprocess.TimeoutExpired(command, 10)
            self.assertEqual(pi._validate_host_target(), "mac-unreachable")

    def test_paired_host_check_blocks_start_without_a_false_stall(self):
        state = pi.State()
        state.transfer.busy = MagicMock(return_value=False)
        state.target_failed = True
        probe = MagicMock(target=0, available=False, error_screen="mac-unreachable")
        probe.is_alive.return_value = True
        screens = []

        def display(screen):
            screens.append(screen)
            pi.current_screen = screen

        with patch.multiple(pi, create=True, state=state, _selected_route=lambda: 0,
                            _is_paired=lambda: True, _menu_active=lambda: False, menu_mode=False,
                            _roll_conflict=lambda: False,
                            sleep_mode=False, shutting_down=False, ethernet_sync_ready=False,
                            ready_to_scan=False, storage_location=None, current_screen=None,
                            _TargetProbe=MagicMock(return_value=probe), show_screen=display,
                            _end_transport=MagicMock(), _atomic_symlink=MagicMock(),
                            last_shutter_value=None), patch.object(pi.subprocess, "run"), \
                patch.object(pi.threading, "Thread"):
            self.assertIs(pi._poll_target(1), pi.TargetOutcome.WAITING)
            pi.show_ready_to_scan()  # Startup asks for the first screen before the probe finishes.
            self.assertIs(pi._poll_target(2), pi.TargetOutcome.WAITING)
            with self.assertLogs(level="WARNING"):
                self.assertFalse(state._claim_storage(pi.Command.SCAN_REJECTED))
            self.assertEqual(screens, ["checking-host"])
            self.assertFalse(pi.ready_to_scan)
            self.assertIsNone(pi.storage_location)
            probe.is_alive.return_value = False
            pi._poll_target(3)
            self.assertEqual(screens[-1], "mac-unreachable")
            pi._poll_target(5)
            self.assertEqual(screens, ["checking-host", "mac-unreachable"])
            probe.available = True
            self.assertIs(pi._poll_target(6), pi.TargetOutcome.ACTIVE)
            self.assertEqual(screens[-1], "ready-to-scan-net")
            self.assertTrue(pi.ethernet_sync_ready)
            self.assertIsNone(state.host_error_screen)

    def test_empty_gate_report_during_startup_survives_host_check(self):
        state = pi.State()
        state.transfer.busy = MagicMock(return_value=False)
        state.target_failed = True
        state.target_probe = MagicMock(target=0, available=True)
        state.target_probe.is_alive.return_value = False
        with patch.multiple(pi, create=True, state=state, _selected_route=lambda: 0,
                            _is_paired=lambda: True, _menu_active=lambda: False, menu_mode=False,
                            sleep_mode=False, shutting_down=False,
                            ethernet_sync_ready=False, ready_to_scan=False, storage_location=None,
                            current_screen="checking-host", last_status_screen=None, filmend_stored_idx=0,
                            show_screen=MagicMock(), _atomic_symlink=MagicMock()), \
                patch.object(pi.subprocess, "run"), patch.object(pi.threading, "Thread"):
            pi.showInsertFilm()
            pi.show_screen.assert_not_called()
            self.assertIs(pi._poll_target(1), pi.TargetOutcome.ACTIVE)
            pi.show_screen.assert_called_once_with("insert-film")
            self.assertFalse(pi.ready_to_scan)

    def test_stale_result_cannot_restart_transfers(self):
        state = pi.State()
        state.transfer.busy = MagicMock(return_value=False)
        state.target_failed = True
        state.target_probe = MagicMock(target=0, available=True)
        state.target_probe.is_alive.return_value = False
        with patch.multiple(pi, create=True, state=state, _selected_route=lambda: 1,
                            storage_location=0, sleep_mode=True, shutting_down=False,
                            _menu_active=lambda: False,
                            switch_lsyncd_config=MagicMock(), show_screen=MagicMock(),
                            _TargetProbe=MagicMock(), ethernet_sync_ready=False):
            pi._poll_target(1)
            pi.sleep_mode = False
            pi._poll_target(2)
            pi._TargetProbe.assert_called_once_with(1)
            pi.switch_lsyncd_config.assert_not_called()

    def test_failed_or_superseded_restart_never_admits_a_roll(self):
        for failure in ("restart", "switch", "shutdown", "unmount"):
            state = pi.State()
            state.transfer.busy = MagicMock(return_value=False)
            mounted = True
            route = 1

            def restart(*args, **kwargs):
                nonlocal route, mounted
                self.assertIsNone(pi.storage_location)
                self.assertEqual(state.requested_target, 1)
                if failure == "restart":
                    raise subprocess.TimeoutExpired("restart", 10)
                if failure == "switch":
                    route = 0
                if failure == "shutdown":
                    pi.shutting_down = True
                if failure == "unmount":
                    mounted = False

            with self.subTest(failure=failure), patch.multiple(
                    pi, create=True, state=state, _selected_route=lambda: route, _usb_checked=lambda: mounted,
                    storage_location=0, ethernet_sync_ready=True, sleep_mode=False, shutting_down=False,
                    _menu_active=lambda: False, _roll_conflict=lambda: False,
                    _is_paired=lambda: True, _end_transport=MagicMock(), _atomic_symlink=MagicMock(),
                    ready_to_scan=True, show_screen=MagicMock(), sync_usb_resources=MagicMock()), \
                    patch.object(pi.subprocess, "run", side_effect=restart):
                expected = {"restart": pi.TargetOutcome.FAILED, "shutdown": pi.TargetOutcome.BUSY}
                self.assertIs(pi.switch_lsyncd_config(1), expected.get(failure, pi.TargetOutcome.WAITING))
                self.assertIsNone(pi.storage_location)
                self.assertEqual(state.requested_target, route)
                self.assertTrue(state.target_failed)
                self.assertFalse(pi.ethernet_sync_ready)
                self.assertFalse(state._claim_storage(pi.Command.SCAN_REJECTED))
                pi.sync_usb_resources.assert_not_called()
