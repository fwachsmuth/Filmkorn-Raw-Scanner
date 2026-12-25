"""Use temporary drives and the same files that go into the scanner image."""

import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import MagicMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import scanner
import usb_resources as usb


class Resources(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.drive = Path(temp.name) / "usb"
        self.drive.mkdir()
        self.pkg = self.drive / usb.MAC / "Filmkorn Decoder Installer.pkg"
        self.msi = self.drive / usb.WINDOWS / "Filmkorn Decoder Installer.msi"

    def test_copy_reports_real_attempts_and_never_credits_a_detached_drive(self):
        start = MagicMock()
        mount = MagicMock()
        mount.parent.stat.return_value.st_dev = 1
        mounted = os.stat_result((0, 100, 2, 0, 0, 0, 0, 0, 0, 0))
        mount.stat.return_value = mounted
        with patch.multiple(usb, USB=mount, _last_mount=None, _retry_at=0, Path=MagicMock()), \
                patch.object(usb.os.path, "ismount", return_value=False) as connected, \
                patch.object(usb.os, "open", return_value=7), patch.object(usb.os, "close"), \
                patch.object(usb.os, "fstat", return_value=mounted), \
                patch.object(usb, "_sync", side_effect=[False, True, True]) as copy:
            usb.Path.return_value.read_text.return_value = "mnt_id: 21\n"
            self.assertIsNone(usb.sync_usb_resources(False, on_start=start))
            start.assert_not_called()
            connected.return_value = True
            for _ in range(2):
                self.assertIs(usb.sync_usb_resources(False, on_start=start), False)
            self.assertEqual(start.call_count, 1)
            usb._retry_at = 0
            for _ in range(2):
                self.assertIs(usb.sync_usb_resources(False, on_start=start), True)
            self.assertEqual(start.call_count, 2)
            usb.Path.return_value.read_text.return_value = "mnt_id: 22\n"
            mount.stat.return_value = os.stat_result((0, 100, 1, 0, 0, 0, 0, 0, 0, 0))
            self.assertIs(usb.sync_usb_resources(False, on_start=start), False)
            self.assertEqual(start.call_count, 3)
            self.assertEqual(copy.call_count, 3)

    def test_wait_for_drive_and_switch_back(self):
        mounted = False

        refresh = MagicMock()
        with patch.multiple(scanner, create=True, state=scanner.State(), RAW_DIRS_PATH=str(self.drive),
                            storage_location=1, idle_since=None, sleep=MagicMock(),
                            usb_volume=lambda path: "AAAA-2222", _load_target_setting=lambda: 0,
                            shutting_down=False, sleep_mode=False, menu_mode=False,
                            _poll_sleep_button=MagicMock(), show_screen=MagicMock(),
                            _atomic_symlink=MagicMock(), sync_usb_resources=refresh,
                            _is_paired=lambda: True), patch.object(os.path, "ismount", lambda _: mounted), \
                patch.object(scanner.subprocess, "run") as run:
            scanner.switch_lsyncd_config(1)
            scanner.sleep.assert_not_called()
            scanner._poll_sleep_button.assert_not_called()
            refresh.assert_not_called()
            self.assertTrue(scanner.state.target_failed)
            mounted = True
            scanner._poll_target(1)
            scanner.state.target_probe.join(timeout=1)
            scanner._poll_target(2)
            self.assertFalse(scanner.state.target_failed)
            refresh.assert_called_once_with(True, force=True)
            self.assertTrue(run.called)
            scanner.switch_lsyncd_config(1)
            self.assertEqual(refresh.call_count, 2)

    def test_host_uses_paired_resources_over_ethernet(self):
        def transfer(command, **kwargs):
            self.assertIn("ProxyUseFdpass=yes", command[command.index("-e") + 1])
            self.assertIn("--protect-args", command)
            self.assertNotIn("--delete", command)
            self.assertEqual(command[-1], "me@mac.local:/Volumes/Scan Drive/")
            tools, parts = map(Path, command[-3:-1])
            self.assertEqual(tools.name, "Filmkorn Tools")
            self.assertTrue((tools / "Read Me.html").is_file())
            self.check_guides(tools)
            self.assertTrue((tools / "macOS" / self.pkg.name).is_file())
            self.assertTrue((tools / "macOS" / usb.PAIR / "Contents/Resources/install/helper/scanners.py").is_file())
            self.assertTrue(list(parts.rglob("*.stl")))
            raise usb.subprocess.TimeoutExpired(command, 30)

        with patch.object(usb.manage, "is_paired", return_value=True), \
                patch.object(usb.scan_transfer, "Destination") as destination, \
                patch.object(usb.subprocess, "run", side_effect=transfer) as run, self.assertLogs(level="WARNING"):
            usb.sync_host_resources("me@mac.local", "/Volumes/Scan Drive")
        run.assert_called_once()
        destination.return_value.check_host_folder.assert_called_once_with("me@mac.local", "/Volumes/Scan Drive")

    def check_guides(self, tools):
        source = usb.ROOT / "host-computer/helper/tools/guides"
        files = list(usb._scanner_guides(source))
        self.assertEqual(len(files), 2)
        version = files[0].name.split(" - ")[0]
        self.assertRegex(version, r"^Filmkorn Scanner \d+\.\d+\.\d+$")
        for title in ("User Guide", "Bedienungsanleitung"):
            name = f"{version} - {title}.pdf"
            self.assertTrue((tools / name).read_bytes().startswith(b"%PDF-"))
            self.assertEqual(usb._digest(tools / name), usb._digest(source / name))

    def test_only_the_newest_guide_edition_is_distributed(self):
        for version in ("1.9.0", "1.10.0"):
            for title in ("User Guide", "Bedienungsanleitung"):
                (self.drive / f"Filmkorn Scanner {version} - {title}.pdf").touch()
        (self.drive / "Filmkorn Scanner 1.11.0 - Notes.pdf").touch()
        (self.drive / "Filmkorn Scanner 1.11.0 - User Guide.pdf").touch()
        self.assertEqual(list(usb._scanner_guides(self.drive)), sorted(self.drive.glob("*1.10.0*")))

    def test_scanner_guides_follow_updates_without_removing_older_editions(self):
        tools = self.drive / usb.TOOLS
        self.assertTrue(usb._sync(usb.ROOT, self.drive, False))
        self.check_guides(tools)
        current = next(tools.glob("* - User Guide.pdf"))
        self.assertFalse(current.is_symlink())
        current.write_bytes(b"earlier revision")
        old = tools / "Filmkorn Scanner 1.2.0 - User Guide.pdf"
        old.write_bytes(b"annotated")
        self.assertTrue(usb._sync(usb.ROOT, self.drive, True))
        self.check_guides(tools)
        self.assertEqual(old.read_bytes(), b"annotated")

    def test_paired_drive_and_ota(self):
        self.assertTrue(usb._sync(usb.ROOT, self.drive, True))
        self.assertTrue((self.drive / usb.MAC / usb.PAIR / "Contents/Resources/install/helper/registry.py").is_file())
        self.assertFalse((self.drive / "Davinci Resolve Assets").exists())
        self.assertEqual(len(list((self.drive / usb.WINDOWS).glob("*.exe"))), 3)
        self.assertTrue((self.drive / usb.MAC / "Filmkorn DNG Tool.app/Contents/CodeResources").is_file())
        self.assertTrue(list((self.drive / usb.PARTS).rglob("*.stl")))
        expected = {p: p.read_bytes() for p in (self.pkg, self.msi)}
        for path, data in expected.items():
            self.assertGreater(len(data), 100000)
            path.write_bytes(data[:-1] + bytes([data[-1] ^ 1]))
            os.utime(path, (2000000000, 2000000000))
        extra = self.msi.parent / "My installer.msi"
        extra.write_bytes(b"keep")
        self.assertTrue(usb._sync(usb.ROOT, self.drive, True))
        for path, data in expected.items():
            self.assertEqual(path.read_bytes(), data)
        self.assertEqual(extra.read_bytes(), b"keep")
        with patch.object(usb.os, "replace", side_effect=AssertionError("unnecessary copy")):
            self.assertTrue(usb._sync(usb.ROOT, self.drive, True))

    def test_tools_and_guide(self):
        self.assertTrue(usb._sync(usb.ROOT, self.drive, False))
        tools = self.drive / "Filmkorn Tools"
        self.assertEqual(self.pkg.parent, tools / "macOS")
        self.assertEqual(self.msi.parent, tools / "Windows")
        source = usb.ROOT / "host-computer/helper/tools/Filmkorn Decoder/Read Me.html"
        guide = tools / "Read Me.html"
        self.assertFalse(guide.is_symlink())
        self.assertEqual(guide.read_bytes(), source.read_bytes())
        guide.write_text("outdated")
        self.assertTrue(usb._sync(usb.ROOT, self.drive, True))
        self.assertEqual(guide.read_bytes(), source.read_bytes())

    def test_migrate_paired_drive(self):
        self.assertTrue(usb._sync(usb.ROOT, self.drive, False))
        legacy = self.drive / "Filmkorn"
        (self.drive / usb.TOOLS).rename(legacy)
        (legacy / "Read Me.html").unlink()
        # The old Filmkorn folder predates the scanner guides.
        for guide in legacy.glob("*.pdf"):
            guide.unlink()
        with patch.object(usb, "_install", side_effect=OSError("full drive")), self.assertLogs(level="WARNING"):
            self.assertFalse(usb._sync(usb.ROOT, self.drive, True))
        old = legacy / "Windows" / self.msi.name
        self.assertTrue(old.is_file())
        self.assertTrue(usb._sync(usb.ROOT, self.drive, True))
        self.assertFalse(legacy.exists())
        self.assertTrue((self.drive / usb.MAC / usb.PAIR).is_dir())
        old.parent.mkdir(parents=True)
        old.write_text("edited")
        (legacy / "notes").write_text("keep")
        self.assertTrue(usb._sync(usb.ROOT, self.drive, True))
        self.assertEqual(old.read_text(), "edited")
        self.assertEqual((legacy / "notes").read_text(), "keep")

    def test_unpaired_first_connection(self):
        self.assertTrue(usb._sync(usb.ROOT, self.drive, False))
        app = self.drive / usb.MAC / usb.PAIR / "Contents"
        self.assertTrue(os.access(app / "MacOS/InstallRemoteScanning", os.X_OK))
        self.assertTrue(os.access(app / "Resources/install/install_remote_scanning.command", os.X_OK))
        helper = app / "Resources/install/helper"
        self.assertTrue((helper / "pair.sh").is_file())
        # Exercise only the files on the drive, without starting discovery.
        result = subprocess.run([sys.executable, "-B", "-E", "-s", str(helper / "scanners.py"), "--help"],
                                cwd=self.drive, text=True, capture_output=True, check=True, timeout=10)
        self.assertIn("resume", result.stdout)
        self.assertFalse((app.parent / "Icon\r").exists())

    def test_cleanup_respects_edits_and_symlinks(self):
        folder = Path("Davinci Resolve Assets/Node Trees")
        first = self.drive / folder
        first.mkdir(parents=True)
        for name in ("old", "modified", "mine"):
            (first / name).write_text(name)
        digest = usb._digest(first / "old")
        (first / "link").symlink_to(first / "old")
        usb._remove_legacy(self.drive, [(folder / name, digest) for name in ("link", "modified", "old")])
        self.assertEqual(sorted(p.name for p in first.iterdir()), ["link", "mine", "modified"])
        target = self.drive.parent / "outside"
        target.mkdir()
        (target / "old").write_text("old")
        (self.drive / "shortcut").symlink_to(target)
        usb._remove_legacy(self.drive, [(Path("shortcut/old"), digest)])
        self.assertTrue((target / "old").exists())

    def test_failed_upgrade_keeps_previous_file(self):
        self.pkg.parent.mkdir(parents=True)
        self.pkg.write_bytes(b"previous")
        with patch.object(shutil, "copyfileobj", side_effect=OSError("full drive")):
            with self.assertRaises(OSError):
                usb._install(Path(__file__), self.pkg)
        self.assertEqual(self.pkg.read_bytes(), b"previous")
        self.assertEqual(list(self.pkg.parent.iterdir()), [self.pkg])

    def test_migrate_old_tools_without_deleting_personal_files(self):
        old = self.drive / usb.DNG
        shutil.copytree(usb.ROOT / "host-computer/helper/tools" / usb.DNG, old)
        (old / "personal").write_text("keep")
        self.assertTrue(usb._sync(usb.ROOT, self.drive, True))
        self.assertEqual([p.name for p in old.iterdir() if not p.name.startswith(".")], ["personal"])


if __name__ == "__main__":
    unittest.main()
