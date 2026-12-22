"""Only the live controller loop may activate a transfer target."""

import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch, MagicMock

from test_capture import scanner as pi


class Lifecycle(unittest.TestCase):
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
        with patch.multiple(pi, _read_user_and_host=lambda: "user@mac.local",
                            _read_scan_destination=lambda: "/Volumes/My Film", _is_paired=lambda: True), \
                patch.object(pi.manage, "is_paired", return_value=True) as paired, \
                patch.object(pi.subprocess, "run") as run:
            run.return_value.returncode = 0
            self.assertEqual(pi._validate_host_target(), [])
            paired.assert_called_once_with("user@mac.local", "/Volumes/My Film")
            command = run.call_args.args[0]
            self.assertEqual(command[0], "ssh")
            self.assertIn("ProxyUseFdpass=yes", command)
            self.assertIn("StrictHostKeyChecking=yes", command)
            self.assertLessEqual(run.call_args.kwargs["timeout"], 10)
            run.side_effect = subprocess.TimeoutExpired(command, 10)
            with self.assertLogs(level="WARNING"):
                self.assertEqual(pi._validate_host_target(), ["ssh"])

    def test_stale_result_cannot_restart_transfers(self):
        state = pi.State()
        state.target_failed = True
        state.target_probe = MagicMock(target=0, available=True)
        state.target_probe.is_alive.return_value = False
        with patch.multiple(pi, create=True, state=state, _selected_route=lambda: 1,
                            storage_location=0, sleep_mode=True, shutting_down=False,
                            _transfer_busy=lambda: False, _menu_active=lambda: False,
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
                    _transfer_busy=lambda: False, _menu_active=lambda: False, _roll_conflict=lambda: False,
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
