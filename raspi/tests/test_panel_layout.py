"""Check the panel geometry without a camera or a DRM display."""

import json
from pathlib import Path
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import numpy as np

RASPI = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(RASPI))
import remote_panel
import scanner_overlays as ui


class PanelLayout(unittest.TestCase):
    def test_keys_and_stop_leader_follow_panel_center(self):
        for width, left in ((640, 24), (800, 32)):
            size = width, 480
            centers = [width // 2 + offset for offset in (-135, -45, 45, 135, 225)]
            labels = {2: "Back", 3: "Up", 5: "Down", 6: "OK"}
            menu = ui.menu("Settings", ["One", "Two"], selected=0, size=size, button_labels=labels)
            self.assertEqual(menu.shape, (480, width, 4))
            self.assertTrue((menu[:, :, 3] == 255).all())
            self.assertFalse(menu[200:400, :, :3].any())
            self.assertTrue((menu[80, left:left + 6, :3] == [213, 27, 42]).all())
            self.assertTrue((menu[80, left + 6:width - left, :3] == [43, 43, 46]).all())
            for slot in labels:
                x = centers[slot - 2]
                self.assertTrue(menu[440:465, x - 2:x + 3, :3].any())
            up, down = centers[1], centers[3]
            arrow = menu[440:465, up - 40:up + 41, :3]
            np.testing.assert_array_equal(arrow[::-1], menu[440:465, down - 40:down + 41, :3])
            self.assertLess(arrow[:12].sum(), arrow[13:].sum())
            slide = ui.status("insert-film", str, size=size, hint="Hold ■ for Settings")
            self.assertTrue(slide[478, centers[2], :3].any())
            self.assertFalse(slide[478, :centers[2] - 1, :3].any())

    def test_wide_status_text_and_pairing_code_are_centered(self):
        base = ui.status("ready-to-scan", str, size=ui.PANEL_SIZE)
        status = ui.scan(base, size=ui.PANEL_SIZE, fps=None, resolution="4K", shutter="1/120s",
                         locked=True, flat=True, version="v1.3", status_page="ready-to-scan",
                         notice="Firmware v1.4 available")
        pairing = ui.pairing("Bauer P8", "A4C217", "427816", str, size=ui.PANEL_SIZE)
        for block in (status[290:330], pairing[190:300]):
            columns = np.flatnonzero(block[:, :, :3].any(axis=(0, 2)))
            self.assertAlmostEqual((columns[0] + columns[-1]) / 2, 400, delta=5)

    def test_usb_limit_fits_above_existing_status_text_in_all_languages(self):
        fit = ui.fit

        def checked_fit(text, *args):
            result = fit(text, *args)
            self.assertEqual(result[0], text)
            return result

        for path in (RASPI / "locales").glob("*.json"):
            translate = json.loads(path.read_text()).__getitem__
            notice = translate("usb.limit"), translate("usb.limit-hint")
            for size in (ui.CAMERA_SIZE, ui.PANEL_SIZE):
                for screen in ("no-usb3-drive", "insert-film", "ready-to-scan-local", "no-drive-connected"):
                    base = ui.status(screen, translate, size=size)
                    with self.subTest(locale=path.stem, size=size, screen=screen), \
                            patch.object(ui, "fit", checked_fit):
                        frame = ui.scan(base, size=size, fps=None, resolution=None, shutter=None,
                                        locked=False, flat=False, version=None, status_page=screen,
                                        usb_notice=notice)
                        bottom = 122 if screen == "no-usb3-drive" else 162
                        np.testing.assert_array_equal(frame[:71], base[:71])
                        np.testing.assert_array_equal(frame[bottom:], base[bottom:])
                        self.assertTrue(frame[71:bottom, :, :3].any())

    def test_ssh_shows_complete_host_and_fingerprint_then_hides_password(self):
        access = SimpleNamespace(hostname="W" * 63, interface="eth0", address="192.0.2.10",
                                 command="ssh -p 2225 pi@192.0.2.10", fingerprint="SHA256:" + "W" * 43,
                                 connected=False, error="")
        for path in (RASPI / "locales").glob("*.json"):
            translate = json.loads(path.read_text()).__getitem__
            for size in (ui.CAMERA_SIZE, ui.PANEL_SIZE):
                with self.subTest(locale=path.stem, size=size), \
                        patch.object(ui.ImageDraw.ImageDraw, "text", autospec=True) as draw:
                    access.connected = False
                    ui.ssh(access, "0123456789", translate, size=size)
                    text = "".join(call.args[2] for call in draw.call_args_list)
                    for part in (access.hostname, access.address, access.command, access.fingerprint,
                                 "0123456789", translate("ssh.password")):
                        self.assertIn(part, text)
                    draw.reset_mock()
                    access.connected = True
                    ui.ssh(access, "0123456789", translate, size=size)
                    text = "".join(call.args[2] for call in draw.call_args_list)
                    self.assertIn(access.hostname, text)
                    self.assertIn(access.address, text)
                    self.assertNotIn("0123456789", text)

    def test_wide_release_notes_use_the_space_between_the_list_and_keys(self):
        labels = ["v1.4.0", "v1.3.0", "v1.2.0", "v1.1.0", "v1.0.0"]
        highlights = ui.Highlights(0, "What's new", ("Longer release notes " * 12,) * 3)
        with patch.object(ui, "line", wraps=ui.line) as draw:
            ui.menu("Firmware update", labels, size=ui.PANEL_SIZE, button_labels={2: "Back"},
                    selected=0, highlights=highlights)
        lines = [call.args for call in draw.call_args_list if call.args[1] == 72]
        self.assertEqual(len(lines), 6)
        self.assertTrue(all(x + width == 752 for _, x, _, _, width, _ in lines))
        self.assertGreater(lines[0][2], 234)
        self.assertLess(lines[-1][2] + 12, ui.FOOTER)

    def test_wide_private_screens_keep_qr_modules_intact_in_every_language(self):
        remote = object.__new__(remote_panel.RemotePanel)
        remote.page = "code"
        remote.qr = remote_panel._qr_code("http://192.168.4.1:8080/#remote=example")
        for path in (RASPI / "locales").glob("*.json"):
            translate = json.loads(path.read_text()).__getitem__
            with self.subTest(locale=path.stem), patch.object(remote_panel, "_qr_code", return_value=remote.qr):
                for image in (remote.render(translate, size=ui.PANEL_SIZE),
                              remote_panel.wifi_setup_overlay("Filmkorn 4F3A", "RW9KCTP73BFX", translate,
                                                              size=ui.PANEL_SIZE)):
                    self.assertEqual(image.shape, (480, 800, 4))
                    side = remote.qr.width
                    x, y = 198 - side // 2, 248 - side // 2
                    np.testing.assert_array_equal(image[y:y + side, x:x + side, 0], np.asarray(remote.qr))
                    self.assertFalse(image[72:425, 360:420, :3].any())
                    self.assertTrue(image[72:425, 650:770, :3].any())
