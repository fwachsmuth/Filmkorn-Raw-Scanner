"""Simulate AVRDUDE memory transfers without opening a programmer."""

from contextlib import ExitStack
import fcntl
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from test_capture import scanner
import controller_firmware as fw


class Header(unittest.TestCase):
    def test_selects_only_the_header_even_when_rp1_moves(self):
        for driver, number in (("brcm,bcm2711-gpio", 0), ("raspberrypi,rp1-gpio", 0),
                               ("raspberrypi,rp1-gpio", 4)):
            with self.subTest(driver=driver, number=number), tempfile.TemporaryDirectory() as root:
                devices = Path(root)
                for n in range(6):
                    node = devices / f"gpiochip{n}" / "of_node"
                    node.mkdir(parents=True)
                    if n < 5:
                        (node / "compatible").write_text("brcm,bcm2712-gpio\0")
                with self.assertRaises(RuntimeError):
                    fw.header_chip(devices)
                header = f"gpiochip{number}"
                (devices / header / "of_node/compatible").write_text(f"other\0{driver}\0")
                self.assertEqual(fw.header_chip(devices), header)
                (devices / "gpiochip5/of_node/compatible").write_text(driver)
                with self.assertRaises(RuntimeError):
                    fw.header_chip(devices)


class Firmware(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        root = Path(stack.enter_context(tempfile.TemporaryDirectory()))
        stack.enter_context(patch.object(fw, "BACKUPS", root / "backup"))
        stack.enter_context(patch.object(fw, "header_chip", return_value="gpiochip4"))
        stack.enter_context(patch.object(fw.time, "sleep"))
        self.device = dict(signature=bytes.fromhex("1e950f"), lock=b"\xff", hfuse=b"\xda",
                           flash=bytes(32768), eeprom=bytes(range(256)) * 4)
        self.expected = bytearray(b"\xff" * 32768)
        for offset, chunk in fw.image_segments(fw.IMAGE):
            self.expected[offset:offset + len(chunk)] = chunk
        self.history = []
        self.failure = None
        self.io = stack.enter_context(patch.object(fw.subprocess, "run", side_effect=self.program))
        self.cache = root / ".mcu_hex_hash"
        self.cache.write_text("unchanged")
        stack.enter_context(patch.object(scanner, "MCU_HEX_HASH_FILE", str(self.cache)))

    def program(self, command, **kwargs):
        self.assertEqual(command[command.index("-P") + 1], "gpiochip4")
        self.assertIn("-A", command)
        operations = command[command.index("-U") + 1::2]
        if len(operations) > 1:
            self.history.append("read")
            for operation in operations:
                name, action, path, fmt = operation.split(":")
                self.assertEqual((action, fmt), ("r", "r"))
                Path(path).write_bytes(self.device[name])
        elif operations[0] == "hfuse:w:0xd2:m":
            self.history.append("protect")
            if self.failure != "fuse":
                self.device["hfuse"] = b"\xd2"
        else:
            self.history.append("erase")
            self.assertEqual(operations, [f"flash:w:{fw.IMAGE}:i"])
            self.assertEqual(self.device["hfuse"], b"\xd2")
            self.assertEqual((fw.BACKUPS / "pending.eep").read_bytes(), self.device["eeprom"])
            if self.failure == "power":
                raise subprocess.CalledProcessError(1, command)
            if self.failure != "flash":
                self.device["flash"] = bytes(self.expected)
            if self.failure == "eeprom":
                self.device["eeprom"] = bytes(1024)

    def test_device_evidence_required_even_on_unchanged_card(self):
        self.assertEqual(fw.install(check=True), fw.MISMATCH)
        self.device["flash"] = self.expected
        self.assertEqual(fw.install(), 0)
        self.assertEqual(self.history, ["read", "read"])

    def test_wrong_device_or_incomplete_read_never_writes(self):
        for name, value in (("signature", b"123"), ("hfuse", b"\xff"), ("lock", b"\0"),
                            ("flash", b""), ("eeprom", b"x")):
            with self.subTest(name=name), patch.dict(self.device, {name: value}):
                with self.assertRaises(ValueError):
                    fw.install()
        self.assertEqual(self.history, ["read"] * 15)

    def test_permission_and_missing_tool_never_write(self):
        for failure in (PermissionError, FileNotFoundError):
            self.io.side_effect = failure
            with self.assertRaises(failure):
                fw.install()
        self.assertEqual(self.io.call_count, 6)
        for invocation in self.io.call_args_list:
            self.assertNotIn(":w:", str(invocation))

    def test_protect_before_erase_and_verify_afterward(self):
        self.assertEqual(fw.install(), 0)
        self.assertEqual(self.history, ["read", "read", "protect", "read", "erase", "read"])
        self.assertEqual(next(fw.BACKUPS.glob("before-*")).read_bytes(), self.device["eeprom"])
        self.assertFalse((fw.BACKUPS / "pending.eep").exists())

    def test_already_protected(self):
        self.device["hfuse"] = b"\xd2"
        self.assertEqual(fw.install(), 0)
        self.assertEqual(self.history, ["read", "read", "erase", "read"])

    def test_legacy_prepare_checks_protection_even_for_a_matching_image(self):
        self.device["flash"] = self.expected
        self.assertEqual(fw.install(prepare=True), 0)
        self.assertEqual(self.history, ["read", "read", "protect", "read"])
        self.assertTrue((fw.BACKUPS / "pending.eep").exists())

    def test_failed_fuse_verification_prevents_erase(self):
        self.failure = "fuse"
        with self.assertRaises(ValueError):
            fw.install()
        self.assertNotIn("erase", self.history)

    def test_interrupt_and_failed_verification_preserve_original_backup(self):
        original = self.device["eeprom"]
        for reason in ("power", "flash", "eeprom", None):
            self.failure = reason
            with self.assertRaises((ValueError, subprocess.CalledProcessError)):
                fw.install()
            self.assertEqual((fw.BACKUPS / "pending.eep").read_bytes(), original)
        self.assertEqual(self.history.count("erase"), 3)

    def test_boot_during_checkout_or_after_updater_exit_does_not_program(self):
        unit = self.cache.parent / "scanner.service"
        update = self.cache.parent / "update"
        with patch.multiple(fw, SCANNER_UNIT=unit, UPDATE=update):
            unit.write_text("Type=simple\n")
            with self.assertRaises(RuntimeError):
                fw.check_startup()
            unit.write_text("Type=notify\n")
            fw.check_startup()
            update.mkdir()
            with self.assertRaises(RuntimeError):
                fw.check_startup()
            with (update / "starting").open("w") as installer:
                fcntl.flock(installer, fcntl.LOCK_EX)
                fw.check_startup()
            with self.assertRaises(RuntimeError):
                fw.check_startup()
        self.io.assert_not_called()

    def test_startup_discards_cache_and_blocks_unverified_controller(self):
        self.io.side_effect = None
        self.io.return_value = subprocess.CompletedProcess("verify", 1)
        with self.assertRaises(subprocess.CalledProcessError):
            scanner._ensure_controller_firmware()
        self.io.assert_called_once()
        self.assertIn("--startup", self.io.call_args.args[0])
        self.assertFalse(self.cache.exists())
        self.io.return_value = subprocess.CompletedProcess("verify", 0)
        with patch.object(scanner, "_read_transport_status", return_value=None), patch.object(scanner, "sleep"):
            with self.assertRaises(RuntimeError):
                scanner._ensure_controller_firmware()
        self.assertFalse(scanner.mcu_flash_in_progress)
