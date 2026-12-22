"""Exercise the controller's single-use read buffer without scanner hardware."""

from contextlib import nullcontext
from pathlib import Path
import sys
import os
import tempfile
import unittest
from unittest.mock import MagicMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
hardware = ("RPi", "RPi.GPIO", "smbus2", "picamera2", "libcamera")
with patch.dict(sys.modules, {name: MagicMock() for name in hardware}):
    import scanner

Command = scanner.Command


class EEPROM(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "setting"
        self.memory = bytearray(b"\xff" * 1019)
        self.pending = None
        self.writes = []
        self.reads = []
        self.bus = MagicMock()
        self.bus.write_i2c_block_data.side_effect = self.request
        self.bus.read_i2c_block_data.side_effect = self.read
        self.bus.write_byte.side_effect = self.wipe
        settings = patch.multiple(scanner, create=True, arduino=self.bus, arduino_i2c_address=42,
                                  EEPROM_BACKUP_FILES=[(5, str(self.path))], _eeprom_restore_pending=True)
        for mock in (settings, patch.object(scanner.time, "sleep")):
            mock.start()
            self.addCleanup(mock.stop)

    def request(self, address, command, payload):
        self.assertEqual(address, 42)
        offset = (payload[0] << 8) | payload[1]
        if command == Command.EEPROM_WRITE_CHUNK.value:
            self.assertEqual(payload[-1], scanner._crc8(payload[:-1]))
            payload = payload[:-1]
            self.writes.append(offset)
            self.memory[offset:offset + len(payload) - 2] = bytes(payload[2:])
        else:
            self.assertEqual(command, Command.EEPROM_READ_CHECKED.value)
            self.assertEqual(payload[3] & 0xF0, 0xE0)
            self.reads.append(offset)
            frame = [payload[3], *payload[:2], *self.memory[offset:offset + payload[2]]]
            self.pending = frame + [scanner._crc8(frame)]

    def read(self, address, command, length):
        self.assertEqual(command, Command.EEPROM_REPLY.value)
        self.assertLessEqual(length, 32)
        data, self.pending = self.pending, None
        self.assertEqual(len(data), length)
        return data

    def wipe(self, address, command):
        self.assertEqual(command, Command.EEPROM_WIPE.value)
        self.memory[0] = 0

    def test_bad_motor_setting_cannot_replace_a_valid_one(self):
        motor = scanner.EEPROM_FILE_MOTOR_CALIB
        with patch.multiple(scanner, MOTOR_CALIB_FILE=str(self.path),
                            EEPROM_BACKUP_FILES=[(motor, str(self.path))],
                            show_screen=MagicMock(), show_ready_to_scan=MagicMock()):
            scanner._save_motor_calib(174)
            previous = bytes(self.memory)
            with self.assertLogs(level="WARNING"):
                scanner._save_motor_calib(255)
            scanner.show_screen.assert_called_once_with("motor-calibration-failed")
            self.assertEqual(scanner._load_motor_calib(), 174)
            self.assertEqual(bytes(self.memory), previous)
            self.path.write_text("255")
            scanner._eeprom_restore_pending = True
            scanner._eeprom_backup_all()
            self.assertEqual(scanner._load_motor_calib(), 174)
            self.assertEqual(bytes(self.memory), previous)
            self.path.unlink()
            self.memory[6:9] = b"255"
            scanner._eeprom_restore_pending = True
            scanner._eeprom_backup_all()
            self.assertFalse(self.path.exists())
            self.assertEqual(scanner._load_motor_calib(), scanner.MOTOR_CALIB_DEFAULT)
            self.assertNotIn(motor, scanner._eeprom_read_image()[1])

    def test_two_io_errors_retry_only_the_failed_chunk(self):
        def fail_twice(address, command, payload):
            self.request(address, command, payload)
            if command == Command.EEPROM_WRITE_CHUNK.value and self.writes.count(268) in (1, 2):
                raise OSError(5, "Input/output error")

        self.bus.write_i2c_block_data.side_effect = fail_twice
        with self.assertLogs(level="WARNING") as logs:
            self.assertTrue(scanner._eeprom_write_bytes(240, bytes(range(60))))
        self.assertEqual(self.writes, [240, 268, 268, 268, 296])
        self.assertEqual(self.reads, [240, 268, 296])
        self.assertTrue(all("offset 268" in line for line in logs.output))
        self.assertEqual(self.memory[240:300], bytes(range(60)))

    def test_read_reissues_request_after_short_reply_and_io_error(self):
        def faulty_read(*args):
            if len(self.reads) == 1:
                return [1]
            if len(self.reads) == 2:
                raise OSError(5, "I/O")
            return self.read(*args)

        self.memory[27:30] = b"\x01\x02\x03"
        self.bus.read_i2c_block_data.side_effect = faulty_read
        with self.assertLogs(level="WARNING"):
            self.assertEqual(scanner._eeprom_read_bytes(27, 3), b"\x01\x02\x03")
        self.assertEqual(self.reads, [27, 27, 27])

    def test_busy_polls_do_not_resubmit_the_request(self):
        self.assertEqual(scanner._crc8(b"123456789"), 0xF4)
        self.memory[991:] = bytes(range(28))

        def delayed(*args):
            if self.bus.read_i2c_block_data.call_count < 4:
                return [0xF0] + [0xFF] * 31
            return self.read(*args)

        self.bus.read_i2c_block_data.side_effect = delayed
        self.assertEqual(scanner._eeprom_read_bytes(991, 28), bytes(range(28)))
        self.assertEqual(self.reads, [991])

    def test_permanent_busy_is_bounded(self):
        self.bus.read_i2c_block_data.side_effect = lambda *args: [0xF0]
        with self.assertLogs(level="ERROR"):
            self.assertIsNone(scanner._eeprom_read_bytes(0, 3))
        self.assertEqual(self.reads, [0] * scanner.EEPROM_ATTEMPTS)
        self.assertEqual(self.bus.read_i2c_block_data.call_count, 16 * scanner.EEPROM_ATTEMPTS)

    def test_scanner_command_stale_tag_wrong_address_and_bad_crc_are_rejected(self):
        for fault in ("command", "tag", "address", "crc"):
            def damage(*args):
                reply = self.read(*args)
                if len(self.reads) == 1:
                    if fault == "command":
                        return [10, 23, 2, 1, 245] + [0xFF] * 27
                    if fault == "crc":
                        reply[3] ^= 1
                    else:
                        reply[0 if fault == "tag" else 2] ^= 1
                        reply[-1] = scanner._crc8(reply[:-1])
                return reply

            with self.subTest(fault=fault), self.assertLogs(level="WARNING"):
                self.reads.clear()
                self.bus.read_i2c_block_data.side_effect = damage
                self.assertEqual(scanner._eeprom_read_bytes(31, 28), b"\xff" * 28)
                self.assertEqual(self.reads, [31, 31])

    def test_invalid_image_restarts_at_header_before_restoring(self):
        self.memory[:7] = b"\xc7\x04\x00\x05\x00\x01x"

        def malformed(*args):
            data = self.read(*args)
            if self.reads == [0, 3]:
                data[5] = 9
                data[-1] = scanner._crc8(data[:-1])
            self.assertFalse(self.path.exists())
            return data

        self.bus.read_i2c_block_data.side_effect = malformed
        with self.assertLogs(level="WARNING"):
            scanner._eeprom_backup_all()
        self.assertEqual(self.reads, [0, 3, 0, 3])
        self.assertEqual(self.path.read_bytes(), b"x")
        self.bus.write_byte.assert_not_called()
        self.assertEqual(self.writes, [])

    def test_old_controller_response_never_authorizes_a_write(self):
        self.bus.read_i2c_block_data.side_effect = lambda a, c, n: [0] * n
        with self.assertLogs(level="ERROR"):
            scanner._eeprom_backup_all()
        self.assertFalse(self.path.exists())
        self.bus.write_byte.assert_not_called()
        self.assertEqual(self.writes, [])

    def test_repair_mismatch_before_marking_backup_valid(self):
        self.path.write_bytes(b"a" * 30)

        def corrupt_once(*args):
            data = self.read(*args)
            if self.writes == [1]:
                data[3] ^= 1
                data[-1] = scanner._crc8(data[:-1])
            return data

        self.bus.read_i2c_block_data.side_effect = corrupt_once
        with self.assertLogs(level="INFO") as logs:
            scanner._eeprom_backup_all()
        self.assertIn("readback mismatch", " ".join(logs.output))
        self.assertIn("backup verified", logs.output[-1])
        self.assertEqual(self.writes, [1, 1, 29, 0])
        self.assertEqual(self.reads, [0, 0, 0, 0, 1, 1, 29, 0, 0, 28, 0, 0, 28])
        self.assertEqual(self.memory[:36], b"\xc7\x21\x00\x05\x00\x1e" + b"a" * 30)

    def test_persistent_mismatch_leaves_image_invalid(self):
        self.path.write_bytes(b"private-setting")

        def wrong_data(*args):
            data = self.read(*args)
            data[3:-1] = [0] * (len(data) - 4)
            data[-1] = scanner._crc8(data[:-1])
            return data

        self.bus.read_i2c_block_data.side_effect = wrong_data
        with self.assertLogs(level="INFO") as logs:
            scanner._eeprom_backup_all()
        self.assertEqual(self.writes, [1, 1, 1])
        self.assertEqual(self.memory[0], 0)
        self.assertIn("attempt 3/3", logs.output[-1])
        self.assertNotIn("backup verified", " ".join(logs.output))
        self.assertNotIn("private-setting", " ".join(logs.output))

    def test_failed_restore_protects_backup_until_read_recovers(self):
        self.memory[:7] = b"\xc7\x04\x00\x05\x00\x01x"
        self.bus.read_i2c_block_data.side_effect = OSError(5, "I/O")
        with self.assertLogs(level="ERROR"):
            scanner._eeprom_backup_all()
            scanner._eeprom_backup_all()
        self.assertFalse(self.path.exists())
        self.bus.read_i2c_block_data.side_effect = self.read
        scanner._eeprom_backup_all()
        self.assertEqual(self.path.read_bytes(), b"x")
        self.assertEqual(self.writes, [])
        self.bus.write_byte.assert_not_called()

    def test_idle_reply_does_not_replace_valid_backup(self):
        self.memory[:7] = b"\xc7\x04\x00\x05\x00\x01x"

        def idle_once(*args):
            data = self.read(*args)
            return [0, 0, 0] if len(self.reads) == 1 else data

        self.bus.read_i2c_block_data.side_effect = idle_once
        with self.assertLogs(level="WARNING"):
            scanner._eeprom_backup_all()
        self.assertEqual(self.path.read_bytes(), b"x")
        self.bus.write_byte.assert_not_called()

    def test_retired_entry_does_not_prevent_restoring_other_settings(self):
        self.memory[:11] = b"\xc7\x08\x00\x00\x00\x013\x05\x00\x012"
        scanner._eeprom_backup_all()
        self.assertEqual(self.path.read_bytes(), b"2")
        self.assertEqual(scanner._eeprom_read_image()[1], {5: b"2"})

    def test_truncated_last_entry_prevents_partial_restore(self):
        self.memory[:8] = b"\xc7\x05\x00\x05\x00\x01x\x06"
        with self.assertLogs(level="ERROR"):
            scanner._eeprom_backup_all()
        self.assertFalse(self.path.exists())
        self.bus.write_byte.assert_not_called()

    def test_unpair_marker_skips_stale_pairing_but_restores_other_settings(self):
        target = self.path.parent / ".scan_destination"
        files = [(scanner.EEPROM_FILE_SCAN_DESTINATION, str(target)), (5, str(self.path))]
        with patch.dict(os.environ, HOME=str(self.path.parent)), \
                patch.multiple(scanner, EEPROM_BACKUP_FILES=files, EEPROM_PAIRING_FILES=[str(target)]):
            target.write_bytes(b"/old")
            self.path.write_bytes(b"2")
            scanner._eeprom_backup_all()
            self.path.unlink()
            target.unlink()
            marker = self.path.parent / ".ssh/filmkorn_unpaired"
            marker.parent.mkdir()
            marker.touch()
            scanner._eeprom_restore_all()
            self.assertFalse(target.exists())
            self.assertEqual(self.path.read_bytes(), b"2")

    def test_reset_stops_before_deleting_files_if_wipe_fails(self):
        self.bus.read_i2c_block_data.side_effect = [[0xc7]] * 3
        with patch.multiple(scanner, create=True, unpair_mode=True, unpair_confirmation_selected=1,
                            unpair_confirmation_mode=True, show_update_screen=MagicMock(), state=scanner.State(),
                            _transfer_busy=lambda: False, sleep=MagicMock()), \
                patch.object(scanner.scanner_identity, "scanner_id", return_value="1"*16), \
                patch.multiple(scanner.manage, SSH=self.path.parent / ".ssh", idle=lambda **kw: nullcontext()), \
                patch.object(scanner.subprocess, "run") as run, patch.object(scanner.os, "remove") as remove, \
                self.assertLogs(level="ERROR"), self.assertRaises(SystemExit) as stopped:
            try:
                scanner._unpair_confirm()
            finally:
                self.assertFalse(scanner.unpair_in_progress)
                self.assertTrue((scanner.manage.SSH / "filmkorn_reset").exists())
                run.assert_not_called()
                remove.assert_not_called()
        self.assertEqual(stopped.exception.code, 75)
        self.assertEqual(self.bus.write_byte.call_count, 3)

    def test_capacity_includes_header_and_tlv(self):
        self.path.write_bytes(b"a" * 1014)
        with self.assertLogs(level="ERROR"):
            scanner._eeprom_backup_all()
        self.bus.write_byte.assert_not_called()
        self.path.write_bytes(b"a" * 1013)
        scanner._eeprom_backup_all()
        self.assertEqual(self.memory, b"\xc7\xf8\x03\x05\x03\xf5" + b"a" * 1013)

    def test_interrupted_or_redirected_write_never_publishes_damaged_backup(self):
        self.path.write_bytes(bytes(range(70)))
        def redirect(address, command, payload):
            self.request(address, command, payload)
            if command == Command.EEPROM_WRITE_CHUNK.value and self.writes == [1, 29]:
                self.memory[13:29] = self.memory[29:45]
                self.memory[29] ^= 1
        self.bus.write_i2c_block_data.side_effect = redirect
        with self.assertLogs(level="ERROR"):
            self.assertFalse(scanner._eeprom_backup_all())
        self.assertEqual(self.memory[0], 0)
        self.assertNotIn(0, self.writes)
        self.assertGreater(scanner._backup_retry_at, 0)
        self.assertTrue(scanner._eeprom_backup_all())

    def test_mixed_backup_prefers_hardware_and_restores_both_path_names(self):
        files = [(i, str(self.path.parent / str(i))) for i in [1, 2, 3, 4, 8, 9]]
        folder = "/" + "ü" * 170
        for (_, path), data in zip(files, (folder, "a@b", folder, "名" * 120, "184", "2")):
            Path(path).write_text(data)
        with patch.object(scanner, "EEPROM_BACKUP_FILES", files):
            self.assertTrue(scanner._eeprom_backup_all())
            for _, path in files:
                Path(path).unlink()
            scanner._eeprom_restore_all()
            self.assertEqual(Path(files[0][1]).read_text(), folder)
            self.assertEqual(Path(files[2][1]).read_text(), folder)
            Path(files[2][1]).write_text("/" + "ü" * 510)
            with self.assertLogs(level="WARNING"):
                self.assertFalse(scanner._eeprom_backup_all())
            self.assertEqual(scanner._eeprom_read_image()[1], {8: b"184", 9: b"2"})
            self.assertTrue(scanner._backup_incomplete)
            self.assertEqual(scanner._backup_retry_at, 0)

    def test_setting_replace_failure_leaves_controller_and_card_unchanged(self):
        self.path.write_bytes(b"0")
        with patch.multiple(scanner, FILMEND_FILE=str(self.path), filmend_mode=True,
                            filmend_stored_idx=0, filmend_selected=2, show_update_screen=MagicMock(),
                            _configure_controller=MagicMock()), patch.object(os, "replace",
                            side_effect=PermissionError), self.assertLogs(level="ERROR"):
            scanner._filmend_confirm()
            scanner._configure_controller.assert_not_called()
            self.assertEqual(scanner.filmend_stored_idx, 0)
            scanner.show_update_screen.assert_called_once()
            self.assertEqual(self.path.read_bytes(), b"0")
            self.assertFalse(self.writes)

    def test_reset_resumes_after_partial_cleanup_and_checks_disarmed_defaults(self):
        names = ("EXPOSURE_LOCK_FILE", "AWB_FILE", "TARGET_FILE", "MCU_HEX_HASH_FILE",
                 "WIFI_NETWORKS_FILE", "MOTOR_CALIB_FILE", "FILMEND_FILE", "BOARD_REV_FILE", "LOCALE_FILE")
        prefs = {name: self.path.parent / name for name in names}
        for path in prefs.values():
            path.write_text("1")
        ssh = self.path.parent / ".ssh"
        marker = ssh / "filmkorn_reset"
        self.memory[:] = b"x" * len(self.memory)
        status = scanner.TransportStatus(0, scanner.MOTOR_CALIB_DEFAULT, 0, 1, 0, 0)
        with patch.multiple(scanner, **prefs, EEPROM_PAIRING_FILES=[], _transport_write=MagicMock(),
                            _read_transport_status=MagicMock(side_effect=[None, status])), \
                patch.object(scanner.scanner_identity, "scanner_id", return_value="1"*16), \
                patch.multiple(scanner.manage, SSH=ssh, LOCK=self.path.parent / "lock",
                               RAMDISK=self.path.parent / "ram", factory_reset=MagicMock()), \
                patch.object(Path, "is_mount", return_value=True), patch.object(scanner.secrets, "randbelow", return_value=0), \
                patch.object(scanner.monitor, "change_control"), patch.object(scanner.subprocess, "run"):
            scanner.manage.RAMDISK.mkdir()
            prefs["FILMEND_FILE"].unlink()
            prefs["FILMEND_FILE"].mkdir()
            with self.assertRaises(OSError):
                scanner._reset_settings()
            self.assertTrue(marker.exists())
            with self.assertRaises(ValueError), scanner.manage.idle():
                self.fail("A pairing change entered an unfinished reset")
            prefs["FILMEND_FILE"].rmdir()
            with self.assertRaisesRegex(ValueError, "defaults"):
                scanner._reset_settings()
            self.assertTrue(marker.exists())
            scanner._reset_settings()
            self.assertFalse(marker.exists())
            self.assertEqual(self.memory, bytes(len(self.memory)))
            self.assertFalse(any(path.exists() for path in prefs.values()))

    def test_board_notification_retries_restore_and_reloads_live_settings(self):
        board = self.path.parent / "board"
        state = scanner.State()
        state.preferences_loaded = True
        with patch.multiple(scanner, create=True, state=state, BOARD_REV_FILE=board,
                            FILMEND_FILE=self.path, filmend_stored_idx=0, _load_locale=MagicMock(),
                            target_stored_idx=0, awb_stored_idx=0, overlay_cache={},
                            EEPROM_BACKUP_FILES=[(9, str(self.path)), (10, str(board))]):
            self.memory[:7] = b"\xc7\x04\x00\x09\x00\x012"
            self.bus.read_i2c_block_data.side_effect = OSError(5, "I/O")
            with self.assertLogs(level="ERROR"):
                scanner._eeprom_backup_all()
            self.bus.read_i2c_block_data.side_effect = self.read
            scanner._save_board_rev("F")
            self.assertEqual(scanner.filmend_stored_idx, 2)
            self.assertTrue(state.needs_setup)
            self.assertTrue(state.target_failed)
            scanner._load_locale.assert_called_once()
