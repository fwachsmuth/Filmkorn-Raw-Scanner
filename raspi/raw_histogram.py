"""Preview and exposure display for the unpacked IMX477 stream."""

import math
import time
from functools import lru_cache

import numpy as np
from PIL import Image, ImageDraw, ImageFont
from picamera2 import MappedArray


def inset_bounds(width, height):
    """Return left, top, right and bottom for the RAW exposure meter."""
    # Keep one eighth clear on each side, rounded up to whole Bayer cells.
    # Centre a 4:3 rectangle on the same Bayer phase in both scanner modes.
    dx = 2 * ((width + 15) // 16)
    meter_height = (width - 2 * dx) * 3 // 4
    dy = 2 * ((height - meter_height) // 4)
    return dx, dy, width - dx, height - dy


def _bayer_order(config):
    fmt = config["format"]
    if fmt not in ("SGRBG12", "SRGGB12", "SBGGR12", "SGBRG12"):
        raise ValueError(f"Expected unpacked 12-bit Bayer data, got {fmt}")
    return fmt[1:5]


def measure(buffer, config):
    width, height = config["size"]
    order = _bayer_order(config)
    # Rows may have padding. Each sensor site occupies the low 12 bits of a word.
    left, top, right, bottom = inset_bounds(width, height)
    raw = buffer[top:bottom, left * 2:right * 2].view("<u2")
    counts = np.zeros((3, 128))
    clipped = [0, 0, 0]
    # Sample whole Bayer cells for the graph, but check every site for clipping.
    peak = raw.max()
    if peak > 4095:
        raise ValueError("RAW samples exceed 12 bits")
    saturated = raw == 4095 if peak == 4095 else None
    for i, colour in enumerate(order):
        y, x = divmod(i, 2)
        channel = "RGB".index(colour)
        sample = raw[y::8, x::8]
        counts[channel] += np.bincount((sample >> 5).ravel(), minlength=128)
        if saturated is not None:
            clipped[channel] += np.count_nonzero(saturated[y::2, x::2])
    # Two green sites contribute to each cell. Keep both in the clip count.
    counts[1] *= 0.5
    return counts, clipped


def draw_histogram(counts, clipped, exposure):
    image = Image.new("RGB", (230, 96), (12, 12, 12))
    draw = ImageDraw.Draw(image)
    try:
        font = ImageFont.truetype("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf", 15)
    except OSError:
        font = ImageFont.load_default()
    draw.text((6, 2), f"RAW inset  {exposure / 1000:.2f} ms", font=font, fill="white")
    draw.text((184, 2), "CLIP", font=font, fill="white")
    # Log heights keep small highlights visible alongside the film border.
    bars = np.log1p(counts)
    bars = np.ceil(bars * 20 / max(1, bars.max())).astype(int)
    for i, colour in enumerate(("#ff766d", "#78eb90", "#70baff")):
        bottom = 43 + 24 * i
        draw.text((5, bottom - 10), "RGB"[i], font=font, fill=colour, anchor="lm")
        draw.rectangle((20, bottom - 20, 147, bottom), fill="#252525")
        for x in (52, 84, 116):
            draw.line((x, bottom - 20, x, bottom), fill="#484848")
        for x, h in enumerate(bars[i], 20):
            if h:
                draw.line((x, bottom - int(h) + 1, x, bottom), fill=colour)
        if clipped[i]:
            draw.rectangle((151, bottom - 20, 225, bottom), fill="#a32820")
        draw.text((223, bottom - 10), str(clipped[i]), font=font, fill="white", anchor="rm")
    return np.asarray(image)


_linear = np.maximum(0, np.arange(4096, dtype=np.float32) - 256) / 3839


@lru_cache(maxsize=8)
def _display_curve(gain):
    # Apply the preview gain after black subtraction and before sRGB encoding.
    x = np.minimum(_linear * gain, 1.0)
    return np.rint(255 * np.where(x <= 0.0031308, 12.92 * x,
                                  1.055 * x ** (1 / 2.4) - 0.055)).astype(np.uint8)


def _preview_gains(meta):
    try:
        red, blue = meta["ColourGains"]
        if all(math.isfinite(g) and g > 0 for g in (red, blue)):
            return red, 1.0, blue
    except (KeyError, TypeError, ValueError):
        pass
    return 1.0, 1.0, 1.0


@lru_cache(maxsize=1)
def _sample_rows(width, height, stride, w, h):
    # Each index selects two neighbouring sites. The stride includes row padding.
    y = (2 * np.arange(h) + 1) * (height // 2) // (2 * h) * 2
    x = (2 * np.arange(w) + 1) * (width // 2) // (2 * w)
    top = y[:, None] * stride + x
    return top, top + stride


def _draw_rgb(buffer, config, rgb, gains=(1.0, 1.0, 1.0)):
    # Sample one Bayer cell per display pixel and average its two greens.
    order = _bayer_order(config)
    width, height = config["size"]
    h, w = rgb.shape[:2]
    stride = buffer.shape[1] // 4
    pairs = buffer[:, :stride * 4].view("<u4").reshape(-1)
    rows = _sample_rows(width, height, stride, w, h)
    planes = {}
    for row, indices in enumerate(rows):
        sites = pairs[indices].view("<u2").reshape(h, w, 2)
        for col in range(2):
            colour = order[2 * row + col]
            values = sites[:, :, col]
            if colour in planes:
                values = (planes[colour] + values + 1) >> 1
            planes[colour] = values
    for channel, colour in enumerate("RGB"):
        rgb[:, :, channel] = _display_curve(gains[channel])[planes[colour]]


class RawPreview:
    def __init__(self, shutter):
        self.shutter = shutter
        self.refresh_at = 0
        self.image = None

    def _refresh_histogram(self, request, buffer, meta):
        now = time.monotonic()
        if now < self.refresh_at:
            return
        # Zoom and shutter changes take several frames to reach the sensor.
        if (abs(meta["ExposureTime"] - self.shutter) > max(200, self.shutter * 0.05)
                or meta["AnalogueGain"] != 1.0):
            self.image = None
            return
        counts, clipped = measure(buffer, request.config["raw"])
        self.image = draw_histogram(counts, clipped, meta["ExposureTime"])
        self.refresh_at = now + 0.33

    def draw(self, request, *, show_histogram, adjust_wb=True):
        meta = request.get_metadata() if adjust_wb or show_histogram else {}
        gains = _preview_gains(meta) if adjust_wb else (1.0, 1.0, 1.0)
        with MappedArray(request, "raw", write=False) as raw:
            if show_histogram:
                self._refresh_histogram(request, raw.array, meta)
            # XBGR8888 is RGBX in memory. Only the HDMI stream gets the display.
            with MappedArray(request, "main") as main:
                width, height = request.config["main"]["size"]
                rgb = main.array[:height, :width, :3]
                _draw_rgb(raw.array, request.config["raw"], rgb, gains)
                if show_histogram and self.image is not None:
                    h, w = self.image.shape[:2]
                    rgb[-h-8:-8, -w-8:-8] = self.image
