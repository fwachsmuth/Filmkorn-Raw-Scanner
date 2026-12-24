"""Exercise display geometry and buffer reuse without a DRM device."""

import importlib
from pathlib import Path
import sys
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import MagicMock, patch

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import raw_histogram
import scanner_overlays as overlays


class TestHDMI(unittest.TestCase):
    def setUp(self):
        self.mode = SimpleNamespace(hdisplay=800, vdisplay=480)
        mode = self.mode

        class Driver:
            def __init__(self, width, height):
                self.window = (0, 0, width, height)
                self.card = self.overlay_plane = object()
                self.crtc = SimpleNamespace(mode=mode)
                self.lock = threading.Lock()

            def set_overlay(self, overlay):
                self.overlay = overlay

        class Buffer:
            def __init__(self, card, w, h, fmt):
                self.data = np.zeros((h, w + 8, 4), dtype=np.uint8)

            def map(self, index):
                return self.data.data

            def stride(self, index):
                return self.data.strides[0]

        self.kms = MagicMock()
        self.kms.DumbFramebuffer.side_effect = Buffer
        self.request = self.kms.AtomicReq.return_value
        self.request.commit_sync.return_value = 0
        driver = SimpleNamespace(DrmPreview=Driver, pykms=self.kms)
        with patch.dict(sys.modules, {"picamera2.previews.drm_preview": driver}):
            self.preview = importlib.import_module("hdmi_preview").PanelPreview

    def test_center_without_scaling(self):
        for w, h, x, y, wide in ((640, 480, 0, 0, False), (720, 480, 40, 0, False),
                                  (800, 480, 80, 0, True), (1920, 1080, 640, 300, True)):
            self.mode.hdisplay, self.mode.vdisplay = w, h
            preview = self.preview()
            self.assertEqual(preview.window, (x, y, 640, 480))
            self.assertEqual(preview.wide, wide)
            if wide:
                preview.show_panel(overlays.Panel().pixels)
                self.assertEqual(self.request.add_plane.call_args.args[-1], (x - 80, y, 800, 480))

    def test_alternate_buffers_and_leave_pitch_padding_alone(self):
        preview = self.preview()
        for value in (1, 2, 3):
            preview.show_panel(np.full((480, 800, 4), value, dtype=np.uint8))
        first, second, third = [call.args[1] for call in self.request.add_plane.call_args_list]
        self.assertIs(first, third)
        self.assertIsNot(first, second)
        self.assertTrue((first.data[:, :800] == 3).all())
        self.assertTrue((second.data[:, :800] == 2).all())
        self.assertFalse(first.data[:, 800:].any())
        self.request.commit_sync.return_value = -22
        with self.assertRaises(RuntimeError):
            preview.show_panel(overlays.Panel().pixels)
        self.assertTrue((first.data[:, :800] == 3).all())
        preview.set_overlay(None)
        self.assertIsNone(preview.overlay)
        self.assertFalse(preview._buffers)

    def test_centered_bins_keep_every_width_including_single_pixels(self):
        widths = np.zeros((3, 128), dtype=int)
        widths[:, :19] = np.arange(19)
        with patch.object(raw_histogram, "_bars", return_value=widths):
            image = raw_histogram.vertical_histogram(widths, [0] * 3, [0] * 3, overlays.font(18, True))
        for x in (9, 31, 53):
            for width in range(19):
                y = 424 - 2 * width
                rows = image[y-1:y+1, x:x+18, :3]
                for row in rows:
                    ink = np.flatnonzero(row.max(axis=1) > 100)
                    self.assertEqual(len(ink), width)
                    if width:
                        self.assertLessEqual(abs(ink.mean() - 8.5), 0.5)

    def test_histogram_runs_upwards_and_keeps_warnings_separate(self):
        counts = np.zeros((3, 128))
        counts[0, 0] = counts[1, 64] = counts[2, 127] = 100
        for low, high in ((0, 0), (1, 0), (0, 1), (1, 1)):
            plot = raw_histogram.Histogram((counts, [low, 0, 0], [0, 0, high]))
            panel = overlays.PreviewPanel("1/3200s", locked=True, flat=True, hint="", empty_gate=None)
            panel.update_histogram(plot)
            self.assertFalse(panel.center.any())
            self.assertTrue(panel.left[:, :, :3].any())
            rgb = panel.right[:, :, :3]
            self.assertTrue((rgb[423:425, 9:27] == [255, 118, 109]).all())
            self.assertTrue((rgb[295:297, 31:49] == [120, 235, 144]).all())
            self.assertTrue((rgb[169:171, 53:71] == [112, 186, 255]).all())
            self.assertEqual(rgb[427:445, :28].any(), bool(low))
            self.assertEqual(rgb[144:163, 52:].any(), bool(high))
            self.assertEqual(rgb[:140].any(), low != high)
            panel.update_histogram(None)
            self.assertFalse(rgb.any())
