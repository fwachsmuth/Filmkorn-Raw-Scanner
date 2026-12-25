"""Simulate temporary access, boot recovery and diagnostics without a Pi."""
from contextlib import ExitStack
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import MagicMock, Mock, patch
from zipfile import ZipFile

from test_capture import ROOT, scanner

HELPERS = ROOT / "raspi/scanner-helpers"
sys.path[:0] = [str(HELPERS), str(ROOT / "host-computer/helper")]
import filmkorn_otp as otp
import temporary_ssh
import scanner_connection as mac
import wired_scanner

A, B = "a" * 32, "b" * 32
SECRET = "670213"
PASSWORD = "0000" + SECRET


class Access(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.root = Path(stack.enter_context(tempfile.TemporaryDirectory()))
        stack.enter_context(patch.multiple(otp, RUN=self.root, SESSION=self.root / "current",
                                          OLD_MARKER=self.root / "deadline", OLD_CONFIG=self.root / "conf"))
        self.commands = []
        self.fail = None
        self.active = False
        stack.enter_context(patch.object(otp, "run", self.run_command))

    def run_command(self, *args, data=None):
        self.commands.append(args)
        self.assertNotIn(SECRET, " ".join(args))
        if args[0] == "systemd-run":
            if "listen-ssh" in args:
                self.assertIn(f"--property=RuntimeDirectory=filmkorn-ssh-{A}", args)
            else:
                self.assertIn("--property=RuntimeMaxSec=120s", args)
            self.assertIn("--property=BindsTo=filmkorn-scanner.service", args)
            path = Path(next(a.split("=", 2)[2] for a in args if a.startswith("--setenv=FILMKORN_SHADOW")))
            self.assertIn(f"--property=BindReadOnlyPaths={path}:/etc/shadow", args)
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
            self.assertEqual(path.read_text().split(":")[1], "$6$test")
            self.active = True
        if self.fail == args[:2]:
            raise OSError("failure")
        if args[0] == "openssl":
            self.assertIn(data, (SECRET + "\n", PASSWORD + "\n"))
            return "$6$test"
        if args[:2] == ("systemctl", "show"):
            return "active" if self.active else "inactive"
        if args[:2] == ("systemctl", "stop"):
            self.active = False
        return "pi L"

    def test_partial_activation_and_stale_cancel(self):
        for failure in (("openssl", "passwd"), ("systemd-run", "--quiet")):
            self.fail = failure
            with self.assertRaises(OSError):
                otp.activate(A, SECRET)
            self.assertFalse(self.active or otp.SESSION.exists())
        self.fail = None
        otp.activate(A, SECRET)
        self.assertEqual(list(self.root.iterdir()), [otp.SESSION])
        otp.activate(B, SECRET)
        otp.revoke(A)
        self.assertTrue(self.active)
        self.fail = ("systemctl", "stop")
        with self.assertRaises(OSError):
            otp.revoke(B)
        self.assertEqual(otp.SESSION.read_text(), B)
        self.fail = None
        otp.revoke(B)
        self.assertFalse(self.active or otp.SESSION.exists())

    def test_interactive_and_pairing_credentials_are_separate(self):
        target = ("eth0", "192.0.2.5")
        for code, endpoint in ((SECRET, target), (PASSWORD, None), (PASSWORD, ("eth0", "0.0.0.0")),
                               (PASSWORD, ("lo", "127.0.0.1")), (PASSWORD, ("wlan0", "invalid"))):
            with self.assertRaises(ValueError):
                otp.activate(A, code, endpoint)
        self.assertFalse(self.commands)
        otp.activate(A, PASSWORD, target)
        self.assertEqual(self.commands[-1][-5:], (otp.HELPER, "listen-ssh", A, *target))
        otp.revoke(B)
        self.assertTrue(self.active)
        otp.revoke(A)
        self.assertFalse(self.active)

    def test_dismiss_uses_live_login_state_and_releases_the_pairing_slot(self):
        otp.activate(A, PASSWORD, ("eth0", "192.0.2.5"))
        marker = otp.login_marker(A)
        marker.parent.mkdir()
        marker.write_text("1")
        self.commands.clear()
        otp.main("dismiss-ssh", A)
        self.assertTrue(self.active)
        self.assertFalse(otp.SESSION.exists())
        self.assertFalse(self.commands)
        otp.activate(B, SECRET)
        otp.main("dismiss-ssh", A)
        self.assertEqual(otp.SESSION.read_text(), B)
        self.assertNotIn(("systemctl", "stop", otp.unit(A)), self.commands)
        otp.revoke(B)
        self.assertIn(("systemctl", "stop", otp.unit(B)), self.commands)

    def test_dismiss_cancels_an_unused_or_incomplete_ssh_login(self):
        marker = otp.login_marker(A)
        marker.parent.mkdir()
        for waiting in (False, True):
            otp.activate(A, PASSWORD, ("eth0", "192.0.2.5"))
            if waiting:
                marker.touch()
            otp.main("dismiss-ssh", A)
            self.assertFalse(self.active or otp.SESSION.exists())

    def test_ssh_accepts_only_one_client_and_counts_handshake_time(self):
        marker = self.root / "connected"
        for signed_in in (False, True):
            marker.write_text("1" if signed_in else "")
            server = MagicMock()
            server.accept.return_value = (MagicMock(), None)
            with patch.object(otp.time, "monotonic", side_effect=[100, 219]), \
                    patch.object(otp.subprocess, "Popen") as start:
                child = start.return_value.__enter__.return_value
                child.wait.side_effect = [subprocess.TimeoutExpired("sshd", 1), 0]
                otp.serve_shell(server, ["sshd"], marker)
                self.assertEqual(start.call_args.args[0], ["sshd", "-i"])
                server.settimeout.assert_called_once_with(120)
                server.accept.assert_called_once()
                server.close.assert_called_once()
                child.wait.assert_any_call(timeout=1)
                self.assertEqual(child.kill.called, not signed_in)
        server = MagicMock()
        server.accept.side_effect = TimeoutError()
        with patch.object(otp.subprocess, "Popen") as start:
            otp.serve_shell(server, ["sshd"], marker)
            start.assert_not_called()

    def test_ssh_shell_refuses_root(self):
        with patch.object(otp.pwd, "getpwnam", return_value=Mock(pw_uid=1000)), \
                patch.object(otp.os, "getuid", return_value=1000), \
                patch.object(otp.os, "geteuid", return_value=0), patch.object(otp.os, "execl") as launch:
            with self.assertRaises(RuntimeError):
                otp.shell(A)
            launch.assert_not_called()

    def test_ssh_screen_address_lifetime_and_failed_stop(self):
        def link(device, ip, up=True):
            return dict(ifname=device, flags=["LOWER_UP"] if up else [],
                        addr_info=[dict(scope="global", local=ip)])

        wifi = link("wlan0", "192.0.2.4")
        wired = link("eth0", "169.254.1.2")
        wired["addr_info"][0]["scope"] = "link"
        with patch.object(scanner.manage, "_run") as run:
            run.return_value = json.dumps([wifi, wired])
            self.assertEqual(temporary_ssh.endpoint(), ("eth0", "169.254.1.2"))
            run.return_value = json.dumps([link("eth0", "192.0.2.5", False), wifi])
            self.assertEqual(temporary_ssh.endpoint(), ("wlan0", "192.0.2.4"))
            run.return_value = json.dumps([link("docker0", "192.0.2.6")])
            access = temporary_ssh.Access()
            self.assertIsNone(access.start())
            self.assertIsNone(access.session)
            self.assertEqual(access.error, "ssh.offline")

        replies = [json.dumps([wifi]), "256 SHA256:test pi", "2225", OSError(), ""]
        with patch.object(scanner.manage, "_run", side_effect=replies) as run, \
                patch.object(temporary_ssh.socket, "gethostname", return_value="workbench"), \
                patch.object(temporary_ssh.secrets, "randbelow", return_value=int(PASSWORD)), \
                patch.object(temporary_ssh.time, "monotonic", side_effect=[15, 161]):
            access = temporary_ssh.Access()
            self.assertEqual(access.start(), PASSWORD)
            self.assertNotIn(PASSWORD, str(vars(access)))
            self.assertEqual(access.hostname, "workbench")
            self.assertEqual(access.command, "ssh -p 2225 pi@192.0.2.4")
            self.assertEqual(access.fingerprint, "SHA256:test")
            session = access.session
            run.assert_called_with("sudo", "-n", otp.HELPER, "ssh", session, "wlan0", "192.0.2.4",
                                   input=PASSWORD + "\n")
            self.assertEqual(access.marker, Path("/run") / otp.login_marker(session).relative_to(self.root))
            access.marker = otp.login_marker(session)
            access.marker.parent.mkdir()
            access.marker.touch()
            self.assertIsNone(access.poll(134))
            self.assertEqual(access.poll(135), "close")
            access.marker.write_text("1")
            self.assertEqual(access.poll(134), "redraw")
            self.assertIsNone(access.poll(160))
            access.marker.unlink()
            self.assertEqual(access.poll(161), "close")
            self.assertFalse(access.close())
            self.assertIsNone(access.poll(162))
            self.assertEqual(access.poll(163), "close")
            self.assertTrue(access.close())
            run.assert_called_with("sudo", "-n", otp.HELPER, "dismiss-ssh", session)

    def test_legacy_recovery_keeps_retry_marker_on_any_failure(self):
        for failure in (("passwd", "-l"), ("passwd", "-S"), ("/usr/sbin/sshd", "-t"),
                        ("systemctl", "reload")):
            otp.OLD_CONFIG.touch()
            self.fail = failure
            with self.assertRaises(OSError):
                otp.retire_legacy()
            self.assertTrue(otp.OLD_MARKER.exists())
        self.commands.clear()
        otp.OLD_MARKER.write_text("99999999999")
        otp.retire_legacy(boot=True)
        self.assertFalse(otp.OLD_MARKER.exists() or otp.OLD_CONFIG.exists())
        self.assertEqual(self.commands, [("passwd", "-l", "pi"), ("passwd", "-S", "pi")])

    @unittest.skipUnless(Path("/usr/sbin/sshd").is_file(), "OpenSSH server unavailable")
    def test_effective_temporary_sshd_configuration(self):
        host = self.root / "host"
        subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", host], check=True)
        with patch.object(otp, "HOST_KEY", str(host)):
            config = subprocess.check_output([*otp.sshd(A), "-T"], text=True).lower().splitlines()
            ssh = subprocess.check_output([*otp.sshd(A, shell=True), "-T"], text=True).lower().splitlines()
        for option in ("permittty yes", "disableforwarding yes", "permitrootlogin no", "allowusers pi",
                       "authenticationmethods password", "pubkeyauthentication no", "maxauthtries 3",
                       f"forcecommand {otp.HELPER} shell {A}"):
            self.assertIn(option, ssh)
        for option in ("usepam no", "permittty no", "disableforwarding yes", "allowusers pi",
                       "authenticationmethods password", "permituserrc no", "pubkeyauthentication no",
                       f"forcecommand filmkorn_otp_session={A} {otp.PREPARE.lower()}"):
            self.assertIn(option, config)

    def test_port_only_changes_in_eth_proxy(self):
        name = mac.alias(A[:16])
        endpoint = wired_scanner.Endpoint(A[:16], name, "192.0.2.3", "bridge101")
        with patch.object(mac, "_read_code", return_value=SECRET), \
                patch.object(mac, "_verify_scanner") as verify, \
                patch.object(mac.subprocess, "run", return_value=Mock(returncode=0, stdout="")) as run:
            for identity, port in ((None, 2222), ("key", 22)):
                mac._remote(endpoint, mac.COMMAND + " prepare", "pin", identity)
                args = run.call_args.args[0]
                self.assertIn("HostKeyAlias=" + name, args)
                self.assertIn(endpoint.ssh_proxy(port), args)
                self.assertIn('UserKnownHostsFile="pin"', args)
                self.assertIn("StrictHostKeyChecking=yes", args)
                self.assertTrue(run.call_args.kwargs["capture_output"])
                self.assertNotIn(SECRET, str(run.call_args))
            verify.assert_called_once_with(endpoint, "pin", SECRET)

    def test_main_loop_owns_expiry_and_back(self):
        with patch.multiple(scanner, create=True, state=scanner.State(),
                            pairing_mode=False, pairing_session=None, pairing_deadline=None,
                            menu_mode=True, _show_menu_screen=Mock(), _show_access_screen=Mock()), \
                patch.object(scanner.scanner_identity, "scanner_id", return_value=A[:16]), \
                patch.object(scanner.manage, "display_name", return_value="Super 8"), \
                patch.object(scanner, "_start_pairing_check") as check, \
                patch.object(scanner, "_set_private_overlay"), \
                patch.object(scanner.overlays, "pairing"), \
                patch.object(scanner.subprocess, "run") as run, patch.object(scanner.threading, "Timer") as timer, \
                patch.object(scanner.secrets, "randbelow", return_value=int(SECRET)), \
                patch.object(scanner.time, "monotonic", return_value=5) as now, \
                patch.object(scanner.manage, "_revoke_otp") as revoke:
            scanner._enter_pairing_mode()
            self.assertNotIn(SECRET, run.call_args.args[0])
            self.assertEqual(run.call_args.kwargs["input"], SECRET + "\n")
            first = scanner.pairing_session
            scanner._cancel_pairing_mode()
            check.return_value.close.assert_called_once()
            revoke.assert_called_with(first)
            now.return_value = 10
            scanner._enter_pairing_mode()
            second = scanner.pairing_session
            self.assertNotEqual(first, second)
            scanner._poll_access(125)
            self.assertTrue(scanner.pairing_mode)
            scanner._poll_access(130)
            self.assertFalse(scanner.pairing_mode)
            revoke.assert_called_with(second)
            self.assertEqual(scanner._show_menu_screen.call_count, 2)
            timer.assert_not_called()

    def test_failed_identity_listener_revokes_login_and_hides_code(self):
        screen = Mock()
        with patch.multiple(scanner, pairing_mode=False, pairing_session=None, pairing_deadline=None,
                            pairing_display=None, _enable_pairing_password=Mock(return_value=True),
                            _start_pairing_check=Mock(side_effect=OSError("port unavailable")),
                            _show_access_screen=screen), \
                patch.object(scanner.scanner_identity, "scanner_id", return_value=A[:16]), \
                patch.object(scanner.manage, "display_name", return_value="Super 8"), \
                patch.object(scanner.manage, "_revoke_otp") as revoke, \
                patch.object(scanner.overlays, "pairing") as page, self.assertLogs(level="ERROR"):
            scanner._enter_pairing_mode()
            revoke.assert_called_once_with(scanner._enable_pairing_password.call_args.args[1])
            self.assertIsNone(scanner.pairing_session)
            page.assert_not_called()
            screen.assert_called_once()

    def test_forced_shutdown_keeps_exception_status(self):
        code = """
from test_capture import scanner
import time, sys
try:
    if int(sys.argv[1]):
        raise RuntimeError('fixture')
finally:
    scanner._start_shutdown_timer(0.01)
    time.sleep(2)
"""
        for status in (0, 1):
            process = subprocess.run([sys.executable, "-B", "-c", code, str(status)], cwd=ROOT / "raspi/tests",
                                     capture_output=True, timeout=8)
            self.assertIn(b"Shutdown timed out", process.stderr)
            self.assertEqual(process.returncode, status)

    @unittest.skipUnless(shutil.which("zip"), "zip unavailable")
    def test_archive_omits_raw_journal_status_and_network_credentials(self):
        script = (HELPERS / "export-logs.sh").read_text().replace("/mnt/ramdisk", str(self.root))
        sentinel = "PRIVATE-" + SECRET
        for program in ("systemctl", "journalctl", "nmcli", "free", "df", "lsblk", "chown", "git"):
            stub = self.root / program
            body = "exit 0"
            if program in ("systemctl", "journalctl", "nmcli"):
                body = f"echo 'sudo nmcli wifi-sec.psk {sentinel}'"
            stub.write_text("#!/bin/sh\n" + body + "\n")
            stub.chmod(0o755)
        output = subprocess.check_output(["bash", "-c", script], cwd=self.root, text=True,
                                         env=dict(os.environ, PATH=f"{self.root}:{os.environ['PATH']}"))
        report = Path(output.strip())
        self.assertRegex(report.name, r"^scan-log-\d{8}-\d{4}\.zip$")
        with ZipFile(report) as archive:
            self.assertIn(b"WiFi 1", archive.read("services.txt"))
            for entry in archive.namelist():
                self.assertNotIn(sentinel.encode(), archive.read(entry))
