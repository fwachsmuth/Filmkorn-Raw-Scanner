"""Exercise the monitor and private controls on loopback without a camera."""

import base64
import http.client
import json
from pathlib import Path
import re
import sys
import tempfile
import threading
import unittest
from unittest.mock import MagicMock, patch

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import monitor
import remote_panel
from remote_panel import RemotePanel


class RemoteAccessTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        folder = Path(tmp.name)
        files = patch.multiple(monitor, KEY_FILE=folder / "viewer", CONTROL_FILE=folder / "trial",
                               SAVED_CONTROL=folder / "config" / "remote.key", ADDRESS=("127.0.0.1", 0))
        files.start()
        self.addCleanup(files.stop)
        name = patch.object(remote_panel, "_host", return_value="scanner.local")
        name.start()
        self.addCleanup(name.stop)
        self.display = monitor.Monitor()
        self.addCleanup(self.close_server)

    def close_server(self):
        if self.display.server:
            self.display.server.shutdown()
            self.display.server.server_close()
            self.display.server = None

    def request(self, key, status, button=None, ticket=""):
        client = http.client.HTTPConnection(*self.display.server.server_address, timeout=2)
        try:
            headers = {"Authorization": "Bearer " + key}
            if button:
                client.request("POST", "/press", headers={**headers, "X-Button": button, "X-Ticket": ticket})
            else:
                client.request("GET", "/view", headers=headers)
            response = client.getresponse()
            self.assertEqual(response.status, status)
            return response.read()
        finally:
            client.close()

    def test_enable_restart_replace_and_disable(self):
        monitor.start(self.display)
        self.assertIsNone(self.display.server)
        self.assertFalse(monitor.SAVED_CONTROL.exists())
        self.display.screen(mode=monitor.PRIVATE_SCREEN)
        panel = RemotePanel(self.display)
        self.assertEqual(panel.page, "code")
        self.assertIsNotNone(panel.qr)
        key = monitor.SAVED_CONTROL.read_text()
        self.assertEqual(monitor.SAVED_CONTROL.stat().st_mode & 0o777, 0o600)
        self.assertEqual(len(key), 64)
        private = json.loads(self.request(key, 200))
        self.assertNotIn("ticket", private)
        self.assertIsNone(private["png"])
        self.assertIsNone(private["jpeg"])
        self.request(key, 409, "stop")
        self.close_server()
        self.display = monitor.Monitor()
        monitor.start(self.display)
        self.display.controls.ready = True
        self.display.screen(mode="Status")
        self.assertIn("ticket", json.loads(self.request(key, 200)))
        panel = RemotePanel(self.display)
        self.assertEqual(panel.page, "code")
        self.assertEqual(monitor.SAVED_CONTROL.read_text(), key)
        self.request(key, 202, "stop")
        panel.confirm()
        panel.move(1)
        panel.confirm()
        self.assertEqual(panel.page, "code")
        self.assertIsNone(self.display.controls.take(self.display.context))
        self.request(key, 401)
        self.request(key, 403, "stop")
        new_key = monitor.SAVED_CONTROL.read_text()
        self.request(new_key, 200)
        panel.confirm()
        panel.move(-1)
        panel.confirm()
        self.assertEqual(panel.page, "disabled")
        self.assertIsNone(panel.qr)
        panel.confirm()
        self.assertFalse(monitor.SAVED_CONTROL.exists())
        self.assertIsNone(self.display.server)
        monitor.start(self.display)
        self.assertIsNone(self.display.server)
        panel = RemotePanel(self.display)
        self.assertEqual(panel.page, "code")
        self.assertNotEqual(monitor.SAVED_CONTROL.read_text(), new_key)
        self.request(new_key, 401)

    def test_only_the_private_remote_can_wake_a_sleeping_scanner(self):
        viewer, remote = "a" * 64, "b" * 64
        monitor.KEY_FILE.write_text(viewer)
        monitor.SAVED_CONTROL.parent.mkdir()
        monitor.SAVED_CONTROL.write_text(remote)
        monitor.start(self.display)
        self.display.screen(mode="Asleep")
        controls = self.display.controls
        self.assertNotIn("wakeTicket", json.loads(self.request(viewer, 200)))
        view = json.loads(self.request(remote, 200))
        self.assertNotIn("ticket", view)
        ticket = view["wakeTicket"]
        self.request(viewer, 403, "wake", ticket)
        self.request(remote, 409, "wake")
        for button in ("scan", "stop", "step", "lamp"):
            self.request(remote, 409, button, ticket)
        self.assertFalse(controls.take_wake(self.display.context))
        self.request(remote, 202, "wake", ticket)
        self.request(remote, 409, "wake", ticket)
        self.assertIsNone(controls.take(self.display.context))
        self.assertTrue(controls.take_wake(self.display.context))
        self.assertFalse(controls.take_wake(self.display.context))
        self.request(remote, 202, "wake", json.loads(self.request(remote, 200))["wakeTicket"])
        monitor.change_control(self.display, False)
        self.assertFalse(controls.take_wake(self.display.context))

    def test_trial_links_cannot_return_after_revocation(self):
        viewer, trial = "a" * 64, "b" * 64
        monitor.KEY_FILE.write_text(viewer)
        monitor.CONTROL_FILE.write_text(trial)
        monitor.start(self.display)
        self.request(trial, 200)
        key = monitor.change_control(self.display, True)
        self.request(trial, 401)
        self.request(viewer, 403, "stop")
        monitor.change_control(self.display, False)
        self.request(key, 401)
        self.close_server()
        monitor.start(self.display)
        self.request(viewer, 200)
        self.request(trial, 401)
        monitor.change_control(self.display, True)
        monitor.change_control(self.display, False, factory_reset=True)
        self.assertFalse(monitor.SAVED_CONTROL.exists())
        monitor.start(self.display)
        self.assertIsNone(self.display.server)


class MonitorTest(unittest.TestCase):
    def setUp(self):
        self.display = monitor.Monitor()

    def test_browser_strings_cover_every_scanner_language(self):
        root = Path(monitor.__file__).parent
        page = (root / "monitor.html").read_text(encoding="utf-8")
        keys = set(re.findall(r"tr\('([^']+)'\)", page))
        keys.update(re.findall(r'data-i18n="([^"]+)"', page))
        keys.update(name + ".title" for name in re.findall(r'data-key="([^"]+)"', page))
        languages = json.loads(monitor._browser_strings())
        self.assertEqual(set(languages), {path.stem for path in (root / "locales").glob("*.json")})
        for language, messages in languages.items():
            with self.subTest(language=language):
                self.assertEqual(set(messages), keys)
                self.assertTrue(all(value.strip() for value in messages.values()))

    def test_wake_expires_and_cannot_cross_sleep_cycles(self):
        controls = self.display.controls
        controls.enabled = True
        self.display.screen(mode="Asleep")
        asleep = self.display.context
        with patch.object(monitor.time, "monotonic", return_value=10) as clock:
            ticket = controls.ticket(asleep)
            clock.return_value += 1.1
            self.assertFalse(controls.press("wake", ticket, asleep))
            self.assertTrue(controls.press("wake", controls.ticket(asleep), asleep))
            clock.return_value += 2
            self.assertFalse(controls.take_wake(asleep))
        ticket = controls.ticket(asleep)
        self.assertTrue(controls.press("wake", controls.ticket(asleep), asleep))
        self.display.screen(mode="Status")
        controls.ready = True
        awake = self.display.context
        self.assertFalse(controls.press("wake", controls.ticket(awake), awake))
        self.display.screen(mode="Asleep")
        self.assertFalse(controls.press("wake", ticket, self.display.context))
        self.assertFalse(controls.take_wake(self.display.context))

    def test_remote_prefers_wifi_address_then_ethernet(self):
        with patch.object(remote_panel.subprocess, "run") as run:
            links = [{"ifname": "eth0", "addr_info": [{"local": "192.168.2.3"}]},
                     {"ifname": "wlan0", "addr_info": [{"local": "192.168.1.8"}]}]
            run.return_value.stdout = json.dumps(links)
            self.assertEqual(remote_panel._host(), "192.168.1.8")
            run.return_value.stdout = json.dumps(links[:1])
            self.assertEqual(remote_panel._host(), "192.168.2.3")

    def test_bookmark_icon_loads_without_a_key(self):
        server = monitor.Server(("127.0.0.1", 0), self.display, "test")
        self.addCleanup(server.server_close)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.shutdown)
        client = http.client.HTTPConnection(*server.server_address, timeout=2)
        self.addCleanup(client.close)
        client.request("GET", "/")
        page = client.getresponse()
        self.assertIn("img-src 'self'", page.getheader("Content-Security-Policy"))
        html = page.read()
        self.assertIn(b'rel="icon" type="image/png" href="/apple-touch-icon.png"', html)
        self.assertIn(b'rel="apple-touch-icon" href="/apple-touch-icon.png"', html)
        self.assertIn(server.page_version.encode(), html)
        self.assertNotIn(b"__PAGE_VERSION__", html)
        self.assertNotIn(b"__MONITOR_STRINGS__", html)
        self.assertIn(monitor._browser_strings(), html)
        self.assertIn(b"--red: #d51b2a", html)
        self.assertNotIn(b"/* scanner theme */", html)
        client.request("GET", "/logo.png")
        logo = client.getresponse()
        self.assertEqual(logo.status, 200)
        self.assertEqual(logo.read(), (Path(monitor.__file__).parent / "controller-screens/logo.png").read_bytes())
        client.request("GET", "/apple-touch-icon.png")
        icon = client.getresponse()
        self.assertEqual(icon.status, 200)
        self.assertEqual(icon.getheader("Content-Type"), "image/png")
        self.assertTrue(icon.read().startswith(b"\x89PNG"))
        self.assertEqual(self.display.until, 0)

    def test_authentication_and_screen_changes(self):
        server = monitor.Server(("127.0.0.1", 0), self.display, "test", "control")
        self.addCleanup(server.server_close)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.shutdown)

        def fetch(status, key="", button=None, path="/view", **versions):
            client = http.client.HTTPConnection(*server.server_address, timeout=2)
            try:
                headers = {"Authorization": "Bearer " + key, **versions}
                if button:
                    client.request("POST", "/press", headers={"X-Button": button, **headers})
                else:
                    client.request("GET", path, headers=headers)
                response = client.getresponse()
                self.assertEqual(response.status, status)
                if path == "/click.wav" and status == 200:
                    self.assertEqual(response.getheader("Content-Type"), "audio/wav")
                return response.read()
            finally:
                client.close()

        pixels = np.zeros((48, 64, 4), dtype=np.uint8)
        self.display.screen(pixels, "Menu")
        fetch(401)
        fetch(401, path="/click.wav")
        clip = Path(monitor.__file__).with_name("click.wav").read_bytes()
        self.assertEqual(clip[:4], b"RIFF")
        for key in ("test", "control"):
            self.assertEqual(fetch(200, key, path="/click.wav"), clip)
        self.assertEqual(self.display.until, 0)
        first = json.loads(fetch(200, "test"))
        self.assertEqual(first["pageVersion"], server.page_version)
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
        self.display.screen(mode="Menu")
        ticket = {"X-Ticket": json.loads(fetch(200, "control"))["ticket"]}
        fetch(202, "control", "step", **ticket)
        self.display.controls.suspend()
        self.assertIsNone(self.display.controls.take(self.display.context))
        self.assertTrue(json.loads(fetch(200, "control"))["stopOnly"])
        self.assertNotIn("stopOnly", json.loads(fetch(200, "test")))
        fetch(409, "control", "forward", **ticket)
        fetch(202, "control", "stop")
        self.display.controls.suspend()
        self.display.screen(mode="Status")
        self.assertEqual(self.display.controls.take(self.display.context, stop_only=True), 69)
        for mode in monitor.PRIVATE_SCREENS:
            self.assertIn(f'data-mode="{mode}"'.encode(), server.page)
            self.display.screen(mode=mode)
            self.assertNotIn("stopOnly", json.loads(fetch(200, "control")))
            fetch(409, "control", "stop")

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

    def test_preview_download_requires_fresh_control_and_does_not_block_stop(self):
        display = self.display
        controls = display.controls
        controls.ready = True
        display.screen()
        context = display.context
        for mode in ("Menu", "Asleep", "Scanning", "Status"):
            other = (mode, 10, 1)
            self.assertIsNone(controls.request_frame("jpg", controls.ticket(other), other))
        self.assertIsNone(controls.request_frame("png", controls.ticket(context), context))
        run = controls.ticket(context)
        self.assertTrue(controls.press("forward", run, context, run))
        self.assertEqual(controls.take(context), 7)
        self.assertIsNone(controls.request_frame("jpg", controls.ticket(context), context))
        controls.reset()
        ticket = controls.ticket(context)
        job = controls.request_frame("4k", ticket, context)
        self.assertIs(controls.pending_frame(context), job)
        self.assertIsNone(controls.request_frame("jpg", controls.ticket(context), context))
        self.assertFalse(controls.press("scan", controls.ticket(context), context))
        self.assertTrue(controls.press("stop", None, context))
        self.assertEqual(controls.take(context), 5)
        controls.finish_frame(job, b"late")
        self.assertTrue(job.done.is_set())
        self.assertIsNone(job.data)
        self.assertIsNone(controls.request_frame("4k", ticket, context))
        job = controls.request_frame("2k", controls.ticket(context), context)
        display.screen(mode="Scanning")
        self.assertIsNone(controls.pending_frame(display.context))
        self.assertTrue(job.done.is_set())

    def test_frame_http_response(self):
        display = self.display
        display.screen()
        display.controls.ready = True
        server = monitor.Server(("127.0.0.1", 0), display, "viewer", "remote")
        self.addCleanup(server.server_close)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.shutdown)
        for key, status in (("viewer", 403), ("remote", 200), ("remote", 409)):
            if key == "viewer":
                ticket = display.controls.ticket(display.context)
            client = http.client.HTTPConnection(*server.server_address, timeout=2)
            self.addCleanup(client.close)
            queued = threading.Event()
            request = display.controls.request_frame

            def submit(*args):
                result = request(*args)
                queued.set()
                return result

            with patch.object(display.controls, "request_frame", submit):
                client.request("POST", "/frame", headers={"Authorization": "Bearer " + key,
                               "X-Ticket": ticket, "X-Format": "4k"})
                if status == 200:
                    self.assertTrue(queued.wait(1))
                    job = display.controls.pending_frame(display.context)
                    display.controls.finish_frame(job, b"example")
                response = client.getresponse()
                self.assertEqual(response.status, status)
                self.assertEqual(response.getheader("Cache-Control"), "no-store")
                if status == 200:
                    self.assertIn('.4k.dng"', response.getheader("Content-Disposition"))
                    self.assertEqual(response.read(), b"example")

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

    def test_late_preview_cannot_replace_a_scan_frame_or_reappear_on_a_private_screen(self):
        request = MagicMock()
        self.display.screen(mode="Scanning")
        self.display.snapshot({})
        self.display.capture(request)
        saved = self.display.frame
        self.display.capture(request, pixels=np.zeros((48, 64, 4), dtype=np.uint8))
        self.assertIs(self.display.frame, saved)

        def finish_after_setup_opens(name):
            self.display.screen(mode=monitor.PRIVATE_SCREEN)
            return saved

        self.display.screen()
        request.make_array.side_effect = finish_after_setup_opens
        self.display.capture(request)
        self.assertEqual(self.display.mode, monitor.PRIVATE_SCREEN)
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
