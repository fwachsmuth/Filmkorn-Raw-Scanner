"""Run the Mac and Pi pairing code together with disposable homes and keys."""

from contextlib import ExitStack
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / "host-computer/helper"), str(ROOT / "raspi")]
from pairing import manage
import registry
from registry import Registry, alias
import scanner_connection as connection
from wired_scanner import Endpoint

A, B = "1000000011111111", "1000000022222222"
MAC = "film@my-mac.local"
RSYNC = "/opt/homebrew/bin/rsync"


def generate(path):
    subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", str(path)], check=True)
    return " ".join(path.with_suffix(".pub").read_text().split()[:2])


class TwoScanners(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.root = Path(stack.enter_context(tempfile.TemporaryDirectory())).resolve()
        stack.enter_context(patch.dict(os.environ, HOME=str(self.root), FILMKORN_CONFIG_DIR=""))
        stack.enter_context(patch.object(registry, "SOURCE", self.root))
        stack.enter_context(patch.object(connection, "_remote", self.ssh))
        self.server = generate(self.root / "host")
        self.reg = stack.enter_context(Registry())
        self.devices = {}
        self.folders = {}
        self.hosts = {}
        self.drop = False
        for index, unit in enumerate((A, B)):
            (self.root / unit / "ramdisk").mkdir(parents=True)
            self.folders[unit] = self.root / ("Film's " + unit)
            self.folders[unit].mkdir()
            endpoint = Endpoint(unit, alias(unit), f"192.168.2.{index+2}", "bridge102")
            self.devices[unit] = connection.Connection(self.reg, endpoint)
            self.hosts[unit] = generate(self.root / unit / "host")

    def ssh(self, endpoint, command, pin, identity, data):
        unit = endpoint.id
        root = self.root / unit
        op = command.split()[-1]
        request = json.loads(data)
        known = f"{alias(unit)} {self.hosts[unit]}\n"
        if identity is None:
            self.assertEqual(op, "prepare")
            pin.write_text(known)
        else:
            self.assertEqual(pin.read_text(), known)
            public = " ".join(identity.with_suffix(".pub").read_text().split()[:2])
            auth = (root / ".ssh/authorized_keys").read_text()
            self.assertIn(public, auth)
            if f"{public} filmkorn-pending-" in auth:
                op = "pending"
        with patch.multiple(manage, APP=root, SSH=root / ".ssh", LOCK=root / "lock",
                            RAMDISK=root / "ramdisk", OTP=root / "otp", scanner_id=lambda: unit,
                            _check_cable=lambda: None, _probe=self.probe), \
                patch.object(Path, "is_mount", return_value=True), \
                patch.dict(os.environ, SSH_ORIGINAL_COMMAND=command), \
                patch.object(manage, "_run", side_effect=self.run_command):
            response = manage.dispatch(op, request)
        if self.drop and command.endswith(" commit"):
            self.drop = False
            raise ConnectionError("Cable disconnected")
        return json.dumps(response)

    @staticmethod
    def run_command(program, *args, **kwargs):
        if program == "sudo":
            return ""
        if program != "ssh-keygen":
            raise AssertionError(program)
        return subprocess.run([program, *args], text=True, capture_output=True, check=True, **kwargs).stdout

    def probe(self, host, path, rsync, identity, options):
        self.assertEqual(host, MAC)
        self.assertTrue(Path(path).is_dir())
        key = identity.with_suffix(".pub").read_text().split()[1]
        self.assertIn(key, self.reg.authorized.read_text())
        self.assertEqual(rsync, RSYNC)
        return "net:test:" + str(Path(path).stat().st_ino)

    def pair(self, unit):
        return self.devices[unit].pair(MAC, str(self.folders[unit]), unit, RSYNC, self.server)

    def test_two_scanners_change_and_remove_one(self):
        for unit in (A, B):
            self.pair(unit)
            self.assertFalse(self.devices[unit].test()["pending"])
        saved = self.reg.records[B].copy()
        with self.assertRaisesRegex(ValueError, "already uses"):
            self.devices[A].change_destination(str(self.folders[B]), RSYNC)
        self.devices[A].unpair()
        self.assertEqual(self.devices[B].test(), saved)
        self.assertNotIn(A, self.reg.config.read_text())
        self.assertIn(B, self.reg.config.read_text())

    def test_cable_lost_after_commit(self):
        self.drop = True
        with self.assertRaises(ConnectionError):
            self.pair(A)
        self.assertTrue(self.reg.records[A]["pending"])
        self.assertFalse(self.devices[A].resume(RSYNC)["pending"])
        self.pair(B)
        new = self.root / "Archive"
        new.mkdir()
        self.drop = True
        with self.assertRaises(ConnectionError):
            self.devices[A].change_destination(str(new), RSYNC)
        with self.assertRaisesRegex(ValueError, "already uses"):
            self.devices[B].change_destination(str(new), RSYNC)
        self.assertEqual(self.devices[A].test()["destination"], str(new))

    def test_retry_while_first_commit_is_still_in_probe(self):
        self.pair(A)
        self.pair(B)
        new, other = self.root / "first", self.root / "second"
        new.mkdir()
        other.mkdir()
        original = self.probe

        def delayed(*args):
            if args[1] == str(new):
                for action in (lambda: self.devices[A].change_destination(str(other), RSYNC),
                               lambda: self.devices[A].call("status"), self.devices[A].test):
                    with self.assertRaisesRegex(ValueError, "busy"):
                        action()
                record = self.reg.records[A]
                self.assertEqual(record["reserved_destination"], str(new))
                self.assertEqual(record["destination"], str(self.folders[A]))
                for path in (new, self.folders[A]):
                    with self.assertRaisesRegex(ValueError, "already uses"):
                        self.devices[B].change_destination(str(path), RSYNC)
            return original(*args)

        self.drop = True
        with patch.object(self, "probe", delayed), self.assertRaises(ConnectionError):
            self.devices[A].change_destination(str(new), RSYNC)
        self.assertEqual(self.devices[A].test()["destination"], str(new))
        self.assertEqual(self.devices[B].test()["destination"], str(self.folders[B]))

    def test_delayed_request_cannot_commit_after_reconciliation(self):
        self.pair(A)
        self.pair(B)
        new = self.root / "delayed"
        new.mkdir()
        held = []

        def intercept(*args):
            if args[1].endswith(" commit"):
                held.append(args)
                raise ConnectionError("Disconnected before dispatch")
            return self.ssh(*args)

        with patch.object(connection, "_remote", intercept), self.assertRaises(ConnectionError):
            self.devices[A].change_destination(str(new), RSYNC)
        self.assertIn("reserved_destination", self.reg.records[A])
        self.assertEqual(self.devices[A].test()["destination"], str(self.folders[A]))
        self.devices[B].change_destination(str(new), RSYNC)
        with self.assertRaisesRegex(ValueError, "expired"):
            self.ssh(*held[0])
        self.assertEqual(self.devices[A].test()["destination"], str(self.folders[A]))
        self.assertEqual(self.devices[B].test()["destination"], str(new))

    def test_change_folder_after_lost_reply_and_disconnected_drive(self):
        self.pair(A)
        lost = self.root / "Unplugged"
        lost.mkdir()
        self.drop = True
        with self.assertRaises(ConnectionError):
            self.devices[A].change_destination(str(lost), RSYNC)
        lost.rmdir()
        replacement = str(self.folders[A])
        self.assertEqual(self.devices[A].change_destination(replacement, RSYNC)["destination"],
                         replacement)

    def test_cancelled_password_prompt_does_not_block_legacy_import(self):
        with patch.object(connection, "_remote", side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            self.pair(A)
        self.assertFalse(self.reg.key(A).exists())
        key = generate(self.reg.legacy_key)
        self.reg.legacy_hosts.write_text(f"filmkorn-scanner.local {self.hosts[A]}\n")
        transfer = generate(self.root / "old")
        self.reg.authorized.write_text(transfer + " pi@filmkorn-scanner\n")
        state = dict(id=A, protocol=1, pending=False, user_host=MAC, control_key=key,
                     public_key=transfer, destination=str(self.folders[A]))
        with patch.object(connection, "_remote", return_value=json.dumps(state)):
            self.assertTrue(self.devices[A].import_existing(MAC, "16mm")["legacy"])

    def test_wrong_device_reply_is_rejected(self):
        with patch.object(connection, "_remote", return_value=json.dumps({"id": B, "protocol": 1})):
            with self.assertRaisesRegex(ValueError, "unexpected ID"):
                self.pair(A)
        self.assertEqual(self.reg.records, {})
        self.assertFalse(self.reg.authorized.exists())
