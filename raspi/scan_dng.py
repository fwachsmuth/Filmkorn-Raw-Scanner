"""Validate the camera stream and publish complete Technical RGB frames."""

import os
import sys
import tempfile
import uuid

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


def _pack(request, measure):
    from picamera2 import MappedArray
    from pidng.camdefs import Picamera2Camera
    from pidng.core import PICAM2DNG
    from pidng.dng import Tag

    config = request.config["raw"].copy()
    pisp = config["format"] == "SGRBG16"
    if pisp:
        width, height = config["size"]
        config.update(format="SGRBG12", stride=width * 2, framesize=width * height * 2)

    # Set both tags before PiDNG computes strip offsets. Keep its bytearray
    # so applying the color profile doesn't copy the entire frame.
    camera = Picamera2Camera(config, request.get_metadata(), request.picam2.camera_properties["Model"])
    camera.tags.set(Tag.UniqueCameraModel, dng.CAMERA_MODEL)
    camera.tags.set(Tag.RawDataUniqueID, uuid.uuid4().bytes)
    writer = PICAM2DNG(camera)
    writer.options(compress=False)
    # PiDNG finishes packing before the camera reuses the buffer.
    with MappedArray(request, "raw", write=False) as raw:
        buffer = raw.array
        if pisp:
            # The Pi 5 puts four padding bits below each sample. Ignore the row padding.
            words = buffer[:, :width * 2].view("<u2")
            if words.shape != (height, width) or np.bitwise_or.reduce(words, axis=None) & 15:
                raise ValueError("Expected left-aligned 12-bit IMX477 samples")
            buffer = np.right_shift(words, 4, order="C").view("u1")
        # Meter the same 12-bit pixels without mapping or shifting them again.
        reading = measure(buffer, config) if measure is not None else None
        return writer.convert(buffer), reading


def encode(request, expected):
    return encode_and_measure(request, expected)[0]


def encode_and_measure(request, expected, measure=None):
    check_raw_config(request.config, expected)
    frame, reading = _pack(request, measure)
    shape, _, offsets = dng.inspect(frame[:4096], len(frame), capture=True)
    if shape != expected:
        raise ValueError(f"Expected {expected} DNG, got {shape}")
    for tag, payload in dng.EDITS.items():
        pos = offsets[tag]
        frame[pos:pos + len(payload)] = payload
    return frame, reading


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
