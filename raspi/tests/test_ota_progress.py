"""Exercise the camera-free update screens without opening the real console."""

import json
import struct
import subprocess
import threading
import unittest
from unittest.mock import patch

import numpy as np

from test_capture import scanner

console = scanner.console_display
display = scanner.update_progress


class UpdateDisplay(unittest.TestCase):
    def test_stages_and_warnings_fit_both_panels_in_every_language(self):
        for path in (display.APP / "locales").glob("*.json"):
            progress = display.Progress()
            progress.messages = json.loads(path.read_text())
            for width in (640, 800):
                for stage in (*display.STEPS, "rollback", "recovery", "prerequisite",
                              "verifying", "packages", "system-recovery"):
                    progress.steps = display.STEPS
                    with self.subTest(locale=path.stem, width=width, stage=stage), \
                            patch.object(console, "framebuffer") as draw, patch.object(console, "text") as text:
                        progress.show(stage, animate=False)
                        text.assert_not_called()
                        render, = draw.call_args.args
                        image = render((width, 480))
                        self.assertEqual(image.shape, (480, width, 4))
                        self.assertTrue(image[180:270, :, :3].any())
                        self.assertTrue(image[430:470, :width // 2, :3].any())
                        active = np.flatnonzero((image[280, :, :3] == [213, 27, 42]).all(axis=1))
                        if stage in progress.steps:
                            count = len(progress.steps)
                            pitch = scanner.overlays.Layout((width, 480)).content // (count + 1)
                            x = width // 2 - pitch * count // 2 + progress.steps.index(stage) * pitch + 4
                            np.testing.assert_array_equal(active, np.arange(x, x + pitch - 8))
                        else:
                            self.assertEqual(active.size, 0)

    def test_refresh_stops_before_handoff_and_keeps_the_installed_translations(self):
        frames = []
        refreshed = threading.Event()

        def capture(render):
            frames.append(render((800, 480)))
            if len(frames) == 2:
                refreshed.set()

        progress = display.Progress()
        with patch.object(console, "framebuffer", capture), patch.object(console, "text") as text, \
                patch.object(display, "_messages", wraps=display._messages) as read:
            try:
                progress.show("controller")
                worker = progress.worker
                self.assertTrue(refreshed.wait(2))
                self.assertFalse(np.array_equal(frames[0], frames[1]))
                progress.show("startup", animate=False)
                self.assertFalse(worker.is_alive())
                self.assertIsNone(progress.worker)
                read.assert_called_once()
                text.assert_not_called()
            finally:
                progress.stop()

    def test_unsupported_layout_short_write_and_missing_console(self):
        progress = display.Progress()
        progress.messages = display._messages()
        with patch.object(console, "open", create=True) as opened, patch.object(console, "text") as text, \
                patch.object(console.fcntl, "ioctl", return_value=bytes(160)) as ioctl, \
                patch.object(console.Path, "read_text", return_value="1280"):
            fb = opened.return_value.__enter__.return_value
            progress.show("prepare")
            fb.write.assert_not_called()
            text.assert_called_once()
            self.assertIn("1/4", text.call_args.args[0])
            ioctl.return_value = struct.pack("=21I", 640, 480, 640, 480, 0, 0, 16, 0,
                                             11, 5, 0, 5, 6, 0, 0, 5, 0, 0, 0, 0, 0)
            fb.write.return_value = 10
            progress.show("controller")
            self.assertEqual(len(fb.write.call_args.args[0]), 640 * 480 * 2)
            self.assertIn("2/4", text.call_args.args[0])
            opened.side_effect = text.side_effect = OSError
            progress.show("services")
            self.assertIsNone(progress.worker)

    def test_only_the_update_restart_shows_progress_and_driver_failure_stops_it(self):
        with patch.object(scanner, "_claim_instance"), patch.object(scanner, "_setup_hardware") as setup, \
                patch.object(display.subprocess, "run") as query, patch.object(display, "Progress") as progress:
            query.return_value.returncode = 3
            scanner.setup()
            setup.assert_called_once_with(None)
            query.side_effect = subprocess.TimeoutExpired("systemctl", 1)
            scanner.setup()
            progress.assert_not_called()
            query.side_effect = None
            query.return_value.returncode = 0
            setup.side_effect = ImportError
            with self.assertRaises(ImportError):
                scanner.setup()
            progress.return_value.show.assert_called_once_with("startup")
            progress.return_value.stop.assert_called_once()
