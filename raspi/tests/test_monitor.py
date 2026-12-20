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
        server = monitor.Server(("127.0.0.1", 0), self.display, "test", "control")
        self.addCleanup(server.server_close)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.shutdown)

        def fetch(status, key="", button=None, **versions):
            client = http.client.HTTPConnection(*server.server_address, timeout=2)
            try:
                headers = {"Authorization": "Bearer " + key, **versions}
                if button:
                    client.request("POST", "/press", headers={"X-Button": button, **headers})
                else:
                    client.request("GET", "/view", headers=headers)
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
        self.assertNotIn("ticket", json.loads(fetch(200, "control")))
        self.display.controls.ready = True
        self.assertNotIn("ticket", json.loads(fetch(200, "test")))
        ticket = {"X-Ticket": json.loads(fetch(200, "control"))["ticket"]}
        fetch(403, "test", "stop")
        fetch(403, "", "scan", **ticket)
        fetch(409, "control", "scan")
        fetch(202, "control", "step", **ticket)
        self.assertEqual(self.display.controls.take(self.display.context), 6)
        fetch(409, "control", "step", **ticket)

    def test_remote_stop_preempts_motion_and_cancels_stale_requests(self):
        buttons = self.display.controls
        buttons.ready = True
        idle = ("Status", 1)
        ticket = buttons.ticket(idle)
        run = buttons.ticket(idle)
        self.assertTrue(buttons.press("forward", run, idle, run))
        self.assertTrue(buttons.press("stop", None, idle))
        self.assertTrue(buttons.press("release", None, idle, run))
        self.assertEqual(buttons.take(idle, stop_only=True), 5)
        self.assertFalse(buttons.press("scan", ticket, idle))
        self.assertIsNone(buttons.take(idle))
        with patch.object(monitor.time, "monotonic", return_value=10) as clock:
            ticket = buttons.ticket(idle)
            clock.return_value = 12
            self.assertFalse(buttons.press("scan", ticket, idle))
            self.assertTrue(buttons.press("scan", buttons.ticket(idle), idle))
            clock.return_value = 13
            self.assertIsNone(buttons.take(idle))

    def test_only_the_starting_tab_can_renew_or_release_a_run(self):
        controls = self.display.controls
        controls.ready = True
        idle = ("Preview", 1)
        with patch.object(monitor.time, "monotonic", return_value=10) as clock:
            first = controls.ticket(idle)
            self.assertTrue(controls.press("reverse", first, idle, first))
            self.assertEqual(controls.take(idle), 3)
            other = controls.ticket(idle)
            self.assertFalse(controls.press("forward", other, idle, other))
            self.assertFalse(controls.press("keep", controls.ticket(idle), idle, other))
            for now in (10.4, 10.8, 11.2):
                clock.return_value = now
                self.assertTrue(controls.press("keep", controls.ticket(idle), idle, first))
                self.assertEqual(controls.take(idle), 11)
            self.assertTrue(controls.press("release", None, idle, first))
            self.assertEqual(controls.take(idle), 12)
            second = controls.ticket(idle)
            self.assertTrue(controls.press("forward", second, idle, second))
            self.assertTrue(controls.press("release", None, idle, first))
            self.assertEqual(controls.take(idle), 7)
            self.assertFalse(controls.press("keep", controls.ticket(idle), idle, first))
            clock.return_value += 1.1
            self.assertFalse(controls.press("keep", controls.ticket(idle), idle, second))
            self.assertIsNone(controls.take(idle))

    def test_quick_toggle_off_cancels_even_a_delayed_start(self):
        controls = self.display.controls
        controls.ready = True
        idle = ("Status", 1)
        run = controls.ticket(idle)
        self.assertTrue(controls.press("release", None, idle, run))
        self.assertFalse(controls.press("reverse", run, idle, run))
        self.assertIsNone(controls.take(idle))
        run = controls.ticket(idle)
        self.assertTrue(controls.press("forward", run, idle, run))
        self.assertTrue(controls.press("release", None, idle, run))
        self.assertEqual(controls.take(idle), 12)

    def test_menu_arrows_wait_for_a_redraw_and_stay_on_the_same_page(self):
        display = self.display
        display.controls.ready = True

        def menu(page):
            display.screen(mode="Menu", menu_page=page)
            return json.loads(display.snapshot({}, control=True))

        first = menu("menu")
        self.assertNotIn("menuPage", json.loads(display.snapshot({})))
        self.assertTrue(display.controls.press("step", first["ticket"], display.context))
        self.assertEqual(display.controls.take(display.context), 0x46)
        old = json.loads(display.snapshot({}, control=True))
        self.assertEqual(old["menuRevision"], first["menuRevision"])
        second = menu("menu")
        self.assertEqual(first["menuPage"], second["menuPage"])
        self.assertNotEqual(first["menuRevision"], second["menuRevision"])
        self.assertFalse(display.controls.press("step", old["ticket"], display.context))
        self.assertTrue(display.controls.press("back", second["ticket"], display.context))
        self.assertEqual(display.controls.take(display.context), 0x44)
        submenu = menu("locale")
        self.assertNotEqual(second["menuPage"], submenu["menuPage"])
        self.assertNotEqual(first["menuPage"], menu("menu")["menuPage"])
        display.screen()
        self.assertNotEqual(submenu["menuPage"], menu("locale")["menuPage"])

    def test_menu_actions_do_not_turn_into_transport_requests(self):
        buttons = self.display.controls
        buttons.ready = True
        menu = ("Menu", 1)
        idle = ("Status", 2)
        self.assertFalse(buttons.press("forward", buttons.ticket(menu), idle))
        self.assertTrue(buttons.press("forward", buttons.ticket(menu), menu))
        self.assertIsNone(buttons.take(idle))
        self.assertTrue(buttons.press("forward", buttons.ticket(menu), menu))
        self.assertEqual(buttons.take(menu), 0x47)
        buttons.local_only = True
        self.assertFalse(buttons.press("forward", buttons.ticket(menu), menu))
        self.assertFalse(buttons.press("scan", buttons.ticket(menu), menu))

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
