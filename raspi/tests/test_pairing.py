"""Run Pi pairing against temporary keys and folders, with no network or sudo."""

import base64
from contextlib import ExitStack
import fcntl
import json
import os
from pathlib import Path
import shlex
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from pairing import manage


def public_key(byte):
    blob = b"\x00\x00\x00\x0bssh-ed25519\x00\x00\x00\x20" + byte * 32
    return "ssh-ed25519 " + base64.b64encode(blob).decode()


ID = "0000000012345678"
MAC = "me@My-Mac.local"
KEY = public_key(b"a")
SERVER = public_key(b"b")
OTHER = public_key(b"c")
UNRELATED = (OTHER + " scanning-me@another\n# scanning-me@my-mac\n").encode()


class Pairing(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        root = Path(stack.enter_context(tempfile.TemporaryDirectory()))
        self.folder = root / "Mac's $USB `disk` & Straße"
        self.folder.mkdir()
        stack.enter_context(patch.multiple(manage, APP=root, SSH=root / ".ssh",
                                           RAMDISK=root / "ramdisk", LOCK=root / "lock", OTP=root / "otp",
                                           scanner_id=lambda: ID))
        manage.RAMDISK.mkdir()
        manage.SSH.mkdir()
        (root / "host.pub").write_text(SERVER)
        stack.enter_context(patch.object(manage, "HOST_KEY", root / "host.pub"))
        self.auth = manage.SSH / "authorized_keys"
        self.auth.write_bytes(UNRELATED)
        self.identity = manage.SSH / manage.IDENTITY
        self.pin = manage.SSH / "filmkorn_known_hosts"
        self.services = []
        self.transfers = []
        self.restart_error = False
        self.transfer_error = False
        self.route = "eth0"
        self.real_run = manage._run
        stack.enter_context(patch.object(manage, "_run", self.run_command))
        stack.enter_context(patch.object(Path, "is_mount", return_value=True))
        stack.enter_context(patch.dict(os.environ, SSH_CONNECTION="10.0.0.1 1234 10.0.0.2 22"))

    def run_command(self, command, *args, **kwargs):
        if command == "ip":
            if "route" in args:
                return json.dumps([{"dev": self.route}])
            self.assertIn("eth0", args)
            return '[{"addr_info":[{"local":"10.0.0.2"}]}]'
        if command == "ssh-keygen":
            return self.real_run(command, *args, **kwargs)
        if command == "sudo":
            self.services.append(args)
            if args[1] == "restart" and self.restart_error:
                raise subprocess.CalledProcessError(1, args)
            return ""
        self.assertEqual(kwargs["env"]["FILMKORN_PAIR_HOST"], "my-mac.local")
        if command == "rsync":
            self.assertIn("--protect-args", args)
            remote = next(a.split("=", 1)[1] for a in args if a.startswith("--rsync-path="))
            self.assertEqual(shlex.split(remote), ["test", "-d", str(self.folder), "&&", "exec", manage.RSYNC[1]])
            self.assertIn("ProxyUseFdpass=yes", args[args.index("-e") + 1])
            self.assertEqual(args[-1], f"{MAC}:{self.folder}/")
            self.transfers.append(args)
            if self.transfer_error:
                raise subprocess.CalledProcessError(23, args)
            shutil.copyfile(args[-2], self.folder / Path(args[-2]).name)
            return ""
        self.assertEqual(command, "ssh")
        self.assertIn("ProxyUseFdpass=yes", args)
        self.assertIn("StrictHostKeyChecking=yes", args)
        self.assertEqual(args[-2], MAC)
        pin = next(a.split("=", 1)[1] for a in args if a.startswith("UserKnownHostsFile="))
        if not pin.endswith("/known_hosts"):
            self.assertEqual(Path(pin).read_text(), f"my-mac.local {SERVER}\n")
        remote = shlex.split(args[-1])
        if remote[-1] == "--version":
            self.assertEqual(remote[:4], ["test", "-d", str(self.folder), "&&"])
            return "rsync  version 3.4.0  protocol version 32"
        if remote[0] == "/usr/bin/python3":
            return subprocess.check_output(remote, text=True)
        probe = Path(remote[3])
        self.assertEqual(probe.parent, self.folder)
        self.assertEqual(remote, ["cmp", "-s", "-", str(probe), "&&", "rm", "-f", str(probe)])
        self.assertEqual(probe.read_text(), kwargs["input"])
        probe.unlink()
        return ""

    def call(self, operation, **kwargs):
        return manage.dispatch(operation, {"id": ID, **kwargs})

    def prepare(self, **kwargs):
        values = dict(host_key=KEY, user_host=MAC, server_key=SERVER)
        return self.call("prepare", **{**values, **kwargs})

    def commit(self, operation="commit", **kwargs):
        values = dict(host_key=KEY, user_host=MAC, destination=str(self.folder), rsync_path=manage.RSYNC[1])
        if (not manage._pending(ID) and manage._read(manage.APP / ".user_and_host")
                and "change_id" not in kwargs):
            values["change_id"] = self.call("status", begin_change=KEY)["change_id"]
        return self.call(operation, **{**values, **kwargs})

    def test_pair_transfer_retry_and_unpair(self):
        session = "a" * 32
        manage.OTP.write_text(session)
        with patch.dict(os.environ, FILMKORN_OTP_SESSION=session):
            state = self.prepare()
        self.assertEqual(self.prepare(), state)
        self.assertTrue(state["pending"])
        self.assertEqual(state["control_key"], KEY)
        self.assertFalse(self.identity.exists())
        self.assertIn('restrict,expiry-time="', self.auth.read_text())
        self.assertFalse((manage.APP / ".host_path").exists())
        with patch.dict(os.environ, SSH_ORIGINAL_COMMAND=manage.COMMAND + " status"):
            self.assertEqual(self.call("pending"), state)
        with patch.dict(os.environ, SSH_ORIGINAL_COMMAND=manage.COMMAND + " unpair"):
            with self.assertRaises(ValueError):
                self.call("pending", host_key=KEY)
        with patch.dict(os.environ, SSH_ORIGINAL_COMMAND=manage.COMMAND + " commit"):
            active = self.commit("pending")
        self.assertFalse(active["pending"])
        self.assertEqual(active["public_key"], state["public_key"])
        self.assertEqual(self.call("test"), active)
        self.assertEqual(len(self.transfers), 2)
        self.assertEqual(manage.rsync_path(), manage.RSYNC[1])
        self.assertEqual((manage.APP / ".host_path").read_text(), str(self.folder) + "\n")
        self.assertEqual(list(self.folder.iterdir()), [])
        self.assertIn(f"UserKnownHostsFile={self.pin}", manage.active_ssh_options())
        self.assertNotIn("expiry-time", self.auth.read_text())
        self.assertIn(("-n", manage.OTP_HELPER, "revoke", session), self.services)
        with self.assertRaises(ValueError):
            self.call("unpair", host_key=OTHER)
        self.assertEqual(active, self.call("status"))
        empty = self.call("unpair", host_key=KEY)
        self.assertFalse(empty["user_host"] or empty["public_key"] or empty["destination"])
        self.assertEqual(self.auth.read_bytes(), UNRELATED)
        self.assertFalse(self.identity.exists() or self.pin.exists())
        self.assertTrue((manage.SSH / "filmkorn_unpaired").exists())

    def test_recovery_keeps_current_pair_until_commit(self):
        self.prepare()
        active = self.commit()
        original = self.identity.read_bytes()
        staged = self.prepare(host_key=OTHER)
        self.assertEqual(self.call("status"), active)
        self.assertEqual(self.call("status", host_key=OTHER), staged)
        self.assertEqual(self.call("test"), active)
        with self.assertRaises(ValueError):
            self.call("cancel", host_key=KEY)
        self.transfer_error = True
        with self.assertRaises(ValueError):
            self.commit(host_key=OTHER)
        self.assertEqual(self.call("cancel", host_key=OTHER), active)
        self.assertEqual(original, self.identity.read_bytes())
        self.assertNotIn("filmkorn-pending", self.auth.read_text())
        self.assertFalse((manage.SSH / "filmkorn_pending").exists())
        with self.assertRaises(ValueError):
            self.prepare(user_host="other@Mac.local")

    def test_failed_restart_restores_files(self):
        self.prepare()
        active = self.commit()
        (manage.APP / "lsyncd.active.conf").symlink_to("lsyncd-ethernet.conf")
        self.folder = self.folder / "new"
        self.folder.mkdir()
        self.restart_error = True
        with self.assertRaises(subprocess.CalledProcessError):
            self.commit()
        self.assertEqual(self.call("status"), active)
        self.assertEqual(self.services[-1], ("systemctl", "start", "filmkorn-lsyncd.service"))

    def test_import_hint_requires_a_legacy_grant_and_matching_folder(self):
        self.assertIsNone(manage.legacy_pairing())
        for name, value in ((".user_and_host", MAC), (".host_path", "/old"), (".scan_destination", "/old")):
            (manage.APP / name).write_text(value + "\n")
        # Settings restored from the controller do not establish an old pairing.
        self.assertIsNone(manage.legacy_pairing())
        self.identity.touch()
        self.identity.with_suffix(".pub").write_text(SERVER + " pi@filmkorn-scanner\n")
        self.assertIsNone(manage.legacy_pairing())
        self.auth.write_text(KEY + " scanning-me@My-Mac\n")
        pairing = manage.legacy_pairing()
        self.assertTrue(pairing)
        self.assertFalse(manage.is_paired())
        self.assertFalse(manage.pairing_app_copied(pairing))
        manage.pairing_app_copied(pairing, remember=True)
        self.assertTrue(manage.pairing_app_copied(pairing))
        with patch.object(manage, "scanner_id", return_value="0000000000000002"):
            self.assertFalse(manage.pairing_app_copied(manage.legacy_pairing()))
        for name in (manage.OWNER, manage.JOURNAL, manage.QUARANTINE, "filmkorn_unpaired",
                     "filmkorn_pending.json", "filmkorn_reset"):
            path = manage.SSH / name
            path.touch()
            self.assertIsNone(manage.legacy_pairing(), name)
            path.unlink()
        (manage.APP / ".host_path").write_text("/different")
        self.assertIsNone(manage.legacy_pairing())
        with manage.idle():
            manage.factory_reset()
        self.assertFalse((manage.SSH / manage.PAIRING_APP).exists())

    def test_existing_pairing_needs_no_new_key(self):
        self.real_run("ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", str(self.identity),
                      "-C", "pi@filmkorn-scanner")
        previous = self.identity.read_bytes()
        self.auth.write_bytes(UNRELATED + (KEY + " scanning-me@My-Mac\n").encode())
        for name, value in ((".user_and_host", MAC), (".host_path", "/old"), (".scan_destination", "/old")):
            (manage.APP / name).write_text(value + "\n")
        self.assertFalse(manage.is_paired())
        with self.assertRaisesRegex(ValueError, "control key does not match"):
            self.call("status", legacy_key=OTHER)
        self.assertTrue(manage.legacy_pairing())
        self.assertFalse(manage.is_paired())
        status = self.call("status")
        self.assertFalse(manage.is_paired())
        expected = dict(legacy_key=KEY, public_key=status["public_key"], user_host=MAC)
        with self.assertRaisesRegex(ValueError, "details changed"):
            self.call("status", **expected, destination="/other")
        self.assertFalse(manage.is_paired())
        self.assertEqual(self.call("status", **expected, destination="/old")["destination"], "/old")
        self.assertTrue(manage.is_paired())
        updated = self.commit()
        self.assertEqual(updated["destination"], str(self.folder))
        self.assertEqual(self.identity.read_bytes(), previous)
        self.assertFalse(self.pin.exists())
        with manage.idle():
            manage.factory_reset()
        self.assertEqual(self.auth.read_bytes(), UNRELATED)
        self.assertFalse(self.identity.exists())
        self.assertFalse((manage.APP / ".scan_destination").exists())

    def test_reject_invalid_or_busy_requests(self):
        with self.assertRaises(ValueError):
            self.call("status", id="0000000000000001")
        self.route = "wlan0"
        with self.assertRaises(ValueError):
            self.prepare()
        self.route = "eth0"
        with manage.LOCK.open("a") as scan:
            fcntl.flock(scan, fcntl.LOCK_SH)
            with self.assertRaisesRegex(ValueError, "busy"):
                self.prepare()
        (manage.RAMDISK / "roll").mkdir()
        frame = manage.RAMDISK / "roll/1.dng"
        frame.touch()
        with self.assertRaisesRegex(ValueError, "transferring"):
            self.prepare()
        frame.unlink()
        for bad in ({"host_key": KEY + "\n" + OTHER}, {"user_host": "-o@Mac.local"},
                    {"server_key": "ssh-ed25519 broken"}):
            with self.assertRaises(ValueError):
                self.prepare(**bad)
        self.prepare()
        for bad in ({"destination": "relative"}, {"destination": "/a/../b"}, {"destination": "/a\nb"},
                    {"rsync_path": "/bin/sh"}, {"host_key": OTHER}):
            with self.assertRaises(ValueError):
                self.commit(**bad)
        self.assertFalse(self.transfers)

    def test_lost_reply_and_timeout(self):
        self.prepare()
        with patch.object(manage.time, "time", return_value=2**32):
            self.assertFalse(self.call("status")["pending"])
            with self.assertRaises(ValueError):
                self.commit()
            self.assertTrue(self.prepare(host_key=OTHER)["pending"])
        self.assertEqual(self.auth.read_text().count("filmkorn-pending-"), 1)
