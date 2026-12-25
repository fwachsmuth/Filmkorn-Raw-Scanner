"""Run the Mac and Pi pairing code together with disposable homes and keys."""

from argparse import Namespace
from contextlib import ExitStack, redirect_stdout
import fcntl
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / "host-computer/helper"), str(ROOT / "raspi")]
from pairing import manage
import registry
from registry import Registry, alias
import scanner_connection as connection
import scanners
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
        with patch.multiple(manage, APP=root, SSH=root / ".ssh", LOCK=root / "lock", HOST_KEY=root / "host.pub",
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

    def test_interactive_pairing_confirms_the_selected_scanner_and_folder(self):
        self.pair(A)
        out = io.StringIO()
        args = Namespace(action="manage", id=None, path=str(self.folders[B]))
        with patch.object(scanners, "setup", return_value=RSYNC), \
                patch.object(scanners, "mac_login", return_value=MAC), \
                patch.object(scanners, "SERVER_KEY", self.root / "host.pub"), \
                patch("builtins.input", side_effect=["2", "p", "Super 8", "y"]), redirect_stdout(out):
            unit, endpoint = scanners.choose(self.reg, [d.endpoint for d in self.devices.values()], args)
            self.assertEqual(scanners.perform(self.reg, unit, endpoint, args), "pair")
        self.assertEqual(unit, B)
        self.assertEqual(self.reg.records[B]["label"], "Super 8")
        self.assertEqual(self.reg.records[A]["label"], A)
        self.assertIn("Super 8 is paired", out.getvalue())
        self.assertIn(str(self.folders[B]), out.getvalue())
        self.assertNotIn(str(self.folders[A]), out.getvalue())

    def test_first_pairing_runs_mac_setup_once_then_adds_a_second_scanner(self):
        args = Namespace(action="pair", path=None)
        out = io.StringIO()
        with patch.object(scanners, "receiver", side_effect=[None, RSYNC, RSYNC]), \
                patch.object(scanners, "mac_login", return_value=MAC), \
                patch.object(scanners, "SERVER_KEY", self.root / "host.pub"), \
                patch.object(scanners, "subprocess") as setup, \
                patch("builtins.input", side_effect=["y", "16 mm", str(self.folders[A]), "y",
                                                     "8 mm", str(self.folders[B]), "y"]), redirect_stdout(out):
            self.assertFalse(self.reg.records)
            for unit in (A, B):
                scanners.perform(self.reg, unit, self.devices[unit].endpoint, args)
            setup.run.assert_called_once_with(["bash", str(scanners.HERE / "setup_mac.sh")], check=True)
        for unit, name in ((A, "16 mm"), (B, "8 mm")):
            self.assertIn(name + " is paired", out.getvalue())
            self.assertEqual(self.devices[unit].test()["destination"], str(self.folders[unit]))
            self.assertEqual((self.root / unit / ".ssh" / manage.LABEL).read_text(), name)

    def test_scanner_names_follow_their_own_pairing(self):
        self.pair(A)
        self.pair(B)
        a = self.root / A / ".ssh" / manage.LABEL
        b = self.root / B / ".ssh" / manage.LABEL
        self.assertEqual(a.read_text(), A)
        self.devices[A].rename("Super 8")
        self.assertEqual(a.read_text(), "Super 8")
        self.assertEqual(b.read_text(), B)
        self.assertEqual(self.reg.records[A]["label"], "Super 8")
        with self.assertRaises(ValueError):
            self.devices[A].rename("Bad\nname")
        self.assertEqual(a.read_text(), "Super 8")
        b.unlink()  # An existing pairing from before scanner names were synced.
        self.reg.update(B, label="16mm")
        self.devices[B].test()
        self.assertEqual(b.read_text(), "16mm")
        self.devices[A].unpair()
        self.assertFalse(a.exists())
        self.assertEqual(b.read_text(), "16mm")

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

    def test_continue_after_commit_reply_lost_with_frames_waiting(self):
        self.drop = True
        with self.assertRaises(ConnectionError):
            self.pair(A)
        expiry = self.reg.records[A]["expires"]
        root = self.root / A
        frame = root / "ramdisk/00000001.dng"
        frame.write_bytes(b"waiting")
        with (root / "lock").open("a") as scan, patch.object(time, "time", return_value=expiry + 15):
            fcntl.flock(scan, fcntl.LOCK_SH)
            self.assertIn("expiry-time", self.reg.authorized.read_text())
            self.assertFalse(self.devices[A].resume(RSYNC)["pending"])
            self.assertNotIn("expiry-time", self.reg.authorized.read_text())
            for change in (self.devices[A].unpair, self.devices[A].test,
                           lambda: self.devices[A].change_destination(str(self.folders[B]), RSYNC)):
                with self.assertRaisesRegex(ValueError, "busy"):
                    change()
        self.assertEqual(frame.read_bytes(), b"waiting")
        with self.assertRaisesRegex(ValueError, "transferring"):
            self.devices[A].unpair()

    def test_temporary_grant_uses_mac_time_and_never_replaces_a_permanent_grant(self):
        now = int(time.time())
        scanner_clock = Namespace(time=lambda: now - 7200, strftime=time.strftime, gmtime=time.gmtime)
        self.drop = True
        with patch.object(manage, "time", scanner_clock), patch.object(time, "time", return_value=now), \
                self.assertRaises(ConnectionError):
            self.pair(A)
        expected = time.strftime("%Y%m%d%H%M%SZ", time.gmtime(now + 600))
        self.assertIn(f'expiry-time="{expected}"', self.reg.authorized.read_text())
        with patch.object(self.reg, "_save", side_effect=OSError), self.assertRaises(OSError):
            self.reg.finish(A)
        active = self.reg.authorized.read_bytes()
        self.assertNotIn(b"expiry-time", active)
        with patch.object(connection, "_remote", side_effect=ConnectionError), self.assertRaises(ConnectionError):
            self.devices[A].resume(RSYNC)
        self.assertEqual(self.reg.authorized.read_bytes(), active)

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

    def legacy_pairing(self):
        root = self.root / A
        ssh = root / ".ssh"
        ssh.mkdir()
        self.reg.ssh.mkdir()
        control = generate(self.reg.legacy_key)
        self.reg.legacy_hosts.write_text(f"filmkorn-scanner.local {self.hosts[A]}\n")
        transfer = generate(ssh / manage.IDENTITY) + " pi@filmkorn-scanner\n"
        (ssh / (manage.IDENTITY + ".pub")).write_text(transfer)
        self.reg.authorized.write_text(transfer)
        (ssh / "authorized_keys").write_text(control + " scanning-film@my-mac\n")
        (root / ".user_and_host").write_text(MAC + "\n")
        for name in (".scan_destination", ".host_path"):
            (root / name).write_text(str(self.folders[A]) + "\n")
        return root, ssh

    def test_rejected_import_keeps_the_legacy_scanner_inactive(self):
        root, ssh = self.legacy_pairing()
        # A lost reply on 1.2 can leave the Mac's folder setting out of date.
        (self.reg.root / ".paired").touch()
        (self.reg.root / ".scan_destination").write_text(str(self.folders[B]))
        self.devices[B].pair(MAC, str(self.folders[A]), B, RSYNC, self.server)
        with self.assertRaisesRegex(ValueError, "already uses"):
            self.devices[A].import_existing(MAC, A)
        self.assertNotIn(A, self.reg.records)
        self.assertFalse((ssh / manage.OWNER).exists())
        self.assertEqual(self.devices[B].test()["destination"], str(self.folders[A]))

    def test_forget_interrupted_import_removes_only_the_verified_legacy_grant(self):
        root, ssh = self.legacy_pairing()
        self.pair(B)
        other = self.reg.authorized.read_text().splitlines(keepends=True)[0]
        self.assertIn(B, other)
        write = registry._write

        def interrupt(path, data):
            if path == self.reg.authorized:
                raise OSError("Interrupted before updating the transfer key")
            write(path, data)

        with patch.object(registry, "_write", interrupt), self.assertRaises(OSError):
            self.devices[A].import_existing(MAC, A)
        self.assertTrue(self.reg.records[A]["pending"])
        self.assertFalse((ssh / manage.OWNER).exists())
        self.reg.forget(A)
        self.assertEqual(self.reg.authorized.read_text(), other)
        self.assertFalse(self.devices[B].test()["pending"])

    def test_resume_legacy_import_after_mac_saved_the_folder(self):
        root, ssh = self.legacy_pairing()
        with patch.object(self.devices[A], "call", side_effect=ConnectionError), self.assertRaises(ConnectionError):
            self.devices[A].import_existing(MAC, A)
        self.assertFalse((ssh / manage.OWNER).exists())
        with self.assertRaisesRegex(ValueError, "already uses"):
            self.reg.check_destination(B, self.folders[A])
        self.assertFalse(self.devices[A].resume(RSYNC)["pending"])
        self.assertTrue((ssh / manage.OWNER).exists())

    def test_import_120_pairing_from_mac_menu(self):
        root, ssh = self.legacy_pairing()
        with patch.multiple(manage, APP=root, SSH=ssh, LOCK=root / "lock", HOST_KEY=root / "host.pub",
                            scanner_id=lambda: A):
            self.assertTrue(manage.reconcile())
            self.assertTrue(manage.legacy_pairing())
            self.assertFalse(manage.available())
            self.assertFalse(manage.is_paired())
            out = io.StringIO()
            with patch.object(scanners, "mac_login", return_value=MAC), redirect_stdout(out), \
                    patch("builtins.input", side_effect=["i", "y"]):
                result = scanners.perform(self.reg, A, self.devices[A].endpoint, Namespace(action="manage"))
            self.assertIn("[I] Import a pairing from before 1.3", out.getvalue())
            self.assertEqual(result, "import")
            self.assertTrue(manage.is_paired(MAC, str(self.folders[A])))
            self.assertFalse(manage.legacy_pairing())
            self.assertEqual(self.reg.key(A).read_bytes(), self.reg.legacy_key.read_bytes())
            self.assertEqual(self.reg.records[A]["destination"], str(self.folders[A]))
            self.assertFalse(self.reg.records[A]["pending"])
            self.assertTrue(self.reg.records[A]["legacy"])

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

    def test_prepare_reply_lost_reuses_record_and_keys(self):
        self.pair(B)
        previous = self.devices[B].test()
        def lose(*args):
            self.ssh(*args)
            raise ConnectionError("Cable disconnected")
        with patch.object(connection, "_remote", lose), self.assertRaises(ConnectionError):
            self.pair(A)
        key = self.reg.key(A).read_bytes()
        self.assertTrue(self.reg.records[A]["preparing"])
        with self.assertRaisesRegex(ValueError, "already uses"):
            self.reg.check_destination(B, self.folders[A])
        self.assertFalse(self.devices[A].resume(RSYNC)["pending"])
        self.assertEqual(self.reg.key(A).read_bytes(), key)
        self.assertEqual(self.devices[B].test(), previous)

    def test_unpair_refusal_does_not_remove_the_transfer_grant(self):
        self.pair(A)
        key = self.reg.authorized.read_bytes()
        (self.root / A / "ramdisk/pending.dng").touch()
        with self.assertRaisesRegex(ValueError, "transferring"):
            self.devices[A].unpair()
        self.assertEqual(self.reg.authorized.read_bytes(), key)
        self.assertIn(A, self.reg.records)

    def test_disconnect_after_unpair_requires_explicit_local_forget(self):
        self.pair(A)
        self.pair(B)
        previous = self.devices[B].test()
        def lose(*args):
            result = self.ssh(*args)
            if args[1].endswith(" unpair"):
                raise ConnectionError("Cable disconnected")
            return result
        with patch.object(connection, "_remote", lose), self.assertRaisesRegex(ValueError, "not confirmed"):
            self.devices[A].unpair()
        self.assertIn(A, self.reg.records)
        self.assertNotIn(A, (self.root / A / ".ssh/authorized_keys").read_text())
        self.reg.forget(A)
        self.assertNotIn(A, self.reg.authorized.read_text())
        self.assertEqual(self.devices[B].test(), previous)

    def test_moved_card_blocks_ssh_and_transfer_before_reset(self):
        self.pair(A)
        self.pair(B)
        saved = self.devices[B].test()
        card = self.root / A
        # The card and its original credentials are now in a different Pi.
        auth = card / ".ssh/authorized_keys"
        other = self.hosts[B] + " manually-added\n"
        auth.write_text(auth.read_text() + other)
        with patch.multiple(manage, APP=card, SSH=card / ".ssh", LOCK=card / "lock",
                            RAMDISK=card / "ramdisk", HOST_KEY=card / "host.pub",
                            scanner_id=lambda: B, OTP=card / "otp", _run=self.run_command), \
                patch.object(Path, "is_mount", return_value=True):
            self.assertFalse(manage.is_paired())
            with self.assertRaises(ValueError):
                manage.active_ssh_options()
            self.assertFalse(manage.reconcile(before_ssh=True))
            self.assertEqual(auth.read_text(), other)
            self.assertTrue((manage.SSH / manage.QUARANTINE).exists())
            with manage.idle():
                manage.factory_reset()
            self.assertFalse((manage.SSH / manage.QUARANTINE).exists())
            self.assertFalse((manage.SSH / manage.IDENTITY).exists())
            self.assertEqual(auth.read_text(), other)
        self.assertEqual(self.devices[B].test(), saved)

    def test_changed_host_key_and_restored_paths_do_not_grant_access(self):
        self.pair(A)
        card = self.root / A
        with patch.multiple(manage, APP=card, SSH=card / ".ssh", LOCK=card / "lock",
                            HOST_KEY=card / "host.pub", scanner_id=lambda: A):
            self.assertTrue(manage.is_paired())
            manage.HOST_KEY.write_text(self.hosts[B])
            self.assertFalse(manage.reconcile(before_ssh=True))
            self.assertFalse(manage.is_paired())
            self.assertNotIn(A, (manage.SSH / "authorized_keys").read_text())
            (manage.SSH / manage.QUARANTINE).unlink()
            (manage.SSH / manage.OWNER).unlink()
            self.assertFalse(manage.is_paired())

    def test_crash_after_each_pairing_write(self):
        self.interrupt_writes(removing=False)

    def test_crash_after_each_unpair_write(self):
        self.interrupt_writes(removing=True)

    def interrupt_writes(self, *, removing):
        # Reopen the Mac registry and run the actual Pi boot reconciliation
        # after each individual write on either side of the connection.
        for module in (manage, registry):
            index = 0
            while True:
                case = TwoScanners()
                case.setUp()
                try:
                    if removing:
                        case.pair(A)
                    writes = []
                    write = module._write
                    def interrupt(path, data):
                        write(path, data)
                        writes.append(path.name)
                        if len(writes) == index + 1:
                            raise KeyboardInterrupt
                    with patch.object(module, "_write", interrupt):
                        try:
                            if removing:
                                case.devices[A].unpair()
                            else:
                                case.pair(A)
                        except KeyboardInterrupt:
                            pass
                        else:
                            break
                    with self.subTest(module=module.__name__, index=index, path=writes[-1]):
                        card = case.root / A
                        with patch.multiple(manage, APP=card, SSH=card / ".ssh", LOCK=card / "lock",
                                            HOST_KEY=card / "host.pub", scanner_id=lambda: A):
                            manage.reconcile(before_ssh=True)
                        case.reg.__exit__(None, None, None)
                        with Registry() as case.reg:
                            device = case.devices[A]
                            device.reg = case.reg
                            if removing:
                                auth = card / ".ssh/authorized_keys"
                                if A in auth.read_text():
                                    device.unpair()
                                elif A in case.reg.records:
                                    case.reg.forget(A)
                                self.assertNotIn(A, auth.read_text())
                                self.assertNotIn(A, case.reg.authorized.read_text())
                            else:
                                if A not in case.reg.records:
                                    case.pair(A)
                                elif case.reg.records[A]["pending"]:
                                    device.resume(RSYNC)
                                self.assertEqual(device.test()["destination"], str(case.folders[A]))
                                device.unpair()
                            self.assertNotIn(A, case.reg.records)
                    index += 1
                finally:
                    case.doCleanups()
            self.assertGreater(index, 5)
