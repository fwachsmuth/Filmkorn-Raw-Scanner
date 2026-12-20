"""Check the read-only monitor with a loopback client and no camera."""

import base64
import http.client
import json
from pathlib import Path
import sys
import threading
import unittest
from unittest.mock import MagicMock, patch

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import monitor


class MonitorTest(unittest.TestCase):
    def setUp(self):
        self.display = monitor.Monitor()

    def test_authentication_and_screen_changes(self):
        server = monitor.Server(("127.0.0.1", 0), self.display, "test")
        self.addCleanup(server.server_close)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.shutdown)

        def fetch(status, key="", **versions):
            client = http.client.HTTPConnection(*server.server_address, timeout=2)
            try:
                client.request("GET", "/view", headers={"Authorization": "Bearer " + key, **versions})
                response = client.getresponse()
                self.assertEqual(response.status, status)
                return response.read()
            finally:
                client.close()

        pixels = np.zeros((48, 64, 4), dtype=np.uint8)
        self.display.screen(pixels, "Menu")
        fetch(401)
        self.assertEqual(self.display.until, 0)
        first = json.loads(fetch(200, "test"))
        self.assertTrue(base64.b64decode(first["png"].split(",")[1]).startswith(b"\x89PNG"))
        headers = {"X-png": first["pngId"]}
        self.assertNotIn("png", json.loads(fetch(200, "test", **headers)))
        self.display.screen()
        self.assertIsNone(json.loads(fetch(200, "test", **headers))["png"])

    def test_capture_is_demand_driven(self):
        request = MagicMock()
        self.display.screen()
        self.display.capture(request)
        request.make_array.assert_not_called()
        with patch.object(monitor.time, "monotonic", return_value=10) as clock:
            self.display.snapshot({})
            self.display.capture(request)
            clock.return_value = 10.1
            self.display.capture(request)
            request.make_array.assert_called_once_with("main")
            self.display.screen(mode="Scanning")
            for timestamp in (10.1, 10.54, 10.99):
                clock.return_value = timestamp
                self.display.capture(request)
            self.assertEqual(request.make_array.call_count, 4)
            clock.return_value = 12
            self.display.capture(request)
            self.assertEqual(request.make_array.call_count, 4)
            self.display.screen(mode="Asleep")
            self.assertIsNone(self.display.frame)

    def test_scan_reuses_identical_badges(self):
        overlay = np.zeros((48, 64, 4), dtype=np.uint8)
        self.display.screen(overlay, "Scanning")
        versions = {"png": json.loads(self.display.snapshot({}))["pngId"]}
        self.display.screen(overlay.copy(), "Scanning")
        with patch.object(monitor, "_image") as encode:
            self.assertNotIn("png", json.loads(self.display.snapshot(versions)))
            encode.assert_not_called()
        changed = overlay.copy()
        changed[0, 0, :] = 255
        self.display.screen(changed, "Scanning")
        self.assertIn("png", json.loads(self.display.snapshot(versions)))
        self.display.screen(None, "Scanning")
        self.assertIsNone(json.loads(self.display.snapshot(versions))["png"])

    def test_monitor_failure_does_not_stop_capture(self):
        self.display.screen()
        self.display.snapshot({})
        request = MagicMock()
        request.make_array.side_effect = ValueError()
        with self.assertLogs(level="ERROR"):
            self.display.capture(request)
        self.assertIsNone(self.display.frame)
