"""Portal lifecycle and NetworkManager fixtures. No network changes or sudo."""
from contextlib import ExitStack
from io import BytesIO, StringIO
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import MagicMock, Mock, patch
import uuid

from test_capture import scanner
from wifi_portal import network, portal


A = "a" * 32
B = "b" * 32
SSID = "Film:Lab"
SECRET = "PRIVATE sample\\pass"
WIRED, OLD, USER, NEW = [str(uuid.UUID(int=i)) for i in range(1, 5)]


class WiFi(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.root = Path(stack.enter_context(tempfile.TemporaryDirectory()))
        stack.enter_context(patch.multiple(network, STATE=self.root / "state", PROFILES=self.root, run=self.run_cmd))
        stack.enter_context(patch.object(network.uuid, "uuid4", return_value=NEW))
        stack.enter_context(patch.object(portal, "RUNTIME", self.root))
        stack.enter_context(patch.object(network.time, "sleep"))
        self.calls = []
        self.profiles = {WIRED: ("ethernet", "eth0", SSID, ""), OLD: ("wifi", "wlan0", "Filmkorn " + OLD, SSID),
                         USER: ("wifi", "wlan0", SSID, SSID)}
        self.connected = OLD
        self.managed = self.link = True
        self.address = False
        self.fail = self.mode = None
        self.overlap = False

    def run_cmd(self, *args, **kwargs):
        self.calls.append(args)
        self.assertNotIn(SECRET, " ".join(args))
        self.assertNotIn("pkill", args)
        self.assertNotIn("systemctl", args)
        self.assertNotIn("flush", args)
        if self.fail == args[:3]:
            self.fail = None
            raise OSError("failure")
        if args[:4] == ("ip", "-j", "-4", "route"):
            return '[{"dst":"192.168.4.0/24"}]' if self.overlap else "[]"
        self.assertNotIn("eth0", args)
        self.assertNotIn(WIRED, args)
        if args[:3] == ("ip", "-j", "addr"):
            addresses = [dict(local=network.ADDRESS, prefixlen=24)] if self.address else []
            return json.dumps([dict(flags=["UP"] if self.link else [], addr_info=addresses)])
        if args[:2] == ("ip", "addr"):
            self.assertEqual(args[3:], (network.PREFIX, "dev", "wlan0"))
            self.address = args[2] == "add"
        elif args[:2] == ("ip", "link"):
            self.link = args[-1] == "up"
        elif args[:3] == ("nmcli", "-w", "10"):
            self.assertEqual(args[3:], ("dev", "disconnect", "wlan0"))
            self.connected = None
        elif args == ("iw", "dev", "wlan0", "info"):
            return "type managed" if self.mode == "station" else "type AP\n\tssid Filmkorn A123"
        elif args[:3] == ("nmcli", "dev", "set"):
            self.managed = args[-1] == "yes"
            if not self.managed:
                self.connected = None
        elif "GENERAL.STATE,GENERAL.CON-UUID" in args:
            self.assertEqual(args[-1], "wlan0")
            if self.connected:
                return f"100 (connected)\n{self.connected}"
            return "30 (disconnected)\n--" if self.managed else "10 (unmanaged)\n--"
        elif "SSID,SIGNAL,SECURITY" in args:
            return r"Film\:Lab:85:WPA2" + "\n" + r"Back\\Slash:42:--" + "\n"
        elif "UUID,TYPE,NAME" in args:
            return "\n".join(f"{key}:{kind}:" + name.replace(":", "\\:")
                             for key, (kind, _, name, _) in self.profiles.items())
        elif args[:3] == ("nmcli", "-e", "no"):
            entry = self.profiles[args[-1]]
            return entry[1] + "\n" + entry[3]
        elif args[:3] == ("nmcli", "connection", "load"):
            profile = Path(args[3])
            self.assertEqual(profile.stat().st_mode & 0o777, 0o600)
            self.assertIn("autoconnect=false", profile.read_text())
            self.assertIn("psk=PRIVATE\\ssample\\\\pass", profile.read_text())
            self.profiles[NEW] = ("wifi", "wlan0", "Filmkorn " + NEW, SSID)
        elif args[:3] == ("nmcli", "connection", "up"):
            self.assertEqual(args[3], "uuid")
            self.assertEqual(args[-2:], ("ifname", "wlan0"))
            identifier = args[4]
            if self.mode == "bad" and identifier == NEW:
                raise subprocess.CalledProcessError(1, args, stderr=SECRET)
            if self.mode != "wrong":
                self.connected = identifier
            if self.mode in ("wrong", "delayed"):
                raise subprocess.TimeoutExpired(args, 35)
        elif args[:3] == ("nmcli", "connection", "modify"):
            self.assertEqual(args[4], self.connected)
        elif args[:3] == ("nmcli", "connection", "delete"):
            self.assertEqual(args[3], "uuid")
            del self.profiles[args[4]]
            network.profile_path(args[4]).unlink(missing_ok=True)
        else:
            self.fail_unknown(args)
        return ""

    def fail_unknown(self, args):
        raise AssertionError(args)

    def test_scan_escape_and_exact_uuid_on_wlan(self):
        first, second = network.scan()
        self.assertEqual(first, dict(ssid=SSID, signal=85, security="WPA2", open=False))
        self.assertEqual(second["ssid"], "Back\\Slash")
        self.assertTrue(second["open"])
        self.mode = "wrong"
        state = network.snapshot(A)
        with self.assertRaises(RuntimeError):
            network.connect(state, SSID, SECRET)
        self.assertNotIn(OLD, [args[-1] for args in self.calls if "delete" in args])
        network.restore(A)
        self.assertEqual(set(self.profiles), {OLD, USER, WIRED})
        self.assertEqual(self.connected, OLD)

    def test_replace_only_owned_profile_after_confirmed_late_success(self):
        self.mode = "delayed"
        state = network.snapshot(A)
        network.start_ap(state)
        network.stop_ap(state)
        network.connect(state, SSID, SECRET)
        network.restore(A)
        self.assertEqual(set(self.profiles), {NEW, USER, WIRED})
        self.assertEqual(self.connected, NEW)
        self.assertFalse(self.address)
        self.assertTrue(self.managed)
        network.forget_all()
        self.assertEqual(set(self.profiles), {USER, WIRED})

    def test_reconnect_checks_ssid_and_ignores_duplicate_names(self):
        state = network.snapshot(A)
        network.connect(state, SSID)
        self.assertEqual(self.connected, OLD)
        self.profiles[OLD] = ("wifi", "wlan0", "Filmkorn " + OLD, "Other")
        network.connect(state, SSID)
        self.assertEqual(self.connected, USER)
        self.profiles[NEW] = self.profiles[USER]
        with self.assertRaises(RuntimeError):
            network.connect(state, SSID)

    def test_bad_password_and_failed_setup_commands_restore_profile(self):
        for failure in (("nmcli", "dev", "set"), ("ip", "link", "set"), ("ip", "addr", "add"),
                        ("nmcli", "connection", "load"), ("nmcli", "connection", "modify"), None):
            with self.subTest(failure=failure):
                self.mode = "bad" if failure is None else None
                state = network.snapshot(A)
                self.fail = failure
                with self.assertRaises((OSError, RuntimeError)):
                    network.start_ap(state)
                    network.stop_ap(state)
                    network.connect(state, SSID, SECRET)
                network.restore(B)
                self.assertTrue(network.STATE.exists())
                network.restore(A)
                self.assertEqual(self.connected, OLD)
                self.assertFalse(self.address)
                self.assertTrue(self.managed)
                self.assertEqual(set(self.profiles), {OLD, USER, WIRED})
                self.assertFalse(network.profile_path(NEW).exists())

    def test_cancel_restores_unmanaged_link_and_preserves_ethernet(self):
        self.managed = self.link = False
        self.connected = None
        state = network.snapshot(A)
        network.start_ap(state)
        self.assertTrue(self.address)
        network.restore(A)
        self.assertFalse(self.address or self.link or self.managed)
        self.overlap = True
        with self.assertRaises(RuntimeError):
            network.start_ap(network.snapshot(B))
        network.restore(B)
        self.assertFalse(self.address or self.link or self.managed)

    def test_supervisor_waits_for_stop_on_cancel_and_timeout(self):
        for eof in (True, False):
            with self.subTest(eof=eof):
                child = Mock()
                child.poll.side_effect = [None, None, 1, 1]
                with patch.object(portal.sys, "stdin", StringIO('{"password":"fixture"}\n')), \
                        patch.object(portal.subprocess, "Popen", return_value=child), \
                        patch.object(portal.subprocess, "run") as run, \
                        patch.object(portal.select, "select", return_value=([1] if eof else [], [], [])), \
                        patch.object(portal.time, "monotonic", side_effect=[1, 312]):
                    self.assertFalse(portal.supervise(A))
                self.assertEqual(run.call_args.args[0], ["systemctl", "stop", f"filmkorn-wifi@{A}.service"])
                child.wait.assert_called_once()
                self.assertFalse((self.root / A).exists())

    def test_daemon_start_failure_reaps_only_owned_process(self):
        state = network.snapshot(A)
        child = Mock()
        child.poll.return_value = None
        with patch.object(portal.subprocess, "Popen", side_effect=[child, OSError()]) as launch:
            with self.assertRaises(OSError):
                portal.configure(state, "Filmkorn A123", "A"*12)
        child.terminate.assert_called_once()
        child.wait.assert_called_once()
        self.assertNotIn("A"*12, str(launch.call_args_list))
        portal.restore(A)
        self.assertEqual(self.connected, OLD)
        self.assertFalse(self.address)
        self.assertEqual(list(self.root.iterdir()), [])

    def test_running_hostapd_in_station_mode_is_not_a_ready_network(self):
        state = network.snapshot(A)
        self.mode = "station"
        with patch.object(portal.subprocess, "Popen") as launch:
            launch.return_value.poll.return_value = None
            with self.assertRaisesRegex(SystemExit, "access point mode"):
                portal.configure(state, "Filmkorn A123", "A"*12)
            launch.assert_called_once()
            launch.return_value.terminate.assert_called_once()
            self.assertFalse((self.root / (A + ".ready")).exists())
        self.assertLess(self.calls.index(("nmcli", "-w", "10", "dev", "disconnect", "wlan0")),
                        self.calls.index(("nmcli", "dev", "set", "wlan0", "managed", "no")))
        portal.restore(A)
        self.assertTrue(self.managed)
        self.assertEqual(self.connected, OLD)
        self.assertFalse(self.address)

    def test_wrong_setup_network_is_not_ready(self):
        self.assertFalse(network.ap_ready("Filmkorn E321"))
        self.assertTrue(network.ap_ready("Filmkorn A123"))

    def test_setup_dns_handles_all_record_types_locally(self):
        state = network.snapshot(A)
        with patch.object(portal.subprocess, "Popen") as launch, \
                patch.object(portal, "Portal", side_effect=OSError()):
            launch.return_value.poll.return_value = None
            with self.assertRaises(OSError):
                portal.configure(state, "Filmkorn A123", "A"*12)
        command = launch.call_args.args[0]
        self.assertEqual(command[0], "dnsmasq")
        for option in ("--no-resolv", "--no-hosts", "--local=/#/", "--address=/#/" + portal.ADDRESS):
            self.assertIn(option, command)
        portal.restore(A)


class Onboarding(unittest.TestCase):
    def test_portal_defers_idle_connections_on_the_setup_interface(self):
        server = portal.Portal.__new__(portal.Portal)
        server.socket = Mock()
        # The offline suite also runs on macOS, which lacks these Linux options.
        with patch.object(portal, "socket") as sock, patch.object(portal.HTTPServer, "server_bind"):
            server.server_bind()
            server.socket.setsockopt.assert_any_call(sock.SOL_SOCKET, sock.SO_BINDTODEVICE, b"wlan0\0")
            server.socket.setsockopt.assert_any_call(sock.IPPROTO_TCP, sock.TCP_DEFER_ACCEPT, 10)

    def test_session_proof_expiry_open_network_and_duplicate_requests(self):
        setup = portal.Setup([dict(ssid=SSID, open=False), dict(ssid="Open", open=True)])
        chosen = dict(ssid=SSID, password=SECRET)
        self.assertFalse(setup.choose("expired", chosen))
        self.assertFalse(setup.choose(setup.token, dict(ssid="Open", password=SECRET)))
        self.assertTrue(setup.choose(setup.token, chosen))
        self.assertFalse(setup.choose(setup.token, chosen))
        setup = portal.Setup([dict(ssid=SSID, open=False)])
        setup.deadline = 0
        self.assertFalse(setup.choose(setup.token, chosen))

    def test_http_submission_requires_local_origin_and_session(self):
        setup = portal.Setup([dict(ssid=SSID, open=False)])
        class Request:
            def __init__(self, token, origin):
                body = json.dumps(dict(ssid=SSID, password=SECRET)).encode()
                self.input = (f"POST /connect HTTP/1.0\r\nHost: {portal.ADDRESS}\r\nOrigin: {origin}\r\n"
                              f"X-Filmkorn-Session: {token}\r\nContent-Type: application/json\r\n"
                              f"Content-Length: {len(body)}\r\n\r\n").encode() + body
                self.output = b""

            def settimeout(self, seconds):
                pass

            def makefile(self, *args):
                return BytesIO(self.input)

            def sendall(self, data):
                self.output += bytes(data)

        for token, origin, status in (("", portal.ORIGIN, 400), (setup.token, "http://example.local", 400),
                                      (setup.token, portal.ORIGIN, 200), (setup.token, portal.ORIGIN, 400)):
            request = Request(token, origin)
            portal.Handler(request, ("192.168.4.11", 100), Mock(setup=setup))
            self.assertIn(f"HTTP/1.0 {status}".encode(), request.output)
            self.assertNotIn(SECRET.encode(), request.output)

    def test_single_process_private_setup_and_late_exit_after_back(self):
        first, second = MagicMock(), MagicMock()
        for process in (first, second):
            process.stdin = StringIO()
            process.stdout = StringIO(json.dumps(SSID))
            process.poll.return_value = None
        with patch.multiple(scanner, create=True, state=scanner.State(),
                            wifi_mode=True, wifi_selected=0, menu_mode=True, pairing_mode=False,
                            wifi_portal_process=None, wifi_pending_setup=None, wifi_result_until=None, wifi_result_success=False,
                            _show_menu_screen=Mock(), _save_wifi_network=Mock(), _set_private_overlay=Mock(),
                            display=Mock(), overlay_cache={}, pending_overlay=None, current_screen="wifi"), \
                patch.object(scanner.overlays, "update") as update, \
                patch.object(scanner, "wifi_setup_overlay") as qr, \
                patch.object(scanner.select, "select", return_value=([first.stdout], [], [])), \
                patch.object(scanner.subprocess, "Popen", side_effect=[first, second]) as launch:
            scanner._wifi_confirm()
            scanner._wifi_confirm()
            self.assertEqual(launch.call_count, 1)
            setup = json.loads(first.stdin.getvalue())
            self.assertIn("wpa=2", portal.hostapd(**setup))
            self.assertNotIn(setup["password"], str(launch.call_args))
            self.assertRegex(setup["name"], r"^Filmkorn [A-F0-9]{4}$")
            self.assertEqual(len(setup["password"]), 12)
            self.assertNotIn(setup["password"], update.call_args.args[0])
            qr.assert_not_called()
            first.stdout = StringIO("READY\n")
            scanner._poll_access(9)
            qr.assert_called_once_with(setup["name"], setup["password"], scanner._, size=scanner.preview_size)
            scanner._set_private_overlay.assert_called_with(qr.return_value, None)
            self.assertIsNone(scanner.wifi_pending_setup)
            self.assertIsNone(scanner.pending_overlay)
            self.assertEqual(scanner.overlay_cache, {})
            scanner.display.screen.assert_not_called()
            scanner._wifi_cancel()
            self.assertTrue(first.stdin.closed)
            scanner.wifi_mode = True
            first.poll.return_value = first.returncode = 0
            scanner._poll_access(10)
            scanner._save_wifi_network.assert_not_called()
            scanner._wifi_confirm()
            replacement = json.loads(second.stdin.getvalue())
            self.assertNotEqual(setup["name"], replacement["name"])
            self.assertNotEqual(setup["password"], replacement["password"])
            second.poll.return_value = second.returncode = 0
            scanner._poll_access(12)
            scanner._save_wifi_network.assert_called_once_with(SSID)
            scanner._poll_access(14)
            self.assertFalse(scanner.wifi_mode)
