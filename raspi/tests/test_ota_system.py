"""Offline admission, package policy and scanner interlock tests."""

from contextlib import nullcontext
import hashlib
from pathlib import Path
import tempfile
import unittest
from unittest.mock import MagicMock, patch

from test_capture import scanner
import system_update as system


class PackagePolicy(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)

    def test_inventory_is_order_independent_and_recovery_only_admits_known_damage(self):
        # C sorting the full line also matters for prefixes like apt and apt-utils.
        rows = "ii apt=1\nii apt-utils=2\nii rsync=3\nrc old=4"
        expected = hashlib.sha256(b"apt-utils=2\napt=1\nrsync=3\n").hexdigest()
        with patch.object(system, "read", return_value=rows) as read:
            self.assertEqual(system.inventory(), expected)
            for status in ("iUR", "iU ", "iF ", "iHR"):
                read.return_value = rows.replace("ii rsync", status + "rsync")
                with self.assertRaises(RuntimeError):
                    system.inventory()
                self.assertEqual(system.inventory(recovery=True), expected)
            for status in ("iU ", "it ", "hi "):
                read.return_value = rows.replace("ii apt=", status + "apt=")
                with self.assertRaises(RuntimeError):
                    system.inventory(recovery=True)

    def test_rejects_bad_bytes_and_extra_package_actions(self):
        path = self.root / system.DEB
        path.write_bytes(b"x" * system.PACKAGE["bytes"])
        with self.assertRaisesRegex(RuntimeError, "download"):
            system.verify_deb(path)
        exact = (f"Inst rsync [{system.OLD}] ({system.NEW} local-deb [arm64])\n"
                 f"Conf rsync ({system.NEW} local-deb [arm64])")
        with patch.object(system, "verify_deb"), patch.object(system, "read", return_value=exact) as read:
            system.simulate(path)
            self.assertIn("--no-download", read.call_args.args)
            for extra in ("Remv openssh-server", "Purg rsync", "Inst extra", "Conf old"):
                read.return_value = exact + "\n" + extra
                with self.assertRaises(RuntimeError):
                    system.simulate(path)
            read.return_value = exact.replace(system.NEW, system.OLD)
            with self.assertRaises(RuntimeError):
                system.simulate(path)

    def test_boot_mount_board_kernel_and_free_space(self):
        model = self.root / "model"
        model.write_text("Raspberry Pi Compute Module 4 Rev 1.1\0")
        for file in ("cmdline.txt", "config.txt"):
            (self.root / file).touch()
        def query(command, *args):
            return {"dpkg": "arm64", "findmnt": "vfat /", "systemctl": "inactive"}[command]
        with patch.multiple(system, MODEL=model, BOOT=self.root, read=query), \
                patch.object(Path, "is_mount", return_value=True) as mount, \
                patch.object(system.platform, "freedesktop_os_release", return_value={"ID": "debian", "VERSION_ID": "13"}), \
                patch.object(system.platform, "release", return_value="6.12.47+rpt-rpi-v8") as kernel, \
                patch.object(system.shutil, "disk_usage", return_value=MagicMock(free=2**30)) as disk:
            system.check_platform()
            mount.return_value = False
            with self.assertRaisesRegex(RuntimeError, "Boot"):
                system.check_platform()
            mount.return_value = True
            disk.return_value.free = 1024
            with self.assertRaisesRegex(RuntimeError, "space"):
                system.check_platform()
            disk.return_value.free = 2**30
            model.write_text("Raspberry Pi 5 Model B Rev 1.0")
            with self.assertRaisesRegex(RuntimeError, "kernel"):
                system.check_platform()
            kernel.return_value = "6.12.47+rpt-rpi-2712"
            system.check_platform()
            model.write_text("Raspberry Pi Compute Module 4S Rev 1.0")
            with self.assertRaisesRegex(RuntimeError, "board"):
                system.check_platform()

    def test_busy_or_already_current_never_contacts_package_server(self):
        with patch.object(system, "check_platform"), patch.object(system, "urlopen") as fetch, \
                patch.object(system, "package_lock", side_effect=BlockingIOError) as lock:
            with self.assertRaises(BlockingIOError):
                system.stage(self.root, "v1.5.1")
            lock.side_effect = None
            lock.return_value = nullcontext()
            with patch.object(system, "healthy", return_value=system.AFTER):
                self.assertFalse(system.stage(self.root, "v1.5.1"))
            fetch.assert_not_called()

    def test_guard_does_not_dispatch_scan_pairing_or_sleep(self):
        hold = self.root / "hold"
        hold.touch()
        state = scanner.State()
        state.system_check = state.startup_confirmed = True
        with patch.multiple(scanner, create=True, state=state, shutting_down=False, loop=MagicMock(),
                            _poll_sleep_button=MagicMock(), _refresh_pairing_requests=MagicMock()), \
                patch.object(system, "HOLD", hold), patch.object(scanner.time, "sleep"):
            self.assertTrue(scanner.ServiceCycle().step(3))
            scanner.loop.assert_not_called()
            scanner._poll_sleep_button.assert_not_called()
            scanner._refresh_pairing_requests.assert_not_called()

    def test_startup_requires_a_frame_and_idle_motor_for_the_package_step(self):
        state = scanner.State()
        state.system_check = True
        state.panel = MagicMock(event=0)
        camera = MagicMock()
        with patch.multiple(scanner, create=True, state=state, shutting_down=False, no_camera=False, camera=camera,
                            _poll_overlay=MagicMock(), _poll_controller=MagicMock(), _ack_panel=MagicMock(),
                            _transport_stopped=MagicMock(return_value=False), _notify_ready=MagicMock()):
            camera.capture_metadata.return_value = {}
            with self.assertRaisesRegex(RuntimeError, "camera"):
                scanner.loop()
            camera.capture_metadata.return_value = {"SensorTimestamp": 100}
            with self.assertRaisesRegex(RuntimeError, "transport"):
                scanner.loop()
            scanner._notify_ready.assert_not_called()
            scanner._transport_stopped.return_value = True
            scanner.loop()
            scanner._notify_ready.assert_called_once()
