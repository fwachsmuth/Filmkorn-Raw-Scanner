"""Verify the SSH transport without touching the network or a paired host."""

from pathlib import Path
import sys
import unittest
from unittest.mock import MagicMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import ethernet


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
