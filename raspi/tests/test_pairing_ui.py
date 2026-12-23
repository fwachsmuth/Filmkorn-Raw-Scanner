"""Exercise the display-code exchange and the Mac prompts without any real credentials."""

import base64
from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stderr, redirect_stdout
import errno
import io
import logging
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "host-computer/helper"))
import pairing_code
import scanner_connection as connection
import scanners
from registry import alias
from wired_scanner import Endpoint


UNIT = "10000000abcd1234"
DEVICE = Endpoint(UNIT, alias(UNIT), "192.0.2.3", "bridge101")
CODE = "001234"


def public(byte):
    key = b"\0\0\0\x0bssh-ed25519\0\0\0\x20" + byte * 32
    return "ssh-ed25519 " + base64.b64encode(key).decode()


class Codes(unittest.TestCase):
    def exchange(self, unit=UNIT, code=CODE):
        left, right = socket.socketpair()
        left.settimeout(4)
        right.settimeout(4)

        def display():
            with left, left.makefile("rwb") as stream:
                pairing_code.prove(stream, UNIT, public(b"x"), CODE)

        with ThreadPoolExecutor(1) as pool:
            result = pool.submit(display)
            with right, right.makefile("rwb") as stream:
                try:
                    key = pairing_code.verify(stream, unit, code)
                finally:
                    result.result(timeout=5)
        return key

    def test_code_verifies_entire_host_key_and_serial(self):
        self.assertEqual(self.exchange(), public(b"x"))
        with self.assertRaises(ValueError):
            self.exchange(code="123400")
        with self.assertRaises(ValueError):
            self.exchange(unit="20000000abcd1234")

    def test_otp_never_sent_to_an_unverified_or_changed_host(self):
        with tempfile.TemporaryDirectory() as temp, patch.object(connection, "_read_code", return_value=CODE), \
                patch.object(pairing_code, "scanner_key") as proof, \
                patch.object(connection.subprocess, "run") as ssh:
            pin = Path(temp) / "known_hosts"
            proof.side_effect = ValueError()
            with self.assertRaisesRegex(ValueError, "verify the code"):
                connection._remote(DEVICE, connection.COMMAND + " prepare", pin, None)
            self.assertFalse(pin.exists())
            proof.side_effect = None
            proof.return_value = public(b"x")
            connection._verify_scanner(DEVICE, pin, CODE)
            original = pin.read_bytes()
            proof.return_value = public(b"y")
            with self.assertRaisesRegex(ValueError, "identity changed"):
                connection._remote(DEVICE, connection.COMMAND + " prepare", pin, None)
            self.assertEqual(pin.read_bytes(), original)
            ssh.assert_not_called()

    def test_network_errors_explain_which_step_failed(self):
        with tempfile.TemporaryDirectory() as temp, patch.object(pairing_code, "scanner_key") as proof:
            pin = Path(temp) / "known_hosts"
            for error, hint in ((OSError(errno.EHOSTUNREACH, "host unreachable"), "local network access"),
                                (ConnectionRefusedError(), "leave it open")):
                proof.side_effect = error
                with self.assertRaisesRegex(ValueError, hint):
                    connection._verify_scanner(DEVICE, pin, CODE)
                self.assertFalse(pin.exists())

    def test_launcher_opens_command_in_terminal_without_automation(self):
        bundle = Path(scanners.__file__).parent / "Pair Filmkorn-Scanner (Mac).app"
        script = (bundle / "Contents/MacOS/InstallRemoteScanning").read_text()
        self.assertIn('/usr/bin/open -a Terminal "$1"', script)
        self.assertNotIn('tell application "Terminal"', script)

    def test_askpass_uses_a_private_pipe_and_cleans_up(self):
        with connection._askpass(CODE) as env:
            helper = Path(env["SSH_ASKPASS"])
            self.assertNotIn(CODE, helper.read_text())
            self.assertEqual(env["SSH_ASKPASS_REQUIRE"], "force")
            self.assertEqual(helper.parent.stat().st_mode & 0o077, 0)
            self.assertTrue(Path(str(helper) + ".pipe").is_fifo())
            result = subprocess.run([helper], capture_output=True, timeout=3, text=True, check=True)
            self.assertEqual(result.stdout.strip(), CODE)
        self.assertFalse(helper.exists())

    def test_user_can_enter_grouped_code_or_cancel(self):
        with patch.object(connection.getpass, "getpass", side_effect=["oops", "001 234", ""]), \
                redirect_stdout(io.StringIO()):
            self.assertEqual(connection._read_code(), CODE)
            with self.assertRaises(KeyboardInterrupt):
                connection._read_code()

    def test_interactive_list_and_success(self):
        record = dict(label="Super 8", pending=False, destination="/Volumes/Test/Super 8")
        reg = scanners.Registry()
        reg.records = {UNIT: record}
        out = io.StringIO()
        with redirect_stdout(out):
            scanners.describe(reg, [DEVICE])
            scanners.code_instructions(UNIT)
            scanners.paired(reg, UNIT)
        self.assertIn("Super 8 is paired", out.getvalue())
        self.assertIn(record["destination"], out.getvalue())
        for noise in (UNIT, "fingerprint", "SHA256", "pi@", "known_hosts"):
            self.assertNotIn(noise, out.getvalue())
        record["pending"] = True
        with self.assertRaisesRegex(ValueError, "unfinished"):
            scanners.paired(reg, UNIT)

    def test_log_never_copies_exceptions_or_ssh_arguments(self):
        with tempfile.TemporaryDirectory() as temp, patch.object(scanners, "LOG_PATH", Path(temp)/"pair.log"), \
                patch.object(scanners, "log", logging.Logger("test")), \
                patch.object(logging, "raiseExceptions", True), patch.dict(os.environ, TERM="xterm"):
            stream = io.StringIO()
            stream.isatty = lambda: True
            scanners.start_log()
            try:
                with redirect_stderr(stream):
                    scanners.failure(subprocess.TimeoutExpired(["ssh", CODE, "/Volumes/Test"], 3))
                message = scanners.LOG_PATH.read_text()
                self.assertEqual(scanners.LOG_PATH.stat().st_mode & 0o777, 0o600)
                self.assertIn("TimeoutExpired", message)
                for private in (CODE, "/Volumes/Test"):
                    self.assertNotIn(private, message + stream.getvalue())
                if "NO_COLOR" not in os.environ:
                    self.assertIn("\033[1;31m", stream.getvalue())
            finally:
                for handler in scanners.log.handlers:
                    handler.close()
