"""Exercise the Mac pairing helper with recorded Bonjour and interface layouts."""

import os
from pathlib import Path
import subprocess
from xml.etree import ElementTree
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "host-computer/helper"))
import wired_scanner as mac
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import scanner_identity as identity
import usb_resources as usb


WIFI = "0:00 Add 2 15 filmkorn-scanner.local. 192.168.178.104 120\n"
BRIDGE = "0:00 Add 2 32 filmkorn-scanner.local. 192.168.2.3 120\n"
ADAPTER = "0:00 Add 2 33 filmkorn-scanner.local. 192.168.2.3 120\n"


class Pairing(unittest.TestCase):
    def setUp(self):
        self.routes = {"192.168.2.3": "bridge102", "192.168.178.104": "en0"}
        self.interfaces = {"bridge102": "member: en8 flags=3", "en8": "media: autoselect (1000baseT)",
                           "en0": "media: autoselect"}
        names = {15: "en0", 32: "bridge102", 33: "en8"}
        for mock in (patch.object(mac.socket, "if_indextoname", side_effect=names.__getitem__),
                     patch.object(mac.subprocess, "check_output", side_effect=self.lookup)):
            mock.start()
            self.addCleanup(mock.stop)

    def lookup(self, args, **kwargs):
        if args[0] == "/sbin/route":
            return "interface: " + self.routes[args[-1]]
        self.assertEqual(args[0], "/sbin/ifconfig")
        return "status: active\n" + self.interfaces[args[-1]]

    def discover(self, records="", **services):
        def lookup(op, *args):
            if op == "-B":
                return "".join(info[0] for info in services.values())
            if op == "-L":
                return services[args[0][-16:]][1]
            if args[1] == mac.NAME:
                return records
            return services[args[1].split(".")[0][-16:]][2]
        with patch.object(mac, "_lookup", side_effect=lookup):
            return mac.discover()

    def service(self, serial, addresses=BRIDGE, available=1, index=32):
        name = f"filmkorn-scanner-{serial}"
        return [f"0:00 Add 2 {index} local. _filmkorn._tcp. {name}\n",
                f"0:00 {name}._filmkorn._tcp.local. can be reached at {name}.local.:22 (interface {index})\n"
                f" id={serial} version=v1.3.0 available={available}\n",
                addresses.replace(mac.NAME, name + ".local")]

    def test_internet_sharing_with_wifi_and_duplicate_adapter_answer(self):
        self.assertEqual(self.discover(WIFI + BRIDGE + ADAPTER),
                         [mac.Endpoint("", mac.NAME, "192.168.2.3", "bridge102")])

    def test_direct_ethernet(self):
        self.routes["192.168.2.3"] = "en8"
        self.assertEqual(self.discover(ADAPTER)[0].port, "en8")

    def test_no_fallback_to_wireless_or_stale_answers(self):
        for records in ("", WIFI, ADAPTER, BRIDGE + BRIDGE.replace("Add", "Rmv")):
            self.assertEqual(self.discover(records), [])
        self.interfaces["bridge102"] += "\nmember: en0 flags=3"
        self.assertEqual(self.discover(BRIDGE), [])

    def test_reject_two_legacy_scanners(self):
        self.routes["192.168.2.4"] = "bridge102"
        self.assertEqual(self.discover(BRIDGE + BRIDGE.replace("192.168.2.3", "192.168.2.4")), [])

    def test_bridge_routes_a_service_resolved_on_its_physical_member(self):
        serial = "1000000012345678"
        service = self.service(serial, BRIDGE + ADAPTER, index=33)
        service[0] += self.service(serial)[0]
        self.assertEqual(self.discover(**{serial: service})[0].port, "bridge102")
        self.interfaces["bridge102"] = "member: en9 flags=3"
        self.interfaces["en9"] = "media: autoselect (2500Base-T)"
        self.assertEqual(self.discover(**{serial: service}), [])

    def test_multiple_scanners_with_same_short_id(self):
        first, second = "1122334455abcdef", "5566778899abcdef"
        self.routes["192.168.2.4"] = "bridge102"
        endpoints = self.discover(**{
            second: self.service(second, BRIDGE.replace("192.168.2.3", "192.168.2.4"), available=0),
            first: self.service(first, BRIDGE + ADAPTER + WIFI),
        })
        self.assertEqual(endpoints, [
            mac.Endpoint(first, f"filmkorn-scanner-{first}.local", "192.168.2.3", "bridge102", "v1.3.0", True),
            mac.Endpoint(second, f"filmkorn-scanner-{second}.local", "192.168.2.4", "bridge102", "v1.3.0", False),
        ])
        self.assertEqual(endpoints[0].proxy, "ProxyCommand=/usr/bin/nc -4 -b bridge102 -G 5 192.168.2.3 22")

    def test_reject_mixed_interfaces_stale_or_conflicting_identities(self):
        serial, other = "1122334455abcdef", "0123456789abcdef"
        browse, details, addresses = self.service(serial)
        for record in (
                (browse, details.replace("interface 32", "interface 15"), addresses),
                (browse.replace("32 ", "15 "), details, addresses),
                (browse, details.replace("id=" + serial, "id=" + other), addresses),
                (browse + browse.replace("Add", "Rmv"), details, addresses),
                self.service(serial, WIFI, index=15),
                self.service(serial, ADAPTER, index=33)):
            self.assertEqual(self.discover(**{serial: record}), [])
        self.assertEqual(self.discover(**{serial: self.service(serial), other: self.service(other)}), [])
        self.routes["192.168.2.3"] = "bridge102\nflags: GATEWAY"
        self.assertEqual(self.discover(**{serial: self.service(serial)}), [])


class Identity(unittest.TestCase):
    def test_serial(self):
        with patch.object(Path, "read_text", return_value="0000000000aBcdEF\0"):
            self.assertEqual(identity.scanner_id(), "0000000000abcdef")
            self.assertEqual(identity.short_id(), "ABCDEF")
        for value in ("0000000000000000", "abcdef", "00000000/abCde01"):
            with patch.object(Path, "read_text", return_value=value), self.assertRaises(ValueError):
                identity.scanner_id()

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.app = app = Path(temp.name)
        self.conf = app / "avahi-daemon.conf"
        self.conf.write_text("[server]\n#host-name=foo\n[publish]\n")
        self.service = app / "services/filmkorn.service"
        self.script = app / "pairing/wired-discovery.sh"
        self.script.parent.mkdir()
        source = Path(identity.__file__).parent / "pairing/wired-discovery.sh"
        self.script.write_text(source.read_text().replace("/etc/avahi/", str(app) + "/"))
        (app / "scanner_identity.py").write_text("print('0000000000abcdef')")
        for name, cmd in (("git", "echo v1.3.0"), ("sudo", 'test -f owner && echo 0 || echo 1'), ("systemctl", 'echo "$@" >> calls; test ! -f fail')):
            (app / name).write_text("#!/bin/sh\n" + cmd + "\n")
            (app / name).chmod(0o755)

    def publish(self, check=True):
        return subprocess.run(["bash", self.script], cwd=self.app, check=check,
                              env=dict(os.environ, PATH=f"{self.app}:{os.environ['PATH']}"))

    def test_announce_and_refresh_pairing_without_restart(self):
        self.publish()
        hostname = "filmkorn-scanner-0000000000abcdef"
        self.assertIn(f"host-name={hostname}\nallow-interfaces=eth0\n", self.conf.read_text())
        xml = ElementTree.parse(self.service)
        self.assertEqual(xml.findtext("name"), hostname)
        self.assertEqual(xml.findtext("service/type"), "_filmkorn._tcp")
        self.assertEqual(xml.findtext("service/port"), "22")
        self.assertEqual([e.text for e in xml.findall("service/txt-record")],
                         ["id=0000000000abcdef", "version=v1.3.0", "available=1"])
        (self.app / "owner").touch()
        self.publish()
        self.assertIn("available=0", self.service.read_text())
        self.assertEqual((self.app / "calls").read_text(), "try-restart avahi-daemon.service\n")

    def test_restore_on_failure_and_preserve_custom_interfaces(self):
        original = self.conf.read_text()
        (self.app / "fail").touch()
        self.assertNotEqual(self.publish(check=False).returncode, 0)
        self.assertEqual(self.conf.read_text(), original)
        self.assertFalse(self.service.exists())
        (self.app / "fail").unlink()
        self.publish()
        self.assertTrue(self.service.exists())
        custom = "[server]\nallow-interfaces=eth0,wlan0\n"
        self.conf.write_text(custom)
        self.publish()
        self.assertEqual(self.conf.read_text(), custom)
        self.assertFalse(self.service.exists())


class Installer(unittest.TestCase):
    def test_pairing_app_contains_wired_helper(self):
        with tempfile.TemporaryDirectory() as drive:
            resources = dict(usb._resources(usb.ROOT, Path(drive), paired=False))
            for entry in ("terminal_input.py", "pairing_code.py", "vendor/six-1.17.0-py2.py3-none-any.whl",
                          "vendor/srp-1.0.22-py3-none-any.whl"):
                source = Path(mac.__file__).parent / entry
                self.assertTrue(source.is_file())
                self.assertEqual(resources[source], usb.MAC / usb.PAIR / "Contents/Resources/install/helper" / entry)
            self.assertEqual(resources[Path(mac.__file__)],
                             usb.MAC / usb.PAIR / "Contents/Resources/install/helper/wired_scanner.py")
