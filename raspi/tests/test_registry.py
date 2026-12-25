"""Use disposable Mac homes and local OpenSSH tools. No scanner is needed."""

import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "host-computer/helper"))
import registry
import scanners


A, B = "1000000012345678", "10000000abcdef98"
MAC = "film@my-mac.local"


def keypair(path, comment=""):
    subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", comment,
                    "-f", str(path)], check=True)
    return path.with_suffix(".pub").read_text().strip()


class Pairings(unittest.TestCase):
    def setUp(self):
        area = tempfile.TemporaryDirectory()
        self.addCleanup(area.cleanup)
        self.home = Path(area.name).resolve() / "Mac user"
        self.home.mkdir()
        self.source = self.home / "checkout"
        self.source.mkdir()
        for change in (patch.dict(os.environ, HOME=str(self.home), FILMKORN_CONFIG_DIR=""),
                       patch.object(registry, "SOURCE", self.source)):
            change.start()
            self.addCleanup(change.stop)
        self.ssh = self.home / ".ssh"
        self.ssh.mkdir()
        self.root = self.home / "Library/Application Support/Filmkorn Scanner"
        self.folders = {A: self.home / "My Super 8", B: self.home / "16 mm – Küste"}
        self.hosts = {}
        self.status = {}
        for identifier, folder in self.folders.items():
            folder.mkdir()
            self.hosts[identifier] = keypair(self.home / ("server" + identifier))
            key = keypair(self.home / ("transfer" + identifier), "pi@filmkorn-scanner")
            self.status[identifier] = dict(id=identifier, protocol=1, public_key=key,
                                           user_host=MAC, pending=False, destination=str(folder))

    def pair(self, reg, identifier):
        reg.ensure_key(identifier)
        with reg.pair(self.status[identifier], self.hosts[identifier], identifier):
            self.assertTrue(reg.records[identifier]["pending"])
        self.assertFalse(reg.records[identifier]["pending"])

    def test_pair_from_mac_host_key_file(self):
        key = self.home / "ssh_host_ed25519_key"
        public = keypair(key, "Mac host")
        path = key.with_suffix(".pub")
        args = SimpleNamespace(action="pair", path=str(self.folders[A]))
        with registry.Registry() as reg, patch.object(scanners, "SERVER_KEY", path), \
                patch.object(scanners, "setup", return_value="/usr/local/bin/rsync"), \
                patch.object(scanners, "mac_login", return_value=MAC), \
                patch.object(scanners.Connection, "_prepare") as prepare, \
                patch("builtins.input", side_effect=["Super 8", "y"] * 2), \
                patch("sys.stdout", new=io.StringIO()):
            device = SimpleNamespace(id=A)
            path.write_text(public + "\n" + self.hosts[B] + "\n")
            with self.assertRaisesRegex(ValueError, "SSH public key"):
                scanners.perform(reg, A, device, args)
            self.assertNotIn(A, reg.records)
            path.write_text(public + "\n")
            with self.assertRaisesRegex(ValueError, "unfinished"):
                scanners.perform(reg, A, device, args)
            prepare.assert_called_once()
            self.assertEqual(reg.records[A]["server_key"], " ".join(public.split()[:2]))

    def test_isolated_credentials_and_precise_offline_forget(self):
        config = (b"ServerAliveInterval 123\nHost filmkorn-scanner.local dev\n"
                  b"  IdentityFile ~/.ssh/id_filmkorn-scanner-dev_ed25519")
        others = b"# pi@filmkorn-scanner\nssh-ed25519 unrelated pi@filmkorn-scanner"
        dev = self.ssh / "id_filmkorn-scanner-dev_ed25519"
        dev.write_bytes(b"untouched")
        with registry.Registry() as reg:
            reg.config.write_bytes(config)
            reg.authorized.write_bytes(others)
            self.pair(reg, A)
            self.pair(reg, B)
            self.assertNotEqual(reg.key(A).read_bytes(), reg.key(B).read_bytes())
            for identifier in (A, B):
                name = registry.alias(identifier)
                self.assertEqual(reg.pin(identifier).read_text(), f"{name} {self.hosts[identifier]}\n")
                options = self.ssh_options(reg, name)
                self.assertIn("user pi", options)
                self.assertIn(f"identityfile ~/.ssh/filmkorn-scanner/{identifier}/id_ed25519", options)
                self.assertIn("stricthostkeychecking true", options)
                self.assertIn("serveraliveinterval 123", options)
            self.assertIn("identityfile ~/.ssh/id_filmkorn-scanner-dev_ed25519",
                          self.ssh_options(reg, "dev"))
            for path in (reg.key(B), reg.pin(B), reg.path, reg.authorized):
                self.assertEqual(path.stat().st_mode & 0o777, 0o600)
            keep = reg.key(B).read_bytes()
            self.folders[A].rmdir()
        with registry.Registry() as reg:
            self.assertEqual(set(reg.records), {A, B})
            reg.update(B, label="Küste")
            reg.forget(A)
            self.assertEqual(reg.records[B]["label"], "Küste")
            self.assertEqual(reg.key(B).read_bytes(), keep)
            self.assertFalse(reg.key(A).parent.exists())
            self.assertNotIn(A.encode(), reg.config.read_bytes())
            self.assertNotIn(A.encode(), reg.authorized.read_bytes())
            self.assertIn(B.encode(), reg.authorized.read_bytes())
            self.assertIn(B.encode(), reg.config.read_bytes())
            reg.forget(B)
            self.assertEqual(reg.config.read_bytes(), config)
            self.assertEqual(reg.authorized.read_bytes(), others)
            self.assertEqual(dev.read_bytes(), b"untouched")
            self.assertEqual(json.loads(reg.path.read_bytes())["scanners"], {})

    def ssh_options(self, reg, name):
        return subprocess.check_output(["ssh", "-G", "-F", str(reg.config), name],
                                       stderr=subprocess.DEVNULL, text=True).splitlines()

    def test_duplicate_folders_and_missing_drives(self):
        link = self.home / "shortcut"
        link.symlink_to(self.folders[A])
        missing = self.home / "Unmounted"
        with registry.Registry() as reg:
            self.pair(reg, A)
            self.pair(reg, B)
            for path in (self.folders[A], link, missing, "relative", "/Volumes", "/", "a\nb"):
                with self.subTest(path=path), self.assertRaises(ValueError):
                    reg.update(B, destination=path)
            self.assertFalse(missing.exists())
            self.assertEqual(reg.records[B]["destination"], str(self.folders[B]))
            self.assertEqual(reg.check_destination(A, link), str(self.folders[A]))
            self.folders[A].rmdir()
            reg.update(A, label="Super 8")
            reg.forget(A)
            self.assertFalse(self.folders[A].exists())

    def test_disconnect_during_destination_change_holds_both_folders_until_verified(self):
        new = self.home / "New scans"
        new.mkdir()
        link = self.home / "shortcut"
        link.symlink_to(new)
        with registry.Registry() as reg:
            self.pair(reg, A)
            self.pair(reg, B)
            self.assertEqual(reg.reserve_destination(A, link, "one", "old"), str(new))
        with registry.Registry() as reg:
            for path in (new, link, self.folders[A]):
                with self.assertRaises(ValueError):
                    reg.check_destination(B, path)
            with self.assertRaises(ValueError):
                reg.update(A, destination=self.home / "Disconnected drive")
            reg.update(A, label="Renamed")
            with self.assertRaises(ValueError):
                reg.reserve_destination(A, self.folders[A], "two", "old")
            with self.assertRaises(ValueError):
                reg.confirm_destination(A, str(self.folders[A]), "unrelated")
            with self.assertRaises(ValueError):
                reg.update(A, destination=self.folders[A])
            reg.confirm_destination(A, str(self.folders[A]), "old")
            self.assertEqual(reg.check_destination(B, new), str(new))
            reg.reserve_destination(A, new, "two", "old")
            reg.confirm_destination(A, str(new), "two")
            self.assertEqual(reg.check_destination(B, self.folders[A]), str(self.folders[A]))

    def test_ownership_checked_again_on_confirmation(self):
        folder = self.home / "replacement"
        folder.mkdir()
        with registry.Registry() as reg:
            self.pair(reg, A)
            self.pair(reg, B)
            reg.reserve_destination(A, folder, "one", "old")
            folder.rmdir()
            folder.symlink_to(self.folders[B])
            with self.assertRaisesRegex(ValueError, "already uses"):
                reg.confirm_destination(A, str(folder), "one")
            self.assertIn("reserved_destination", reg.records[A])

    def test_stale_mount_point_is_not_a_connected_drive(self):
        with registry.Registry() as reg, patch.object(Path, "is_mount", return_value=False):
            with self.assertRaisesRegex(ValueError, "Connect the drive"):
                reg.check_destination(A, "/Volumes/Unplugged/film")

    def test_interrupted_pair_can_resume_without_replacing_keys(self):
        with registry.Registry() as reg:
            control = reg.ensure_key(A)
            with self.assertRaises(TimeoutError), reg.pair(self.status[A], self.hosts[A], A):
                raise TimeoutError
            self.assertTrue(reg.records[A]["pending"])
            self.assertIn("restrict,expiry-time=", reg.authorized.read_text())
            pending = reg.authorized.read_text()
        with registry.Registry() as reg:
            self.assertEqual(reg.ensure_key(A), control)
            with self.assertRaises(ValueError), reg.pair(self.status[A], self.hosts[B], A):
                self.fail("A changed host key was accepted.")
            reg.resume(A)
            self.assertEqual(reg.config.read_text().count("Host " + registry.alias(A)), 1)
            self.assertEqual(reg.authorized.read_text().count(registry.alias(A)), 1)
            self.assertEqual(pending, reg.authorized.read_text())
            reg.finish(A)
            self.assertNotIn("expiry-time", reg.authorized.read_text())
            self.assertFalse(reg.records[A]["pending"])

    def test_failed_local_write_preserves_old_file_and_can_resume(self):
        replace = os.replace
        with registry.Registry() as reg:
            reg.authorized.write_bytes(b"# Original\n")

            def interrupted(source, path):
                if path == reg.authorized:
                    raise OSError("Transfer interrupted")
                replace(source, path)

            reg.ensure_key(A)
            with patch.object(os, "replace", interrupted), self.assertRaises(OSError):
                self.pair(reg, A)
            self.assertEqual(reg.authorized.read_bytes(), b"# Original\n")
        with registry.Registry() as reg:
            reg.resume(A)
            self.assertTrue(reg.records[A]["pending"])
            self.assertIn(registry.alias(A), reg.authorized.read_text())
            reg.finish(A)

    def test_refuses_ambiguous_entries_and_does_not_weaken_existing_access_rules(self):
        with registry.Registry() as reg:
            config = f"Host dev {registry.alias(A)}\n  User other\n"
            reg.config.write_text(config)
            with self.assertRaises(ValueError):
                self.pair(reg, A)
            self.assertEqual(reg.config.read_text(), config)
            reg.config.unlink()
            other = "restrict " + self.status[A]["public_key"] + "\n"
            reg.authorized.write_text(other)
            with self.assertRaises(ValueError):
                self.pair(reg, A)
            self.assertEqual(reg.authorized.read_text(), other)
            self.assertFalse(reg.records)

    def test_rejects_replaced_host_pin_but_can_still_forget_locally(self):
        with registry.Registry() as reg:
            self.pair(reg, A)
            reg.pin(A).write_text(f"{registry.alias(A)} {self.hosts[B]}\n")
            with self.assertRaises(ValueError):
                reg.pin(A)
            reg.forget(A)
            self.assertFalse(reg.records)

    def test_lock_corrupt_records_and_invalid_input(self):
        with registry.Registry() as reg:
            with self.assertRaises(ValueError), registry.Registry():
                self.fail("Two helpers acquired the same lock.")
            for bad in ("..", "a" * 17, "C" * 16, "a" * 15 + "\n"):
                with self.assertRaises(ValueError):
                    reg.ensure_key(bad)
            for bad in ("ssh-ed25519 AAAA", self.hosts[A] + "\n" + self.hosts[B]):
                with self.assertRaises(ValueError), reg.pair(dict(self.status[A], public_key=bad),
                                                            self.hosts[A], A):
                    self.fail("Invalid transfer key accepted.")
            reg.path.write_bytes(b'{"version":1,"scanners":')
        with self.assertRaises(ValueError), registry.Registry():
            self.fail("Invalid scanner list was accepted.")
        self.assertEqual(reg.path.read_bytes(), b'{"version":1,"scanners":')

    def legacy(self, reg):
        keypair(reg.legacy_key, "scanning-film@my-mac")
        reg.legacy_hosts.write_text(f"filmkorn-scanner.local {self.hosts[A]}\n"
                                    f"other.local {self.hosts[B]}\n")
        subprocess.run(["ssh-keygen", "-H", "-f", str(reg.legacy_hosts)],
                       check=True, capture_output=True)
        reg.authorized.write_text(self.status[A]["public_key"] + "\n" +
                                  self.status[B]["public_key"] + "\n")
        for root, old in ((reg.root, self.folders[A]), (self.source, self.folders[B])):
            (root / ".paired").touch()
            (root / ".scan_destination").write_text(str(old) + "\n")

    def test_retire_only_the_confirmed_old_folder(self):
        with registry.Registry() as reg:
            self.legacy(reg)
            reg.retire_folder(self.folders[A])
        with registry.Registry() as reg:
            self.assertEqual(reg.check_destination(A, self.folders[A]), str(self.folders[A]))
            with self.assertRaises(registry.LegacyFolder):
                reg.check_destination(A, self.folders[B])

    def test_legacy_requires_pinned_host_exact_transfer_key_and_this_mac(self):
        with registry.Registry() as reg:
            self.legacy(reg)
            self.assertEqual(reg.legacy_pins(), [self.hosts[A]])
            before = reg.authorized.read_bytes()
            for status, host in ((self.status[A], self.hosts[B]),
                                 (dict(self.status[A], user_host="other@my-mac.local"), self.hosts[A]),
                                 (dict(self.status[A], public_key=self.hosts[B]), self.hosts[A]),
                                 (dict(self.status[A], pending=True), self.hosts[A])):
                with self.assertRaises(ValueError):
                    reg.begin_migration(status, host, MAC, "Super 8")
            self.assertEqual(reg.authorized.read_bytes(), before)
            self.assertFalse(reg.key(A).exists())
            self.assertFalse(reg.records)
            for folder in self.folders.values():
                with self.assertRaises(ValueError):
                    reg.check_destination(B, folder)
            with reg.legacy_hosts.open("a") as hosts:
                hosts.write(f"@revoked filmkorn-scanner.local {self.hosts[A]}\n")
            self.assertFalse(reg.legacy_matches(self.hosts[A]))

    def test_legacy_uses_scanner_destination_and_preserves_old_files(self):
        with registry.Registry() as reg:
            self.legacy(reg)
            saved = {path: path.read_bytes() for path in
                     (reg.legacy_key, reg.legacy_hosts, self.source / ".scan_destination",
                      reg.root / ".scan_destination", self.source / ".paired", reg.root / ".paired")}
            offline = self.home / "Current scans"
            record = reg.begin_migration(dict(self.status[A], destination=str(offline)), self.hosts[A],
                                         MAC, "Super 8")
            self.assertTrue(record["pending"])
            reg.finish(A)
            self.assertEqual(record["destination"], str(offline))
            self.assertFalse(offline.exists())
            self.assertEqual(reg.key(A).read_bytes(), reg.legacy_key.read_bytes())
            self.assertIn(registry.alias(A), reg.authorized.read_text())
        with registry.Registry() as reg:
            reg.forget(A)
            self.assertEqual(reg.authorized.read_text(), self.status[B]["public_key"] + "\n")
            self.assertEqual({path: path.read_bytes() for path in saved}, saved)
            self.assertEqual(reg.check_destination(B, self.folders[B]), str(self.folders[B]))
