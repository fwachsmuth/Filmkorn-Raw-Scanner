"""Exercise the display-code exchange and the Mac prompts without any real credentials."""

import base64
from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stderr, redirect_stdout
import errno
import io
import logging
import os
from pathlib import Path
import pty
import select
import socket
import subprocess
import sys
import tempfile
import termios
import time
import unittest
from unittest.mock import MagicMock, patch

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
    def exchange(self, unit=UNIT, code=CODE, before_reply=None):
        left, right = socket.socketpair()
        left.settimeout(4)
        right.settimeout(4)

        def display():
            with left, left.makefile("rwb") as stream:
                pairing_code.prove(stream, UNIT, public(b"x"), CODE, before_reply)

        with ThreadPoolExecutor(1) as pool:
            result = pool.submit(display)
            with right, right.makefile("rwb") as stream:
                try:
                    key = pairing_code.verify(stream, unit, code)
                finally:
                    result.result(timeout=5)
        return key

    def test_code_verifies_entire_host_key_and_serial(self):
        activate = MagicMock()
        self.assertEqual(self.exchange(before_reply=activate), public(b"x"))
        activate.assert_called_once()
        activate.reset_mock()
        with self.assertRaises(ValueError):
            self.exchange(code="123400", before_reply=activate)
        with self.assertRaises(ValueError):
            self.exchange(unit="20000000abcd1234", before_reply=activate)
        activate.assert_not_called()

    def test_request_must_match_serial_and_wait_for_private_display(self):
        requests = pairing_code.DisplayRequests(UNIT)
        peer = MagicMock()
        with patch.object(socket, "SO_BINDTODEVICE", 25, create=True), patch.object(socket, "socket") as server:
            server.return_value.accept.return_value = peer, ("192.0.2.1", 3456)
            self.assertFalse(requests.poll(1, False))
            server.assert_not_called()
            peer.recv.side_effect = [b"SHOW 20000000abcd1234\n", b"SHOW ", UNIT.encode()+b"\n"]
            self.assertFalse(requests.poll(2, True))
            peer.close.assert_called_once()
            self.assertFalse(requests.poll(3, True))
            self.assertTrue(requests.poll(3.2, True))
            self.assertTrue(requests.waiting)
            peer.send.assert_not_called()
            requests.shown()
            peer.send.assert_called_once_with(b"+")
            self.assertFalse(requests.poll(4, True))
            self.assertIsNone(requests.listener)
            self.assertIsNone(requests.peer)
            server.return_value.setsockopt.assert_any_call(socket.SOL_SOCKET, socket.SO_BINDTODEVICE, b"eth0\0")

    def test_abandoned_request_cannot_open_a_page_later(self):
        requests = pairing_code.DisplayRequests(UNIT)
        peer = MagicMock()
        with patch.object(socket, "SO_BINDTODEVICE", 25, create=True), patch.object(socket, "socket") as server:
            server.return_value.accept.return_value = peer, ("192.0.2.1", 3456)
            peer.recv.return_value = pairing_code._request(UNIT)
            self.assertTrue(requests.poll(0, True))
            self.assertFalse(requests.poll(3, False))
            self.assertFalse(requests.waiting)
            requests.shown()
            peer.send.assert_not_called()

    def test_automatic_pairing_waits_for_login_before_answering_mac(self):
        for cancel in (False, True):
            left, right = socket.socketpair()
            right.settimeout(4)
            listener = MagicMock()
            listener.accept.return_value = left, ("192.0.2.1", 3456)
            with patch.object(socket, "SO_BINDTODEVICE", 25, create=True), \
                    patch.object(socket, "socket", return_value=listener):
                page = pairing_code.DisplaySession(UNIT, public(b"x"), CODE, time.monotonic()+120,
                                                   defer_login=True)
            try:
                with right, right.makefile("rwb") as stream, ThreadPoolExecutor(1) as pool:
                    reply = pool.submit(pairing_code.verify, stream, UNIT, CODE)
                    self.assertTrue(page.login_requested.wait(3))
                    self.assertFalse(reply.done())
                    if cancel:
                        page.close()
                        with self.assertRaises((ValueError, OSError)):
                            reply.result(timeout=3)
                    else:
                        page.login_ready.set()
                        self.assertEqual(reply.result(timeout=3), public(b"x"))
            finally:
                page.close()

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
        with patch.object(connection, "number", side_effect=["oops", "001 234", ""]), \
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
            scanners.code_instructions(DEVICE, record["label"])
            scanners.paired(reg, UNIT)
        self.assertIn("Super 8 is paired", out.getvalue())
        self.assertIn("On Super 8, hold Stop", out.getvalue())
        self.assertIn("Move the Target Switch on the scanner to its upward position.", out.getvalue())
        self.assertIn(record["destination"], out.getvalue())
        for noise in (UNIT, "fingerprint", "SHA256", "pi@", "known_hosts"):
            self.assertNotIn(noise, out.getvalue())
        record["pending"] = True
        with self.assertRaisesRegex(ValueError, "unfinished"):
            scanners.paired(reg, UNIT)

    def test_arrow_keys_numbers_and_visible_code_on_a_real_terminal(self):
        master, slave = pty.openpty()
        self.addCleanup(os.close, master)
        self.addCleanup(os.close, slave)
        saved = termios.tcgetattr(slave)
        source = """
from terminal_input import number
from scanner_connection import _read_code
rows = ['16 mm   ·   000001', 'Unnamed Scanner 000002']
assert number('choose ', rows=rows)=='2'
assert number('again ', rows=rows)=='2'
assert _read_code()=='001234'
print('finished')
"""
        def until(marker):
            output = b""
            deadline = time.monotonic() + 4
            while marker not in output:
                self.assertTrue(select.select([master], [], [], max(0, deadline - time.monotonic()))[0], output)
                output += os.read(master, 2048)
            return output
        with subprocess.Popen([sys.executable, "-B", "-c", source], cwd=scanners.HERE, stdin=slave,
                              stdout=slave, stderr=slave) as child:
            try:
                until(b"choose ")
                os.write(master, b"\x1b[B\x1b[A2\r")
                output = until(b"again ")
                self.assertNotIn(b"^[[", output)
                self.assertIn(b"2  Unnamed Scanner 000002", output)
                self.assertIn(b"1  16 mm", output)
                os.write(master, b"\x1bOB\r")
                self.assertIn(b"2  Unnamed Scanner 000002", until(b"6 digits"))
                os.write(master, b"001 235\x7f4")
                until(b"001 234")
                os.write(master, b"\r")
                self.assertIn(b"\x1b[2K", until(b"finished"))
                self.assertEqual(child.wait(timeout=4), 0)
                restored = termios.tcgetattr(slave)
                # macOS may set the transient PENDIN flag on leaving cbreak.
                restored[3] &= ~getattr(termios, "PENDIN", 0)
                saved[3] &= ~getattr(termios, "PENDIN", 0)
                self.assertEqual(restored, saved)
            finally:
                if child.poll() is None:
                    child.kill()

    def test_arrow_choices_match_list_including_duplicate_short_ids(self):
        reg = scanners.Registry()
        reg.records = {UNIT: dict(label="16 mm", pending=False)}
        other = "20000000abcd1234"
        device = Endpoint(other, alias(other), DEVICE.address, DEVICE.port, available=True)
        output = io.StringIO()
        with redirect_stdout(output), patch.object(scanners, "number", return_value="2") as prompt:
            self.assertEqual(scanners.choose(reg, [device], MagicMock(id=None, action="manage")), (other, device))
        titles = prompt.call_args.kwargs["rows"]
        self.assertEqual(titles, ["16 mm   ·   " + UNIT.upper(), "Unnamed Scanner " + other.upper()])
        for title in titles:
            self.assertIn(title, output.getvalue())

    def test_automatic_display_and_unnamed_scanners(self):
        reg = scanners.Registry()
        reg.records = {}
        device = Endpoint(UNIT, alias(UNIT), DEVICE.address, DEVICE.port, available=True)
        output = io.StringIO()
        with redirect_stdout(output), patch.object(pairing_code, "request_display", return_value=True) as request:
            scanners.describe(reg, [device])
            scanners.code_instructions(device, "Super 8")
            request.assert_called_once_with(device)
        self.assertIn("Unnamed Scanner CD1234", output.getvalue())
        self.assertIn("Connect Super 8", output.getvalue())
        self.assertIn("Enter the six digits", output.getvalue())
        self.assertNotIn("hold Stop", output.getvalue())
        with patch.object(pairing_code, "request_display", side_effect=ConnectionRefusedError), redirect_stdout(output):
            scanners.code_instructions(device, "Super 8")
        self.assertIn("On Super 8, hold Stop", output.getvalue())

    def test_new_destination_prompt_uses_selected_name(self):
        with patch("builtins.input", return_value="") as prompt:
            with self.assertRaisesRegex(ValueError, "No folder"):
                scanners.folder(None, UNIT, "8 mm")
            self.assertIn("Drag a destination folder for scans from 8 mm here", prompt.call_args.args[0])

    def test_return_only_accepts_a_checked_destination(self):
        reg = MagicMock()
        reg.check_destination.return_value = "/Volumes/Film"
        with patch("builtins.input", side_effect=["", "n", "oops", ""]) as prompt, redirect_stdout(io.StringIO()):
            self.assertEqual(scanners.folder(reg, UNIT, "8 mm", "/Volumes/Film"), "/Volumes/Film")
            reg.check_destination.assert_called_once_with(UNIT, "/Volumes/Film")
            self.assertIn("[Y/n]", prompt.call_args.args[0])
            self.assertIsNone(scanners.folder(reg, UNIT, "8 mm", "/Volumes/Film"))
            self.assertIsNone(scanners.folder(reg, UNIT, "8 mm", "/Volumes/Film"))
            self.assertFalse(scanners.yes("Unpair?"))
            self.assertIn("[y/N]", prompt.call_args.args[0])

    def test_import_only_offered_for_possible_existing_pairings(self):
        for available in (True, False, None):
            output = io.StringIO()
            device = Endpoint(UNIT, alias(UNIT), DEVICE.address, DEVICE.port, available=available)
            with patch("builtins.input", return_value="p"), redirect_stdout(output):
                self.assertEqual(scanners.menu(None, device), "pair")
            self.assertEqual("Import" in output.getvalue(), available is not True)

    def test_offer_another_scanner_only_if_one_is_unfinished(self):
        other = "10000000abcd3456"
        second = Endpoint(other, alias(other), DEVICE.address, DEVICE.port)
        reg = MagicMock()
        reg.__enter__.return_value = reg
        for action in ("pair", "import", "resume"):
            for pending in (False, True, None):
                reg.records = {UNIT: {"pending": False}}
                if pending is not None:
                    reg.records[other] = {"pending": pending}
                with patch.object(scanners.sys, "platform", "darwin"), patch.object(sys, "argv", ["scanners.py"]), \
                        patch.object(scanners, "Registry", return_value=reg), patch.object(scanners, "start_log"), \
                        patch.object(scanners, "discover", return_value=[DEVICE, second]) as discover, \
                        patch.object(scanners, "choose", return_value=(UNIT, DEVICE)), \
                        patch.object(scanners, "perform", return_value=action), redirect_stdout(io.StringIO()), \
                        patch.object(scanners, "yes", return_value=False) as prompt:
                    scanners.main()
                discover.assert_called_once()
                if pending is False:
                    prompt.assert_not_called()
                else:
                    prompt.assert_called_once_with("Manage another scanner?")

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
