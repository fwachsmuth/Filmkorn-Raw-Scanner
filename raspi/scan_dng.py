"""Validate the camera stream and publish complete Technical RGB frames."""

import io
import os
import sys
import tempfile

import numpy as np

repo_root = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
sys.path.append(os.path.join(repo_root, "host-computer", "dng-tool", "tools"))
import filmkorn_dng_profile as dng

SENSOR_BIT_DEPTH = 12


def check_raw_config(config, expected):
    sensor = config.get("sensor") or {}
    raw = config.get("raw") or {}
    stride = raw.get("stride", 0)
    # After the scanner transform, the Technical RGB profile expects GRBG.
    if (sensor.get("output_size") != expected or sensor.get("bit_depth") != SENSOR_BIT_DEPTH
            or raw.get("size") != expected or raw.get("format") not in ("SGRBG12", "SGRBG16")
            or stride < 2 * expected[0] or stride % 4
            or raw.get("framesize", stride * expected[1]) < stride * expected[1]):
        raise ValueError(f"Expected {expected} unpacked 12-bit GRBG, got sensor={sensor}, raw={raw}")


def _save_pisp(request, frame):
    """Keep the original 12-bit samples and the same PiDNG layout as the Pi 4."""
    from picamera2 import MappedArray

    raw = request.config["raw"]
    width, height = raw["size"]
    with MappedArray(request, "raw", write=False) as mapped:
        # Pi 5 puts four padding bits below each sample. Ignore the row padding.
        words = mapped.array[:, :width * 2].view("<u2")
        if words.shape != (height, width) or np.bitwise_or.reduce(words, axis=None) & 15:
            raise ValueError("Expected left-aligned 12-bit IMX477 samples")
        pixels = np.right_shift(words, 4, order="C")
    config = dict(raw, format="SGRBG12", stride=width * 2, framesize=pixels.nbytes)
    request.picam2.helpers.save_dng(pixels.view("u1").reshape(-1), request.get_metadata(), config, frame)


def encode(request, expected):
    check_raw_config(request.config, expected)
    # Finish the header before lsyncd sees the file. Keep PiDNG's packed strip.
    with io.BytesIO() as frame:
        if request.config["raw"]["format"] == "SGRBG16":
            _save_pisp(request, frame)
        else:
            request.save_dng(frame, name="raw")
        size = frame.seek(0, os.SEEK_END)
        frame.seek(0)
        shape, _, offsets = dng.inspect(frame.read(4096), size)
        if shape != expected:
            raise ValueError(f"Expected {expected} DNG, got {shape}")
        for tag, payload in dng.EDITS.items():
            frame.seek(offsets[tag])
            frame.write(payload)
        return frame.getvalue()


def write(path, data):
    directory, name = os.path.split(path)
    directory = directory or "."
    if not hasattr(os, "O_TMPFILE"):
        # macOS development builds lack Linux's unnamed files.
        with tempfile.NamedTemporaryFile(dir=directory, suffix=".part") as output:
            output.write(data)
            output.flush()
            os.link(output.name, path)
        return

    # The Pi's tmpfs discards an unnamed file if the writer dies. Only the
    # final link is visible to lsyncd, and it cannot overwrite another frame.
    folder = os.open(directory, os.O_DIRECTORY | os.O_RDONLY)
    try:
        fd = os.open(".", os.O_TMPFILE | os.O_WRONLY, 0o666, dir_fd=folder)
        try:
            with open(fd, "wb", closefd=False) as output:
                output.write(data)
            os.link(f"/proc/self/fd/{fd}", name, dst_dir_fd=folder, follow_symlinks=True)
        finally:
            os.close(fd)
    finally:
        os.close(folder)
