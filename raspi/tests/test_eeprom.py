"""Exercise the controller's single-use read buffer without scanner hardware."""

from pathlib import Path
import sys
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
            self.writes.append(offset)
            self.memory[offset:offset + len(payload) - 2] = bytes(payload[2:])
        else:
            self.assertEqual(command, Command.EEPROM_READ_REQUEST.value)
            self.reads.append(offset)
            self.pending = list(self.memory[offset:offset + payload[2]])

    def read(self, address, command, length):
        self.assertEqual(command, Command.EEPROM_DATA.value)
        data, self.pending = self.pending, None
        self.assertEqual(len(data), length)
        return data

    def wipe(self, address, command):
        self.assertEqual(command, Command.EEPROM_WIPE.value)
        self.memory[0] = 0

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
        self.bus.read_i2c_block_data.side_effect = [[1], OSError(5, "I/O"), [1, 2, 3]]
        with self.assertLogs(level="WARNING"):
            self.assertEqual(scanner._eeprom_read_bytes(27, 3), b"\x01\x02\x03")
        self.assertEqual(self.reads, [27, 27, 27])

    def test_repair_mismatch_before_marking_backup_valid(self):
        self.path.write_bytes(b"a" * 30)

        def corrupt_once(*args):
            data = self.read(*args)
            if self.writes == [1]:
                data[-1] ^= 1
            return data

        self.bus.read_i2c_block_data.side_effect = corrupt_once
        with self.assertLogs(level="INFO") as logs:
            scanner._eeprom_backup_all()
        self.assertIn("readback mismatch", " ".join(logs.output))
        self.assertIn("backup verified", logs.output[-1])
        self.assertEqual(self.writes, [1, 1, 29, 0])
        self.assertEqual(self.reads, [0, 0, 0, 0, 1, 1, 29, 0])
        self.assertEqual(self.memory[:36], b"\xc7\x21\x00\x05\x00\x1e" + b"a" * 30)

    def test_persistent_mismatch_leaves_image_invalid(self):
        self.path.write_bytes(b"private-setting")
        self.bus.read_i2c_block_data.side_effect = lambda a, c, n: [0] * n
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

    def test_truncated_last_entry_prevents_partial_restore(self):
        self.memory[:8] = b"\xc7\x05\x00\x05\x00\x01x\x06"
        with self.assertLogs(level="ERROR"):
            scanner._eeprom_backup_all()
        self.assertFalse(self.path.exists())
        self.bus.write_byte.assert_not_called()

    def test_reset_stops_before_deleting_files_if_wipe_fails(self):
        self.bus.read_i2c_block_data.side_effect = [[0xc7]] * 3
        with patch.multiple(scanner, unpair_mode=True, unpair_confirmation_selected=1,
                            unpair_confirmation_mode=True, _unpair_cancel=MagicMock()), \
                patch.object(scanner.subprocess, "run") as run, patch.object(scanner.os, "remove") as remove, \
                self.assertLogs(level="ERROR"):
            scanner._unpair_confirm()
            self.assertFalse(scanner.unpair_in_progress)
            run.assert_not_called()
            remove.assert_not_called()
        self.assertEqual(self.bus.write_byte.call_count, 3)

    def test_capacity_includes_header_and_tlv(self):
        self.path.write_bytes(b"a" * 1014)
        with self.assertLogs(level="ERROR"):
            scanner._eeprom_backup_all()
        self.bus.write_byte.assert_not_called()
        self.path.write_bytes(b"a" * 1013)
        scanner._eeprom_backup_all()
        self.assertEqual(self.memory, b"\xc7\xf8\x03\x05\x03\xf5" + b"a" * 1013)
