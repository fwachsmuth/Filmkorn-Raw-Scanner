"""Exercise both receivers on disposable files. No SSH server or mounted drive needed."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
import json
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
from roll_receiver import clip_prefix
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
        stack.enter_context(patch.multiple(transfer, USB=self.drive, LAST_ROLL=root / "settings/last-roll"))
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

    def output(self, folder, name=FRAME, part=1):
        prefix = clip_prefix(transfer.queued_roll(folder)["number"], part)
        return self.drive / folder.name / f"Part {part:02d}" / (prefix + name)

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
            with self.subTest(usb=usb), ThreadPoolExecutor(2) as pool, \
                    patch.object(transfer, "_next_roll_number", return_value=7):
                a, b = list(pool.map(lambda q: transfer.Destination(usb).reserve(q, NAME),
                                     (self.queue, self.other)))
                self.assertNotEqual(a.name, b.name)
                if not usb:
                    self.assertEqual({a.name, b.name}, {SECOND, NAME.replace(" @", " (3) @")})
                self.assertNotEqual(transfer.identity(a), transfer.identity(b))
                self.assertEqual(self.output(a).name, self.output(b).name)
                (a / FRAME).write_bytes(b"one")
                (b / FRAME).write_bytes(b"two")
                list(pool.map(lambda q: transfer.drain(q, usb), (self.queue, self.other)))
                for folder, data in ((a, b"one"), (b, b"two")):
                    final = self.drive / folder.name
                    self.assertEqual(transfer.identity(folder), transfer.identity(final))
                    self.assertEqual(self.output(folder).read_bytes(), data)
                    self.assertFalse((folder / FRAME).exists())
        self.assertEqual((legacy / FRAME).read_bytes(), b"old")

    def test_roll_number_persists_across_destinations_and_wraps_after_999(self):
        for usb, previous, expected in ((True, None, 1), (False, None, 2), (True, "998", 999),
                                        (False, None, 1), (True, "damaged", 1)):
            if previous:
                transfer.LAST_ROLL.write_text(previous)
            folder = transfer.Destination(usb).reserve(self.queue, NAME)
            self.assertEqual(transfer.queued_roll(folder)["number"], expected)
            self.assertEqual(transfer.LAST_ROLL.read_text().strip(), str(expected))
            (folder / FRAME).write_bytes(b"frame")
            transfer.drain(self.queue, usb)
            path = self.drive / folder.name / "Part 01" / f"R{expected:03d}-P01_00000001.dng"
            self.assertEqual(path.read_bytes(), b"frame")

    def test_invalid_queued_number_never_renames_or_discards_a_frame(self):
        folder = transfer.Destination(True).reserve(self.queue, NAME)
        record = transfer.queued_roll(folder)
        (folder / FRAME).write_bytes(b"frame")
        for number in (None, True, 0, 1000, "002"):
            record["number"] = number
            (folder / transfer.MARKER).write_text(json.dumps(record))
            with self.assertRaises(transfer.Conflict):
                transfer.drain(self.queue, True)
            self.assertEqual((folder / FRAME).read_bytes(), b"frame")
            self.assertFalse(any((self.drive / NAME).rglob("*.dng")))

    def test_parts_and_continuous_numbers_with_and_without_reference(self):
        for usb, resolution in ((True, "@4K"), (False, "@2K")):
            for flat in (False, True):
                with self.subTest(usb=usb, flat=flat):
                    dest = transfer.Destination(usb)
                    folder = dest.reserve(self.queue, NAME.replace("@4K", resolution))
                    roll = self.drive / folder.name
                    groups = {1: [1, 9999, 10000], 2: [10001, 10002, 20000], 3: [20001],
                              7: [60001, 65535, 65536], 100: [990001], 10000: [99990001, 99999999]}
                    if flat:
                        groups[1].insert(0, 0)
                    for numbers in groups.values():
                        for n in numbers:
                            (folder / f"{n:08d}.dng").write_text(str(n))
                    self.assertFalse(any(p.is_dir() for p in folder.iterdir()))
                    batches = [[int(p.stem) for p in paths] for *_, paths in transfer.batches(self.queue)]
                    self.assertEqual(batches, list(groups.values()))
                    transfer.drain(self.queue, usb)
                    self.assertEqual(list(folder.iterdir()), [folder / transfer.MARKER])
                    self.assertFalse(list(roll.glob("*.dng")))
                    self.assertEqual({p.name for p in roll.iterdir() if p.is_dir()},
                                     {f"Part {part:02d}" for part in groups})
                    code = f'R{transfer.queued_roll(folder)["number"]:03d}'
                    for part, numbers in groups.items():
                        frames = sorted((roll / f"Part {part:02d}").glob("*.dng"))
                        self.assertEqual([p.name for p in frames],
                                         [f"{code}-P{part:02d}_{n:08d}.dng" for n in numbers])
                        self.assertEqual([int(p.read_text()) for p in frames], numbers)

    def test_retry_at_part_boundary_after_disconnect_and_lost_receipt(self):
        for usb in (True, False):
            with self.subTest(usb=usb):
                folder = transfer.Destination(usb).reserve(self.queue, NAME)
                for n in (1, 10000, 10001, 10002):
                    (folder / f"{n:08d}.dng").write_text(str(n))
                run = subprocess.run
                calls = []

                def interrupt(*args, **kwargs):
                    calls.append(1)
                    if len(calls) == 2:
                        raise OSError("disconnected")
                    result = run(*args, **kwargs)
                    self.assertIn("published ", result.stderr)
                    if len(calls) == 3:
                        result.stderr = ""
                    return result

                with patch.object(subprocess, "run", interrupt):
                    with self.assertRaisesRegex(OSError, "disconnected"):
                        transfer.drain(self.queue, usb)
                    self.assertEqual(sorted(p.name for p in folder.glob("*.dng")),
                                     ["00010001.dng", "00010002.dng"])
                    self.assertFalse((self.drive / folder.name / "Part 02").exists())
                    last = self.output(folder, "00010000.dng")
                    self.assertEqual(last.read_text(), "10000")
                    transfer.LAST_ROLL.write_text("888")
                    with self.assertRaisesRegex(OSError, "receipt"):
                        transfer.drain(self.queue, usb)
                    first = self.output(folder, "00010001.dng", 2)
                    self.assertEqual(first.name[:4], last.name[:4])
                    self.assertEqual(first.read_text(), "10001")
                    self.assertTrue((folder / "00010001.dng").exists())
                    before = [p.stat().st_ino for p in (last, first)]
                    transfer.drain(self.queue, usb)
                    self.assertEqual([p.stat().st_ino for p in (last, first)], before)
                    self.assertEqual(list(folder.glob("*.dng")), [])
                    self.assertEqual(len(list((self.drive / folder.name).rglob("*.dng"))), 4)

    def test_missing_swapped_or_linked_part_keeps_queued_frames(self):
        for usb in (True, False):
            folder = transfer.Destination(usb).reserve(self.queue, NAME)
            (folder / FRAME).write_bytes(b"first")
            transfer.drain(self.queue, usb)
            part = self.drive / folder.name / "Part 01"
            saved = part.rename(part.with_name("saved"))
            source = folder / "00000002.dng"
            source.write_bytes(b"second")
            with self.assertRaises(transfer.Conflict):
                transfer.drain(self.queue, usb)
            part.symlink_to(saved, target_is_directory=True)
            with self.assertRaises(transfer.Conflict):
                transfer.drain(self.queue, usb)
            part.unlink()
            saved.rename(part)
            source.rename(folder / "00010001.dng")
            second = part.with_name("Part 02")
            second.mkdir()
            for marked in (False, True):
                if marked:
                    shutil.copy(part / transfer.MARKER, second / transfer.MARKER)
                with self.assertRaises(transfer.Conflict):
                    transfer.drain(self.queue, usb)
                self.assertEqual((folder / "00010001.dng").read_bytes(), b"second")
                self.assertFalse(list(second.glob("*.dng")))
            shutil.rmtree(second)
            transfer.drain(self.queue, usb)
            self.assertEqual(self.output(folder, "00010001.dng", 2).read_bytes(), b"second")

    def test_usb_conflict_and_retry(self):
        self.check_conflict(True)

    def test_ethernet_conflict_and_retry(self):
        self.check_conflict(False)

    def check_conflict(self, usb):
        folder = transfer.Destination(usb).reserve(self.queue, NAME)
        self.assertEqual(folder.name, NAME)
        source = folder / FRAME
        (folder / "00000000.dng").write_bytes(b"flat")
        transfer.drain(self.queue, usb)
        output = self.output(folder)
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
        self.assertEqual(self.output(folder).read_bytes(), b"frame")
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
        self.assertFalse(any((self.drive / NAME).rglob("*.dng")))
        self.assertEqual(source.read_bytes(), b"frame")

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
            frames = sorted((self.drive / name / "Part 01").glob("*.dng"))
            self.assertEqual([p.read_bytes()[-1] for p in frames], result)
        self.assertEqual(self.drive.stat().st_mode & 0o7777, 0o700)

    def test_conflict_after_partial_publication_retries_without_replacing(self):
        folder = transfer.Destination(True).reserve(self.queue, NAME)
        (folder / "00000000.dng").write_bytes(b"flat")
        transfer.drain(self.queue, True)
        first = self.output(folder)
        (folder / FRAME).write_bytes(b"first")
        other = "00000002.dng"
        (folder / other).write_bytes(b"second")
        second = self.output(folder, other)
        second.write_bytes(b"original")
        with self.assertRaises(transfer.Conflict):
            transfer.drain(self.queue, True)
        self.assertEqual(second.read_bytes(), b"original")
        self.assertEqual((folder / other).read_bytes(), b"second")
        inode = first.stat().st_ino
        second.rename(second.with_name("saved"))
        transfer.drain(self.queue, True)
        self.assertEqual(first.stat().st_ino, inode)
        self.assertEqual(second.read_bytes(), b"second")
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
        self.assertEqual(self.output(folder).read_bytes(), b"original")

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
        self.assertFalse(any((self.drive / NAME).rglob("*.dng")))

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
                self.assertFalse(any((self.drive / folder.name).rglob("*.dng")))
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
            final = self.output(folder)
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

    def test_capacity_checked_at_start_and_each_batch(self):
        for usb in (False, True):
            dest = transfer.Destination(usb)
            with patch.dict(os.environ, NO_SPACE="1"), self.assertRaisesRegex(OSError, "space"):
                dest.reserve(self.queue, NAME)
            folder = dest.reserve(self.queue, NAME)
            source = folder / FRAME
            source.write_bytes(b"keep")
            with patch.dict(os.environ, NO_SPACE="1"):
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
        self.assertEqual(len(list((self.drive / NAME / "Part 01").glob("*.dng"))), 13)
        self.assertEqual((folder / "unfinished.part").read_bytes(), b"partial")
        self.assertFalse((self.drive / NAME / "unfinished.part").exists())
