"""Verify the SSH transport without touching the network or a paired host."""

import json
from pathlib import Path
import subprocess
import sys
import unittest
from unittest.mock import MagicMock, call, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import ethernet
import ethernet_recovery as recovery


class Lease(unittest.TestCase):
    def test_only_a_connected_port_without_a_global_ipv4_address_needs_dhcp(self):
        link = dict(flags=["UP"], addr_info=[dict(family="inet6", scope="global")])
        with patch.object(recovery, "_output", side_effect=lambda *args: json.dumps([link])) as run:
            self.assertEqual(recovery.link_issue(), "ethernet-down")
            run.assert_called_once_with("ip", "-j", "addr", "show", "dev", "eth0")
            link["flags"].append("LOWER_UP")
            self.assertEqual(recovery.link_issue(), "ethernet-no-ipv4")
            link["addr_info"].append(dict(family="inet", scope="global"))
            self.assertIsNone(recovery.link_issue())

    def retry(self, *, saved="auto\n0", method="auto", timeout=0, uuid="one", recovered=False):
        settings = {"connection": {"uuid": {"data": uuid}},
                    "ipv4": {"method": {"data": method}, "dhcp-timeout": {"data": timeout}}}
        with patch.object(recovery, "link_issue", return_value=None if recovered else "ethernet-no-ipv4"), \
                patch.object(recovery, "_output", side_effect=[
                    "100 (connected)\n/device/2\none", saved, json.dumps({"data": [settings, 4]}), ""]) as run:
            recovery._retry_dhcp()
            return [args.args for args in run.call_args_list if args.args[0] == "sudo"]

    def test_retry_changes_only_the_active_wired_timeout(self):
        for before, after in ((0, "60"), (60, "0")):
            self.assertEqual(self.retry(timeout=before), [
                ("sudo", "-n", "nmcli", "device", "modify", "eth0", "ipv4.dhcp-timeout", after)])
        for options in (dict(saved="manual\n0"), dict(saved="auto\n90"), dict(method="disabled"),
                        dict(timeout=30), dict(uuid="other"), dict(recovered=True)):
            self.assertEqual(self.retry(**options), [])

    def test_watch_waits_for_dhcp_and_survives_network_manager_restart(self):
        stop = MagicMock()
        stop.wait.side_effect = [False, False, False, False, True]
        with patch.object(recovery, "link_issue", side_effect=[
                subprocess.TimeoutExpired("ip", 5), "ethernet-no-ipv4", None, "ethernet-down"]), \
                patch.object(recovery, "_retry_dhcp") as retry, self.assertLogs(level="WARNING"):
            recovery.watch(stop)
        retry.assert_called_once_with()
        self.assertEqual(stop.wait.call_args_list, [call(15), call(75), call(75), call(15), call(15)])


class Cable(unittest.TestCase):
    def test_mdns_lookup_uses_wired_interface(self):
        with patch.object(ethernet.socket, "if_nametoindex", return_value=7) as index, \
                patch.object(ethernet.subprocess, "run") as run:
            run.return_value.stdout = '{"data":[7,0,"mac.local",0,"192.168.2.1",5]}'
            self.assertEqual(ethernet.resolve("mac.local"), "192.168.2.1")
            index.assert_called_once_with("eth0")
            self.assertEqual(run.call_args.args[0][-5:], ["7", "0", "mac.local", "0", "0"])

    def test_no_fallback_if_interface_binding_fails(self):
        with patch.object(ethernet, "socket") as sockets, patch.object(ethernet, "resolve"):
            tcp = sockets.socket.return_value.__enter__.return_value
            tcp.setsockopt.side_effect = OSError("no Ethernet")
            with self.assertRaises(OSError):
                ethernet.connect("mac.local")
            tcp.setsockopt.assert_called_once_with(sockets.SOL_SOCKET, sockets.SO_BINDTODEVICE, b"eth0")
            tcp.connect.assert_not_called()
            sockets.send_fds.assert_not_called()

    def test_pass_connected_socket_back_to_ssh(self):
        tcp, ssh = MagicMock(), MagicMock()
        with patch.object(ethernet, "socket") as sockets, \
                patch.object(ethernet, "resolve", return_value="192.168.2.1"):
            sockets.socket.side_effect = [tcp, ssh]
            connection = tcp.__enter__.return_value
            ethernet.connect("mac.local")
            connection.connect.assert_called_once_with(("192.168.2.1", 22))
            connection.setblocking.assert_called_once_with(True)
            sockets.send_fds.assert_called_once_with(ssh.__enter__.return_value, [b"x"], [connection.fileno()])
