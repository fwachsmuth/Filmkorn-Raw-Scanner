"""Preview and exposure display for the unpacked IMX477 stream."""

import math
import time
from functools import lru_cache

import numpy as np
from PIL import Image, ImageDraw, ImageFont
from picamera2 import MappedArray


def inset_bounds(width, height):
    """Return left, top, right and bottom for the RAW exposure meter."""
    # Meter the central half of each axis. Round down to 16×12 blocks to keep
    # the 4:3 rectangle centred on whole Bayer cells in both scanner modes.
    meter_width = max(8, (width // 32) * 16)
    meter_height = meter_width * 3 // 4
    dx = 2 * ((width - meter_width) // 4)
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


def _draw_clip_warning(draw, y):
    draw.polygon(((40, y - 7), (48, y + 6), (32, y + 6)), fill="#ffce49")
    draw.rectangle((39, y - 3, 41, y + 1), fill="black")
    draw.rectangle((39, y + 3, 41, y + 4), fill="black")


def draw_histogram(counts, clipped):
    # Expand to the left for warnings so the graphs stay put.
    pad = 50 if any(clipped) else 0
    image = Image.new("RGB", (pad + 152, 54), (12, 12, 12))
    draw = ImageDraw.Draw(image)
    if pad:
        # Turning the knob clockwise shortens exposure for all three channels.
        draw.arc((4, 16, 26, 38), 55, 360, fill="white", width=3)
        draw.polygon(((20, 26), (30, 26), (25, 32)), fill="white")
    try:
        font = ImageFont.truetype("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf", 14)
    except OSError:
        font = ImageFont.load_default()
    # Log heights keep small highlights visible alongside the film border.
    bars = np.log1p(counts)
    bars = np.ceil(bars * 15 / max(1, bars.max())).astype(int)
    for i, colour in enumerate(("#ff766d", "#78eb90", "#70baff")):
        y = 9 + 18 * i
        if clipped[i]:
            _draw_clip_warning(draw, y)
        draw.text((pad + 4, y), "RGB"[i], font=font, fill=colour, anchor="lm")
        draw.rectangle((pad + 20, y - 7, pad + 147, y + 7), fill="#252525")
        for x in (52, 84, 116):
            draw.line((pad + x, y - 7, pad + x, y + 7), fill="#484848")
        for x, h in enumerate(bars[i], pad + 20):
            if h:
                draw.line((x, y + 8 - int(h), x, y + 7), fill=colour)
    return np.asarray(image)


def _draw_meter_outline(rgb, width, height):
    h, w = rgb.shape[:2]
    left, top, right, bottom = inset_bounds(width, height)
    left, right = round(left * w / width), round(right * w / width)
    top, bottom = round(top * h / height), round(bottom * h / height)
    # Keep both strokes outside the metered pixels, visible on light and dark film.
    for offset, colour in ((2, 0), (1, 255)):
        x0, x1 = left - offset, right + offset - 1
        y0, y1 = top - offset, bottom + offset - 1
        rgb[y0, x0:x1 + 1] = rgb[y1, x0:x1 + 1] = colour
        rgb[y0:y1 + 1, x0] = rgb[y0:y1 + 1, x1] = colour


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
        self.last_exposure = None
        self.refresh_at = 0
        self.image = None

    def _refresh_histogram(self, request, buffer, meta):
        exposure = meta["ExposureTime"]
        if meta["AnalogueGain"] != 1.0:
            self.image = None
            self.last_exposure = None
            return
        # Wait for manual exposure after focus zoom. Once live, follow the
        # frames the sensor delivers even while the knob is still moving.
        target = self.shutter
        if self.image is None and abs(exposure - target) > max(200, target * 0.05):
            return
        now = time.monotonic()
        if exposure == self.last_exposure and now < self.refresh_at:
            return
        counts, clipped = measure(buffer, request.config["raw"])
        self.image = draw_histogram(counts, clipped)
        self.last_exposure = exposure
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
                if show_histogram:
                    _draw_meter_outline(rgb, *request.config["raw"]["size"])
                    if self.image is not None:
                        h, w = self.image.shape[:2]
                        rgb[-h-3:-3, -w-8:-8] = self.image
