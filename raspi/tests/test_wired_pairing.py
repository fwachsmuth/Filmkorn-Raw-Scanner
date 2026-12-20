"""Exercise the Mac pairing helper with recorded Bonjour and interface layouts."""

from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "host-computer/helper"))
import wired_scanner as mac
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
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

    def test_internet_sharing_with_wifi_and_duplicate_adapter_answer(self):
        port, address = mac.select_endpoint(WIFI + BRIDGE + ADAPTER)
        self.assertEqual((port, str(address)), ("bridge102", "192.168.2.3"))

    def test_direct_ethernet(self):
        self.routes["192.168.2.3"] = "en8"
        self.assertEqual(mac.select_endpoint(ADAPTER)[0], "en8")

    def test_no_fallback_to_wireless_or_stale_answers(self):
        for records in ("", WIFI, ADAPTER, BRIDGE + BRIDGE.replace("Add", "Rmv")):
            with self.assertRaises(SystemExit):
                mac.select_endpoint(records)
        self.interfaces["bridge102"] += "\nmember: en0 flags=3"
        with self.assertRaises(SystemExit):
            mac.select_endpoint(BRIDGE)

    def test_reject_two_wired_scanners(self):
        self.routes["192.168.2.4"] = "bridge102"
        with self.assertRaises(SystemExit):
            mac.select_endpoint(BRIDGE + BRIDGE.replace("192.168.2.3", "192.168.2.4"))


class Installer(unittest.TestCase):
    def test_pairing_app_contains_wired_helper(self):
        with tempfile.TemporaryDirectory() as drive:
            resources = dict(usb._resources(usb.ROOT, Path(drive), paired=False))
            self.assertEqual(resources[Path(mac.__file__)],
                             usb.MAC / usb.PAIR / "Contents/Resources/install/helper/wired_scanner.py")
