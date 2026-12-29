"""Compare the two unpacked IMX477 memory layouts without a camera."""

import sys
import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import numpy as np

import test_capture
from test_capture import fixture, mapped_arrays, raw_histogram, scanner


class Pi5(unittest.TestCase):
    def test_preview_meter_and_flat_match_the_pi4(self):
        size = (112, 80)
        raw = np.full((80, 128), 65535, dtype="<u2")
        raw[:, :112] = np.arange(80 * 112).reshape(80, 112) % 4096
        raw[20:22, 40:42] = [[255, 256], [4094, 4095]]
        shifted = raw << 4
        shifted[:, 112:] = 65535

        def display(data, fmt):
            data.flags.writeable = False
            config = dict(size=size, format=fmt)
            buffer = data.view("u1")
            rgb = np.zeros((40, 56, 3), dtype="u1")
            raw_histogram._draw_rgb(buffer, config, rgb)
            return (rgb, *raw_histogram.measure(buffer, config),
                    raw_histogram.exposure_peak(buffer, config),
                    raw_histogram.exposure_peak(buffer, config, flat=True))

        for old, new in zip(display(raw, "SGRBG12"), display(shifted, "SGRBG16")):
            np.testing.assert_array_equal(old, new)

    def test_dng_uses_all_twelve_bits_and_ignores_row_padding(self):
        width, height = scanner.HALF_RESOLUTION
        request = MagicMock()
        request.config = test_capture.Capture.config()
        request.picam2.camera_properties = {"Model": "imx477"}
        raw = np.full((height, 2048), 65535, dtype="<u2")
        pixels = np.arange(width * height, dtype="<u2").reshape(height, width) % 4096
        pixels[::2, 1::2] = 4095
        raw[:, :width] = pixels << 4
        request.config["raw"].update(format="SGRBG16", stride=4096, framesize=raw.nbytes)
        original = request.config["raw"].copy()

        tags = {}
        camera = MagicMock()
        camera.return_value.tags.set.side_effect = tags.__setitem__
        writer = MagicMock()

        def pack(buffer):
            self.assertEqual(buffer.shape, (height, width * 2))
            self.assertTrue(buffer.flags.c_contiguous)
            np.testing.assert_array_equal(buffer.view("<u2"), pixels)
            return bytearray(fixture(model=tags[50708], uid=tags[50781])[0])

        writer.return_value.convert.side_effect = pack
        modules = {
            "picamera2": SimpleNamespace(MappedArray=mapped_arrays(raw, None)),
            "pidng.camdefs": SimpleNamespace(Picamera2Camera=camera),
            "pidng.core": SimpleNamespace(PICAM2DNG=writer),
            "pidng.dng": SimpleNamespace(Tag=SimpleNamespace(UniqueCameraModel=50708, RawDataUniqueID=50781)),
        }
        with patch.dict(sys.modules, modules):
            raw.flags.writeable = False
            result, clipped = scanner.scan_dng.encode_and_measure(request, (width, height), raw_histogram.gate_clipped)
            self.assertTrue(clipped)
            camera.assert_called_once_with(dict(size=(width, height), format="SGRBG12",
                                                stride=width * 2, framesize=pixels.nbytes),
                                           request.get_metadata.return_value, "imx477")
            self.assertIn(b"Filmkorn Technical RGB v1", result[:4096])
            self.assertEqual(request.config["raw"], original)
            raw.flags.writeable = True
            raw[-1, width - 1] |= 1
            with self.assertRaisesRegex(ValueError, "left-aligned"):
                scanner.scan_dng.encode(request, (width, height))
        writer.return_value.convert.assert_called_once()
        request.save_dng.assert_not_called()

    def test_rejects_lossy_wrong_depth_or_different_bayer_order(self):
        for fmt, depth in (("GRBG_PISP_COMP1", 12), ("SRGGB16", 12),
                           ("SGRBG16", 10), ("SGRBG16", 16)):
            config = test_capture.Capture.config()
            config["sensor"]["bit_depth"] = depth
            config["raw"]["format"] = fmt
            with self.subTest(fmt=fmt, depth=depth), self.assertRaises(ValueError):
                scanner.scan_dng.check_raw_config(config, scanner.HALF_RESOLUTION)
