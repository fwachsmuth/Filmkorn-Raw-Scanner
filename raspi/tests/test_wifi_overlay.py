"""Check the private HDMI setup screen without a scanner or network."""

import json
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

import numpy as np

RASPI = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(RASPI))
import remote_panel
from vendor.qrcodegen import QrCode


class WifiOverlay(unittest.TestCase):
    def test_rendered_code_matches_credentials_with_four_white_modules_around_it(self):
        name, password = "Filmkorn 4F3A", "RW9KCTP73BFX"
        code = QrCode.encode_text(f"WIFI:T:WPA;S:{name};P:{password};;", QrCode.Ecc.MEDIUM)
        size = code.get_size()
        modules = np.array([[code.get_module(x, y) for x in range(size)] for y in range(size)])
        pixels = np.where(np.pad(modules, 4), 0, 255)
        scale = 310 // len(pixels)
        expected = pixels.repeat(scale, axis=0).repeat(scale, axis=1)
        x, y = 175 - len(expected) // 2, 233 - len(expected) // 2
        for path in (RASPI / "locales").glob("*.json"):
            with self.subTest(locale=path.stem), patch.object(remote_panel, "_host") as host:
                labels = json.loads(path.read_text())
                overlay = remote_panel.wifi_setup_overlay(name, password, labels.__getitem__)
                host.assert_not_called()
                self.assertEqual(overlay.shape, (480, 640, 4))
                self.assertEqual(overlay.dtype, np.uint8)
                self.assertTrue(np.all(overlay[:, :, 3] == 255))
                qr = overlay[y:y + len(expected), x:x + len(expected)]
                for channel in range(3):
                    np.testing.assert_array_equal(qr[:, :, channel], expected)

    def test_new_password_changes_the_code_and_the_text(self):
        first, second = [remote_panel.wifi_setup_overlay("Filmkorn 4F3A", password, str)
                         for password in ("RW9KCTP73BFX", "W9ZMY6C8MRT3")]
        self.assertFalse(np.array_equal(first[:, :330], second[:, :330]))
        self.assertFalse(np.array_equal(first[:, 330:], second[:, 330:]))
