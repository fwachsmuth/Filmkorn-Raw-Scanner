"""Optional ARM64 packing for PiDNG's uncompressed 12-bit strips."""

import ctypes
import logging
from pathlib import Path
import platform
import subprocess
import tempfile

import numpy as np


def _compile():
    # Build once per scanner process. An update can replace the source at any time.
    with tempfile.TemporaryDirectory() as directory:
        library = Path(directory) / "pack12.so"
        subprocess.run(["cc", "-O3", "-shared", "-fPIC", Path(__file__).with_name("pack12.c"),
                        "-o", library], check=True, timeout=10)
        pack = ctypes.CDLL(str(library)).pack12
    pack.argtypes = (ctypes.c_void_p, ctypes.c_void_p, ctypes.c_size_t)
    pack.restype = None
    return pack


def _packer(pack, original):
    def pack12(data):
        if (data.dtype != np.uint16 or data.ndim != 2 or data.shape[1] % 2
                or not data.flags.c_contiguous or not data.flags.aligned):
            return original(data)
        result = np.empty((data.shape[0], data.shape[1] * 3 // 2), dtype=np.uint8)
        pack(data.ctypes.data, result.ctypes.data, data.size)
        return result
    return pack12


def enable():
    if platform.machine() != "aarch64":
        return
    try:
        from pidng import core
        pack12 = _packer(_compile(), core.pack12)
        # Check both pixel positions across the whole range and a partial vector.
        values = np.arange(4096, dtype=np.uint16)
        sample = np.column_stack((values, values[::-1])).reshape(1, -1)
        for pixels in (sample, sample[:, :30]):
            if not np.array_equal(pack12(pixels), core.pack12(pixels)):
                raise ValueError("Packed bytes differ from PiDNG")
        core.pack12 = pack12
        logging.info("Using ARM NEON for 12-bit DNG packing")
    except (ImportError, AttributeError, OSError, subprocess.SubprocessError, TypeError, ValueError) as exc:
        logging.warning("Using standard PiDNG packing (%s)", exc)
