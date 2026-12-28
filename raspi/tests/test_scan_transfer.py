"""Exercise both receivers on disposable files. No SSH server or mounted drive needed."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import scan_transfer as transfer
from pairing import manage


NAME = "2026-12-22 at 14_32_05 @4K"
SECOND = "2026-12-22 at 14_32_05 (2) @4K"
FRAME = "00000001.dng"


@unittest.skipUnless(shutil.which("rsync"), "requires rsync")
class Transfers(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        root = Path(stack.enter_context(tempfile.TemporaryDirectory())).resolve()
        self.queue = root / "RAM disk"
        self.other = root / "second scanner"
        self.drive = root / "Dad's Film & Straße"
        for folder in (self.queue, self.other, self.drive):
            folder.mkdir()
        (root / ".user_and_host").write_text("test@mac.local")
        (root / ".scan_destination").write_text(str(self.drive))
        stack.enter_context(patch.multiple(manage, APP=root, SSH=root, RAMDISK=self.queue,
                                           rsync_path=lambda: shutil.which("rsync"), is_paired=lambda *args: True))
        stack.enter_context(patch.object(transfer, "USB", self.drive))
        # Execute rsync's actual server command locally, including shell quoting.
        shell = root / "ssh"
        shell.write_text("""#!/bin/sh
while [ "$#" -gt 0 ]; do
    case "$1" in
        test@mac.local|mac.local) shift; exec /bin/sh -c "$*" ;;
    esac
    shift
done
exit 255
""")
        shell.chmod(0o700)
        stack.enter_context(patch.dict(os.environ, PATH=str(root) + ":" + os.environ["PATH"]))
        original = transfer.Destination._command

        def command(target, *args, **kwargs):
            cmd = original(target, *args, **kwargs)
            code = transfer.RECEIVER.read_text()
            if target.usb:
                code = "import os; os.path.ismount = lambda p: True\n" + code
                code = code.replace('volume = usb_volume(".")',
                                    'volume = os.environ.get("USB_UUID", "ABCD-1234")')
            if "NO_SPACE" in os.environ:
                code = code.replace("info.f_bavail * info.f_frsize", "0")
            if target.usb:
                return [sys.executable, "-c", code, cmd[-1]]
            cmd[2] = code
            return cmd

        stack.enter_context(patch.object(transfer.Destination, "_command", command))

    def test_mac_probe_distinguishes_a_missing_or_replaced_folder_and_free_space(self):
        dest = transfer.Destination(False)
        def result(writable=True):
            probe = dest.probe_mac(writable=writable)
            self.assertEqual(probe.returncode, 0, probe.stderr)
            return probe.stdout.strip()

        self.assertEqual(result(), "ready")
        self.assertEqual(result(False), "ready")
        self.assertEqual(list(self.drive.iterdir()), [])
        with patch.dict(os.environ, NO_SPACE="1"):
            self.assertEqual(result(), "mac-full")
        dest.pin.write_text(dest._query("identify", "", ""))
        self.drive.rename(self.drive.with_name("Original"))
        self.assertEqual(result(), "mac-folder-missing")
        self.drive.mkdir()
        self.assertEqual(result(), "mac-folder-changed")
        self.assertEqual(list(self.drive.iterdir()), [])
        dest.root = "/Volumes/Filmkorn-absent-" + self.queue.parent.name + "/16 mm"
        self.assertEqual(result(), "mac-drive-missing")

    def test_simultaneous_scanners_and_legacy_folder(self):
        legacy = self.drive / NAME
        legacy.mkdir()
        (legacy / FRAME).write_bytes(b"old")
        for usb in (False, True):
            with self.subTest(usb=usb), ThreadPoolExecutor(2) as pool:
                a, b = list(pool.map(lambda q: transfer.Destination(usb).reserve(q, NAME),
                                     (self.queue, self.other)))
                self.assertNotEqual(a.name, b.name)
                if not usb:
                    self.assertEqual({a.name, b.name}, {SECOND, NAME.replace(" @", " (3) @")})
                self.assertNotEqual(transfer.identity(a), transfer.identity(b))
                (a / FRAME).write_bytes(b"one")
                (b / FRAME).write_bytes(b"two")
                list(pool.map(lambda q: transfer.drain(q, usb), (self.queue, self.other)))
                for folder, data in ((a, b"one"), (b, b"two")):
                    final = self.drive / folder.name
                    self.assertEqual(transfer.identity(folder), transfer.identity(final))
                    self.assertEqual((final / FRAME).read_bytes(), data)
                    self.assertFalse((folder / FRAME).exists())
        self.assertEqual((legacy / FRAME).read_bytes(), b"old")

    def test_usb_conflict_and_retry(self):
        self.check_conflict(True)

    def test_ethernet_conflict_and_retry(self):
        self.check_conflict(False)

    def check_conflict(self, usb):
        folder = transfer.Destination(usb).reserve(self.queue, NAME)
        self.assertEqual(folder.name, NAME)
        source = folder / FRAME
        output = self.drive / NAME / FRAME
        for data in (b"old", b"longer"):
            source.write_bytes(b"new")
            output.write_bytes(data)
            os.utime(output, ns=(source.stat().st_atime_ns, source.stat().st_mtime_ns))
            with self.assertRaises(transfer.Conflict):
                transfer.drain(self.queue, usb)
            self.assertEqual(output.read_bytes(), data)
            self.assertEqual(source.read_bytes(), b"new")
        output.write_bytes(b"new")
        before = output.stat().st_ino
        transfer.drain(self.queue, usb)
        self.assertFalse(source.exists())
        self.assertEqual(output.stat().st_ino, before)

    def test_lost_receipt_then_restart(self):
        folder = transfer.Destination(False).reserve(self.queue, NAME)
        source = folder / FRAME
        source.write_bytes(b"frame")
        run = subprocess.run

        def drop_reply(*args, **kwargs):
            result = run(*args, **kwargs)
            self.assertIn("published ", result.stderr)
            result.stderr = ""
            return result

        with patch.object(subprocess, "run", drop_reply), self.assertRaises(OSError):
            transfer.drain(self.queue, False)
        self.assertEqual(source.read_bytes(), b"frame")
        self.assertEqual((self.drive / NAME / FRAME).read_bytes(), b"frame")
        transfer.drain(self.queue, False)
        self.assertFalse(source.exists())

    def test_replaced_folder_and_unmarked_queue(self):
        folder = transfer.Destination(False).reserve(self.queue, NAME)
        source = folder / FRAME
        source.write_bytes(b"frame")
        marker = self.drive / NAME / transfer.MARKER
        marker.write_text("0" * 32)
        with self.assertRaises(transfer.Conflict):
            transfer.drain(self.queue, False)
        marker.unlink()
        with self.assertRaises(transfer.Conflict):
            transfer.drain(self.queue, False)
        (folder / transfer.MARKER).unlink()
        with self.assertRaises(transfer.Conflict):
            transfer.drain(self.queue, False)
        self.assertFalse((self.drive / NAME / FRAME).exists())
        self.assertEqual(source.read_bytes(), b"frame")

    def test_continuation_checks_both_copies_and_frame_zero(self):
        dest = transfer.Destination(True)
        folder = dest.reserve(self.queue, NAME)
        (folder / "00000000.dng").write_bytes(b"flat")
        (folder / FRAME).write_bytes(b"first")
        transfer.drain(self.queue, True)
        (folder / "00000002.dng").write_bytes(b"second")
        self.assertEqual(dest.resume(self.queue, " @4K", 3), folder)
        for resolution, frame in ((" @4K", 1), (" @4K", 4), (" @2K", 3)):
            with self.assertRaises(transfer.Conflict):
                dest.resume(self.queue, resolution, frame)
        dest.reserve(self.queue, NAME)
        with self.assertRaises(transfer.Conflict):
            dest.resume(self.queue, " @4K", 3)

    def test_resume_rejects_invalid_frames_and_disagreeing_copies(self):
        for usb, queue in ((True, self.queue), (False, self.other)):
            with self.subTest(usb=usb):
                dest = transfer.Destination(usb)
                folder = dest.reserve(queue, NAME)
                source = folder / FRAME
                final = self.drive / folder.name / FRAME
                for path in (source, final):
                    path.mkdir()
                    with self.assertRaises(transfer.Conflict):
                        dest.resume(queue, " @4K", 2)
                    path.rmdir()
                    path.symlink_to(folder / transfer.MARKER)
                    with self.assertRaises(transfer.Conflict):
                        dest.resume(queue, " @4K", 2)
                    path.unlink()
                    path.touch()
                    with self.assertRaises(transfer.Conflict):
                        dest.resume(queue, " @4K", 2)
                    path.unlink()
                source.write_bytes(b"one")
                final.write_bytes(b"two")
                with self.assertRaises(transfer.Conflict):
                    dest.resume(queue, " @4K", 2)
                self.assertEqual(source.read_bytes(), b"one")
                self.assertEqual(final.read_bytes(), b"two")
                final.write_bytes(b"one")
                self.assertEqual(dest.resume(queue, " @4K", 2), folder)

    def test_same_timestamp_shorter_roll_never_inherits_reference_or_tail(self):
        dest = transfer.Destination(False)
        self.drive.chmod(0o700)
        for expected, numbers in ((NAME, range(4)), (SECOND, (1, 2))):
            folder = dest.reserve(self.queue, NAME)
            self.assertEqual(folder.name, expected)
            for i in numbers:
                path = folder / f"{i:08d}.dng"
                path.write_bytes(bytes([i + (10 if expected == NAME else 20)]) * 512)
                os.utime(path, (1000000000, 1000000000))
            transfer.drain(self.queue, False)
            self.assertEqual(list(folder.glob("*.dng")), [])
        for name, result in ((NAME, [10, 11, 12, 13]), (SECOND, [21, 22])):
            frames = sorted((self.drive / name).glob("*.dng"))
            self.assertEqual([p.read_bytes()[-1] for p in frames], result)
        self.assertEqual(self.drive.stat().st_mode & 0o7777, 0o700)

    def test_conflict_after_partial_publication_retries_without_replacing(self):
        folder = transfer.Destination(True).reserve(self.queue, NAME)
        final = self.drive / NAME
        (folder / FRAME).write_bytes(b"first")
        other = "00000002.dng"
        (folder / other).write_bytes(b"second")
        (final / other).write_bytes(b"original")
        with self.assertRaises(transfer.Conflict):
            transfer.drain(self.queue, True)
        self.assertEqual((final / other).read_bytes(), b"original")
        self.assertEqual((folder / other).read_bytes(), b"second")
        inode = (final / FRAME).stat().st_ino
        (final / other).rename(final / "saved")
        transfer.drain(self.queue, True)
        self.assertEqual((final / FRAME).stat().st_ino, inode)
        self.assertEqual((final / other).read_bytes(), b"second")
        self.assertEqual(list(folder.glob("*.dng")), [])

    def test_source_replaced_while_waiting_for_receipt(self):
        folder = transfer.Destination(False).reserve(self.queue, NAME)
        source = folder / FRAME
        source.write_bytes(b"original")
        run = subprocess.run

        def replace_before_reply(*args, **kwargs):
            result = run(*args, **kwargs)
            temp = folder / "other"
            temp.write_bytes(b"new")
            temp.replace(source)
            return result

        with patch.object(subprocess, "run", replace_before_reply), self.assertRaises(transfer.Conflict):
            transfer.drain(self.queue, False)
        self.assertEqual(source.read_bytes(), b"new")
        self.assertEqual((self.drive / NAME / FRAME).read_bytes(), b"original")

    def test_tools_are_not_sent_to_a_replacement_scan_folder(self):
        import usb_resources
        dest = transfer.Destination(False)
        dest.reserve(self.queue, NAME)
        self.drive.rename(self.drive.with_name("original"))
        self.drive.mkdir()
        with self.assertLogs(level="WARNING"):
            usb_resources.sync_host_resources("test@mac.local", str(self.drive))
        self.assertFalse(list(self.drive.iterdir()))

    def test_mac_replaced_roll_folder_with_copied_marker(self):
        folder = transfer.Destination(False).reserve(self.queue, NAME)
        original = self.drive / "original"
        (self.drive / NAME).rename(original)
        shutil.copytree(original, self.drive / NAME)
        (folder / FRAME).write_bytes(b"keep")
        with self.assertRaises(transfer.Conflict):
            transfer.drain(self.queue, False)
        self.assertEqual((folder / FRAME).read_bytes(), b"keep")
        self.assertFalse((self.drive / NAME / FRAME).exists())

    def test_replacement_drive_with_copied_marker(self):
        for usb in (False, True):
            with self.subTest(usb=usb):
                folder = transfer.Destination(usb).reserve(self.queue, NAME)
                source = folder / FRAME
                source.write_bytes(b"frame")
                old = self.drive.with_name("disconnected")
                self.drive.rename(old)
                shutil.copytree(old, self.drive)
                with patch.dict(os.environ, USB_UUID="ABCD-9999"), self.assertRaises(transfer.Conflict):
                    transfer.drain(self.queue, usb)
                self.assertFalse((self.drive / folder.name / FRAME).exists())
                self.assertTrue(source.exists())
                if not usb:
                    with self.assertRaises(transfer.Conflict):
                        transfer.Destination(False).reserve(self.other, NAME)
                shutil.rmtree(self.drive)
                old.rename(self.drive)
                transfer.drain(self.queue, usb)
                self.assertFalse(source.exists())

    def test_retries_without_another_source_event(self):
        for usb in (True, False):
            folder = transfer.Destination(usb).reserve(self.queue, NAME)
            source = folder / FRAME
            source.write_bytes(b"frame")
            final = self.drive / folder.name / FRAME
            error = self.queue.parent / "error"
            send = transfer.Destination.send
            waits = []

            def fail_until_reconnected(*args):
                if len(waits) < 6:
                    raise PermissionError("drive unavailable")
                send(*args)

            def wait(delay):
                self.assertIn(FRAME, error.read_text())
                self.assertIn("drive unavailable", error.read_text())
                self.assertTrue(source.exists())
                waits.append(delay)
                self.assertLessEqual(len(waits), 6)

            with patch.object(transfer, "ERROR", error), patch.object(transfer.time, "sleep", wait), \
                    patch.object(transfer.Destination, "send", fail_until_reconnected):
                transfer.run(self.queue, usb)
            self.assertEqual(waits, [2, 4, 8, 16, 30, 30])
            self.assertEqual(final.read_bytes(), b"frame")
            self.assertFalse(source.exists())
            self.assertFalse(error.exists())

    def test_capacity_checked_at_start_resume_and_each_batch(self):
        for usb in (False, True):
            dest = transfer.Destination(usb)
            with patch.dict(os.environ, NO_SPACE="1"), self.assertRaisesRegex(OSError, "space"):
                dest.reserve(self.queue, NAME)
            folder = dest.reserve(self.queue, NAME)
            source = folder / FRAME
            source.write_bytes(b"keep")
            with patch.dict(os.environ, NO_SPACE="1"):
                with self.assertRaisesRegex(OSError, "space"):
                    dest.resume(self.queue, " @4K", 2)
                with self.assertRaises(OSError):
                    transfer.drain(self.queue, usb)
            self.assertEqual(source.read_bytes(), b"keep")
            transfer.drain(self.queue, usb)
            shutil.rmtree(folder)

    def test_missing_mac_folder_stays_missing(self):
        dest = transfer.Destination(False)
        self.drive.rmdir()
        with self.assertRaises(OSError):
            dest.reserve(self.queue, NAME)
        self.assertFalse(self.drive.exists())
        self.assertFalse(list(self.queue.iterdir()))

    def test_log_export_shares_queue_without_overwriting_or_blocking_scans(self):
        log = self.queue / "scan-log-20261222-1432.zip"
        (self.drive / log.name).write_bytes(b"old")
        log.write_bytes(b"new")
        transfer.drain(self.queue, True)
        self.assertFalse(log.exists())
        self.assertEqual((self.drive / log.name).read_bytes(), b"old")
        self.assertEqual((self.drive / "scan-log-20261222-1432 (2).zip").read_bytes(), b"new")

    def test_queued_batch_excludes_incomplete_files(self):
        folder = transfer.Destination(False).reserve(self.queue, NAME)
        (folder / "unfinished.part").write_bytes(b"partial")
        for i in range(13):
            (folder / f"{i:08d}.dng").write_bytes(bytes([i]))
        with patch.object(subprocess, "run", wraps=subprocess.run) as run:
            transfer.drain(self.queue, False)
        self.assertEqual(run.call_count, 2)
        self.assertEqual(len(list((self.drive / NAME).glob("*.dng"))), 13)
        self.assertEqual((folder / "unfinished.part").read_bytes(), b"partial")
        self.assertFalse((self.drive / NAME / "unfinished.part").exists())
