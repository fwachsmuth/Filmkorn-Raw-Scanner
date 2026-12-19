"""Run without a camera using python3 -m unittest discover -s raspi/tests."""

from pathlib import Path
import struct
import sys
import tempfile
import unittest
from unittest.mock import MagicMock, call, patch

import numpy as np

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "raspi"))
sys.path.insert(0, str(ROOT / "host-computer/dng-tool/tests"))
from check_dng_normalize import fixture

hardware = ("RPi", "RPi.GPIO", "smbus2", "picamera2", "libcamera")
with patch.dict(sys.modules, {name: MagicMock() for name in hardware}):
    import scanner
    import raw_histogram


class Capture(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "00000000.dng"
        self.camera = MagicMock()
        self.controls = {}
        self.camera.set_controls.side_effect = self.controls.update
        state = scanner.State()
        state.raws_path = str(self.path)
        mocks = patch.multiple(
            scanner, create=True, camera=self.camera, state=state,
            camera_running=True, sensor_size=(4056, 3040), shutter_speed=None,
            preview_zoom=0, histogram=None, current_screen=None, ssh_subprocess=None,
            preview_started=True, overlay_ready=True, default_scaler_crop=None,
            _check_pairing_file_mtimes=MagicMock(), tell_arduino=MagicMock(),
            show_screen=MagicMock(), sleep=MagicMock(), check_available_disk_space=MagicMock(),
        )
        mocks.start()
        self.addCleanup(mocks.stop)

    def send(self, command, pot=0):
        with patch.object(scanner, "ask_arduino", return_value=[command.value, pot & 255, pot >> 8, 0]):
            scanner.loop()

    def test_preview_and_focus(self):
        cmd = scanner.Command
        self.send(cmd.SET_INITVALUES, 0)
        self.send(cmd.LAMP_ON)
        self.assertEqual(self.controls["ExposureTime"], 300)
        self.assertFalse(self.controls["AeEnable"])
        self.assertIsNotNone(scanner.histogram)
        self.send(cmd.SET_EXP, 1023)
        slow = self.controls["ExposureTime"]
        self.assertGreater(slow, 490000)
        self.assertGreater(self.controls["FrameDurationLimits"][1], slow)
        for zoom in (cmd.Z3_1, cmd.Z10_1):
            self.send(zoom)
            self.send(cmd.SET_EXP, 400)
            self.assertTrue(self.controls["AeEnable"])
            self.assertEqual(self.controls["ExposureTime"], 0)
            self.assertEqual(self.controls["AnalogueGain"], 0)
            self.assertIsNone(scanner.histogram)
        self.send(cmd.Z1_1)
        self.assertFalse(self.controls["AeEnable"])
        self.assertEqual(self.controls["ExposureTime"], scanner.shutter_speed)
        self.assertLess(self.controls["ExposureTime"], slow)
        self.assertEqual(self.controls["AnalogueGain"], 1)
        self.assertEqual(self.controls["ScalerCrop"], (0, 0, 4056, 3040))
        self.send(cmd.LAMP_OFF)
        self.assertIsNone(scanner.histogram)

    def test_late_initial_exposure(self):
        self.send(scanner.Command.LAMP_ON)
        scanner.tell_arduino.assert_called_with(scanner.Command.TELL_INITVALUES)
        self.assertIsNone(scanner.histogram)
        self.send(scanner.Command.SET_INITVALUES, 320)
        self.assertFalse(self.controls["AeEnable"])
        self.assertIsNotNone(scanner.histogram)
        scanner.show_screen.assert_not_called()
        shutter = scanner.shutter_speed
        with self.assertLogs(level="WARNING"):
            self.send(scanner.Command.SET_EXP, 1024)
        self.assertEqual(scanner.shutter_speed, shutter)

    def test_resolution_switch(self):
        self.send(scanner.Command.SET_EXP, 450)
        self.send(scanner.Command.LAMP_ON)
        self.camera.camera_configuration.return_value = {"sensor": {"output_size": (2028, 1520)}}
        self.camera.capture_metadata.return_value = {"ScalerCrop": (0, 0, 4056, 3040)}
        for zoom in (1, 3):
            scanner._show_preview(zoom)
            self.controls.clear()
            scanner._reconfigure_camera((2028, 1520))
            self.assertEqual(self.controls["AeEnable"], zoom > 1)
            self.assertEqual(self.controls["ScalerCrop"][2], 4056 // zoom)
            self.assertEqual(scanner.histogram is None, zoom > 1)

    def test_scan_from_focus(self):
        self.send(scanner.Command.Z3_1)
        self.send(scanner.Command.SET_EXP, 600)
        scanner.state.set_raws_path = MagicMock()
        self.send(scanner.Command.START_SCAN)
        self.assertIsNone(scanner.histogram)
        self.assertFalse(self.controls["AeEnable"])
        self.assertEqual(self.controls["ExposureTime"], scanner.shutter_speed)
        self.assertEqual(self.controls["AnalogueGain"], 1)
        self.assertEqual(self.controls["ScalerCrop"], (0, 0, 4056, 3040))

    def test_dng(self):
        original, offsets = fixture()
        request = MagicMock()
        request.save_dng.side_effect = lambda out, name: out.write(original)
        scanner.save_scan_dng(request, self.path)
        expected = bytearray(original)
        matrix = (3240970, -1537383, -498611, -969244, 1875968, 41555, 55630, -203977, 1056972)
        for i, value in enumerate(matrix):
            struct.pack_into("<ii", expected, offsets[50721] + 8*i, value, 1000000)
        struct.pack_into("<6I", expected, offsets[50728], *([1] * 6))
        expected[offsets[50936]:offsets[50936]+26] = b"Filmkorn Technical RGB v1\0"
        self.assertEqual(self.path.read_bytes(), expected)
        with self.assertRaises(FileExistsError):
            scanner.save_scan_dng(request, self.path)

    def test_bad_frame_stops_transport(self):
        self.send(scanner.Command.SET_EXP, 500)
        scanner.state.scanning = scanner.state.warmup_needed = True
        request = self.camera.capture_request.return_value
        request.get_metadata.return_value = {"ExposureTime": scanner.shutter_speed}
        request.save_dng.side_effect = lambda out, name: out.write(b"broken")
        with self.assertLogs(level="ERROR"), patch.object(scanner, "RAW_DIRS_PATH", str(self.path.parent)):
            scanner.shoot_raw()
        self.assertFalse(self.path.exists())
        self.assertEqual(scanner.state.raw_count, 0)
        self.assertFalse(scanner.state.scanning)
        scanner.tell_arduino.assert_any_call(scanner.Command.SCAN_REJECTED)
        self.assertNotIn(call(scanner.Command.READY), scanner.tell_arduino.mock_calls)
        scanner.show_screen.assert_called_with("dng-error")


class Histogram(unittest.TestCase):
    def test_inset_edges_and_bayer_order(self):
        for width, height, dx, dy in ((4056, 3040, 508, 380), (2028, 1520, 254, 190)):
            left, top, right, bottom = raw_histogram.inset_bounds(width, height)
            self.assertEqual((left, top, width - right, height - bottom), (dx, dy, dx, dy))
            self.assertEqual(3 * (right - left), 4 * (bottom - top))
            raw = np.full((height, width + 8), 4095, dtype="<u2")
            film = raw[dy:height-dy, dx:width-dx]
            film[:] = 320
            film[0, 0] = film[-1, -1] = 4095
            film[0, -1] = 4095
            for fmt in ("SGRBG12", "SRGGB12", "SBGGR12", "SGBRG12"):
                with self.subTest(width=width, fmt=fmt):
                    config = {"size": (width, height), "format": fmt}
                    counts, clipped = raw_histogram.measure(raw.view("u1"), config)
                    sites = fmt[1] + fmt[2] + fmt[4]
                    self.assertEqual(clipped, [sites.count(c) for c in "RGB"])
                    samples = film[::8, ::8].size
                    np.testing.assert_array_equal(counts.sum(axis=1), [samples] * 3)
                    self.assertEqual(counts[:, -1].sum(), 0.5 if fmt[1] == "G" else 1)

    def test_counts_include_unsampled_sites_and_ignore_padding(self):
        raw = np.full((16, 20), 4095, dtype="<u2")
        raw[:, :16] = 4094
        raw[4:6, 6:8] = 4095
        raw[2, 3] = 4095
        raw[2, 1] = 4095  # Just outside the inset.
        config = {"size": (16, 16), "format": "SGRBG12"}
        counts, clipped = raw_histogram.measure(raw.view("u1"), config)
        self.assertEqual(clipped, [2, 2, 1])
        np.testing.assert_array_equal(counts[:, -1], [4, 4, 4])
        self.assertEqual(counts.sum(), 12)

    def test_preview_leaves_raw_untouched(self):
        request = MagicMock()
        request.config = {"raw": {"size": (16, 16), "format": "SGRBG12"}}
        request.get_metadata.return_value = {"ExposureTime": 12500, "AnalogueGain": 1.0}
        raw = np.full((16, 32), 15, dtype="u1")
        main = np.zeros((480, 640, 4), dtype="u1")

        def mapped(_, name, **kwargs):
            mapping = MagicMock()
            mapping.__enter__.return_value.array = raw if name == "raw" else main
            return mapping

        with patch.object(raw_histogram, "MappedArray", mapped):
            raw_histogram.RawHistogram(12500).draw(request)
        self.assertTrue(main[:, :, :3].any())
        self.assertFalse(main[:, :, 3].any())
        self.assertTrue((raw == 15).all())

    def test_wait_for_manual_exposure(self):
        request = MagicMock()
        panel = raw_histogram.RawHistogram(12500)
        for shutter, gain in ((1000, 1), (12500, 4)):
            request.get_metadata.return_value = {"ExposureTime": shutter, "AnalogueGain": gain}
            panel.draw(request)
            self.assertIsNone(panel.image)
