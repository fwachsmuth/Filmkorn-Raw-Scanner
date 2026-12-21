import ctypes
from pathlib import Path
import platform
import sys
import unittest
from unittest.mock import Mock, patch

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import dng_packing


class Packing(unittest.TestCase):
    def test_unsupported_layouts_use_pidng(self):
        native, original = Mock(), Mock()
        pack = dng_packing._packer(native, original)
        raw = np.zeros((4, 8), np.uint16)
        for data in (raw[:, ::2], raw.T, raw.ravel(), raw[:1, :7], raw.view(np.uint8)):
            self.assertIs(pack(data), original.return_value)
        native.assert_not_called()

    def test_keep_original_on_build_failure_or_byte_mismatch(self):
        original = Mock(return_value=np.zeros((1, 12288), np.uint8))
        pidng = Mock()
        pidng.core.pack12 = original

        def incorrect(src, dst, size):
            ctypes.memset(dst, 255, size * 3 // 2)

        with patch.dict(sys.modules, pidng=pidng), patch.object(platform, "machine", return_value="aarch64"), \
                patch.object(dng_packing, "_compile", side_effect=[OSError(), incorrect]):
            for _ in range(2):
                with self.assertLogs(level="WARNING"):
                    dng_packing.enable()
                self.assertIs(pidng.core.pack12, original)

    @unittest.skipUnless(platform.machine() in ("arm64", "aarch64"), "ARM NEON")
    def test_native_bytes_and_row_boundaries(self):
        pack = dng_packing._packer(dng_packing._compile(), self.fail)
        rng = np.random.default_rng(42)
        for width in (2, 14, 16, 18, 2028, 4056):
            data = rng.integers(0, 4096, (3, width), dtype=np.uint16)
            a, b = data[:, ::2], data[:, 1::2]
            expected = np.stack((a >> 4, ((a & 15) << 4) | (b >> 8), b & 255), axis=2)
            np.testing.assert_array_equal(pack(data), expected.reshape(3, -1))
