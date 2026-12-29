"""Preview and exposure display for the unpacked IMX477 stream."""

import math
import time
from functools import lru_cache

import numpy as np
from PIL import Image, ImageDraw, ImageFont

BLACK_LEVEL = 256
WHITE_LEVEL = 4095
HALF_RESOLUTION = (2028, 1520)
FULL_RESOLUTION = (4056, 3040)
# Maximum shutter error allowed when accepting a frame, in microseconds.
LINE_US = {HALF_RESOLUTION: 15, FULL_RESOLUTION: 28}
CAMERA_BUFFERS = 4

# IMX477 mode timings, keyed by size and the minimum ExposureTime reported
# by libcamera. Older drivers can use different blanking at the same size.
_LINE_NS = {
    (HALF_RESOLUTION, 60): 12740 * (1e9 / 840_000_000),
    (FULL_RESOLUTION, 114): 24000 * (1e9 / 840_000_000),
}


def _sensor_exposure(requested, line_ns):
    # libcamera converts to whole lines twice, with a duration in between.
    # In nanoseconds, 663 lines can round back to just below 663.
    lines = int(requested * 1000 / line_ns)
    applied = int(lines * line_ns / line_ns)
    return int(applied * line_ns / 1000)


def settled_exposure(meta, size, requested, after_ns, *, queued=False, minimum_us=None):
    """Return the measured shutter only for a fresh, unity-gain manual frame."""
    exposure = meta.get("ExposureTime")
    stamp = meta.get("SensorTimestamp")
    line = LINE_US.get(size)
    line_ns = _LINE_NS.get((size, minimum_us))
    if line_ns:
        # A saved 4209 µs lock delivers 4200 µs in 4K but 4186 µs in 2K.
        # If rounding skips a line, accept only the predicted sensor value.
        predicted = _sensor_exposure(requested, line_ns)
        if requested - predicted > line:
            if exposure != predicted:
                return None
            requested = predicted
    # A 311 µs request can still see 296 µs from the previous 2K line.
    # Both line lengths and metadata lose fractions of a microsecond. Wait
    # out the buffer queue before accepting that ambiguous last microsecond.
    if (line and meta.get("AnalogueGain") == 1.0
            and isinstance(exposure, int) and 0 < exposure <= requested
            and requested - exposure <= line - int(queued)
            and isinstance(stamp, int) and stamp <= time.monotonic_ns()
            and stamp - exposure * 1000 >= after_ns):
        return exposure


def inset_bounds(width, height):
    """Return left, top, right and bottom for the live RAW histogram."""
    # Meter the central half of each axis. Round down to 16×12 blocks to keep
    # the 4:3 rectangle centred on whole Bayer cells in both scanner modes.
    meter_width = max(8, (width // 32) * 16)
    meter_height = meter_width * 3 // 4
    dx = 2 * ((width - meter_width) // 4)
    dy = 2 * ((height - meter_height) // 4)
    return dx, dy, width - dx, height - dy


def calibration_bounds(width, height):
    # Keep whole Bayer cells between the perforations and the far gate edge.
    return 2 * round(width * .18 / 2), 0, 2 * round(width * .95 / 2), height


def _bayer_order(config):
    fmt = config["format"]
    if fmt not in ("SGRBG12", "SRGGB12", "SBGGR12", "SGBRG12", "SGRBG16"):
        raise ValueError(f"Expected unpacked IMX477 data, got {fmt}")
    return fmt[1:5]


def _samples(words, config):
    # Pi 5 left-aligns the same 12 sensor bits. Shift only the sites we use.
    return words >> 4 if config["format"] == "SGRBG16" else words


def gate_clipped(buffer, config):
    """Check normalized 12-bit scan data for clipping in over 75% of FFC cells."""
    left, top, right, bottom = calibration_bounds(*config["size"])
    raw = buffer[top:bottom, left * 2:right * 2].view("<u2")
    if raw.shape != (bottom - top, right - left):
        raise ValueError("Incomplete RAW gate area")
    cells = raw.size // 4
    # Most frames rule out an empty gate after just a quarter of the rows.
    # Work in strips to keep the temporary masks small even in 4K.
    unclipped = 0
    for y in range(0, raw.shape[0], 128):
        strip = raw[y:y+128]
        unclipped += strip.size // 4
        if strip.max() >= WHITE_LEVEL:
            # Two adjacent boolean bytes form one word. OR the two rows
            # so a cell with several saturated sites still counts once.
            pairs = (strip == WHITE_LEVEL).view(np.uint16)
            unclipped -= np.count_nonzero(pairs[::2] | pairs[1::2])
        if 4 * unclipped >= cells:
            return False
    return True


def _clipped_neighbours(strip):
    # A 3x3 window includes adjacent colours and the nearest same-colour
    # sites on the Bayer grid. A lone stuck pixel cannot trigger a retry.
    hits = (strip == WHITE_LEVEL).view(np.uint8)
    columns = hits[:-2] + hits[1:-1] + hits[2:]
    return bool((columns[:, :-2] + columns[:, 1:-1] + columns[:, 2:]).max() >= 2)


def exposure_peak(buffer, config, *, flat=False):
    """Return the brightest local signal above black and whether it clips."""
    _bayer_order(config)
    left, top, right, bottom = calibration_bounds(*config["size"])
    raw = _samples(buffer[top:bottom, left * 2:right * 2].view("<u2"), config)
    maximum = raw.max()
    if maximum > WHITE_LEVEL:
        raise ValueError("RAW samples exceed 12 bits")
    # Slide four same-phase sites over every colour and both edges.
    # The strips overlap by two rows so every 3x3 window is covered.
    clipped = flat and maximum == WHITE_LEVEL
    peak = 0
    for y in range(0, raw.shape[0] - 2, 16):
        strip = raw[y:y+18]
        if flat:
            # Keep the four-site mean and strict clipping for empty gates.
            pairs = strip[:-2] + strip[2:]
            signal = pairs[:, :-2] + pairs[:, 2:]
        else:
            if not clipped and maximum == WHITE_LEVEL and strip.max() == WHITE_LEVEL:
                clipped = _clipped_neighbours(strip)
            # The median of four discards one hot or dead site. Of the two
            # vertical pairs, take the larger low and the smaller high.
            low = np.minimum(strip[:-2], strip[2:])
            high = np.maximum(strip[:-2], strip[2:])
            signal = np.maximum(low[:, :-2], low[:, 2:]) + np.minimum(high[:, :-2], high[:, 2:])
        peak = max(peak, int(signal.max()))
    return max(0, peak / (4 if flat else 2) - BLACK_LEVEL), bool(clipped)


class ExposureCalibration:
    """Choose trial shutters from linear RAW measurements at unity gain."""

    def __init__(self, limits, size, minimum_us=None):
        self.minimum, self.maximum = limits
        self.half_line = LINE_US[size] / 2
        self.line_ns = _LINE_NS.get((size, minimum_us))
        # In 2K the first usable request can be 304 µs (300 gives 273).
        while self.minimum < self.maximum and not self._reachable(self.minimum):
            self.minimum += 1
        self.clipped_at = None
        self.rechecking = False
        self.deadline = time.monotonic() + 15
        self.confirming = None

    def _exposure_us(self, requested):
        return _sensor_exposure(requested, self.line_ns)

    def _reachable(self, requested):
        return not self.line_ns or requested - self._exposure_us(requested) <= 2 * self.half_line

    def trial_shutter(self, requested):
        requested = min(self.maximum, max(self.minimum, requested))
        if self._reachable(requested):
            return requested
        # Request the middle of the line the sensor actually uses. The RAW
        # callback still has to verify the measured shutter on fresh frames.
        return max(self.minimum, self._exposure_us(requested) + int(self.half_line))

    def _trial(self, ideal):
        if self.line_ns is None:
            if .02 * ideal < 2 * self.half_line:
                ideal += self.half_line
            return self.trial_shutter(round(ideal))

        trial = self.trial_shutter(round(ideal))
        tolerance = max(.02 * ideal, self.half_line)
        if abs(self._exposure_us(trial) - ideal) <= tolerance:
            return trial
        # A skipped line can leave the signal below target. Try the reachable
        # line on either side of the ideal shutter.
        line_us = self.line_ns / 1000
        below = int(ideal / line_us)
        choices = (self.trial_shutter(round((below + offset) * line_us)) for offset in (.5, 1.5))
        return min(choices, key=lambda value: abs(self._exposure_us(value) - ideal))

    def next_shutter(self, requested, exposure, peak, clipped):
        """Return the next trial in microseconds, or None after verification."""
        target = .94 * (WHITE_LEVEL - BLACK_LEVEL)
        if clipped:
            # A saturated reading cannot tell us how far over white we are.
            # Back off, then extrapolate from an unclipped frame.
            if self.rechecking:
                raise ValueError("Repeated clipping below the target signal")
            if requested == self.minimum:
                raise ValueError("Clipping at minimum exposure")
            self.clipped_at = requested, exposure
            trial = self.trial_shutter(round(exposure / 2))
        else:
            if self.rechecking:
                self.clipped_at = None
                self.rechecking = False
            if peak <= 0 or (requested == self.maximum and peak < .98 * target):
                raise ValueError("Insufficient light for calibration")
            ideal = exposure * target / peak
            if abs(peak - target) <= .02 * target or abs(ideal - exposure) <= self.half_line:
                if self.confirming == (requested, exposure):
                    return None
                self.confirming = requested, exposure
                return requested
            trial = self._trial(ideal)
            if self.clipped_at:
                suspect, measured = self.clipped_at
                backoff = self._trial(.94 * measured)
                if trial > 1.02 * suspect:
                    # The clipped site may have been transient.
                    trial = suspect
                elif requested < backoff:
                    # First probe below clipping. If that is too dim, allow
                    # a new measurement between it and the clipped exposure.
                    trial = min(trial, backoff)
                predicted = self._exposure_us(trial) if self.line_ns else trial
                if trial == suspect or predicted >= measured:
                    # Recheck the suspect exposure only once.
                    self.rechecking = True
                    trial = suspect
            if trial == requested:
                raise ValueError("Cannot reach the target signal")
        self.confirming = None
        return trial


def measure(buffer, config):
    width, height = config["size"]
    order = _bayer_order(config)
    # Rows may have padding beyond the active sensor area.
    left, top, right, bottom = inset_bounds(width, height)
    raw = _samples(buffer[top:bottom, left * 2:right * 2].view("<u2"), config)
    counts = np.zeros((3, 128))
    shadows = [0, 0, 0]
    highlights = [0, 0, 0]
    # Sample whole Bayer cells for the graph, but check every site for clipping.
    peak = raw.max()
    if peak > WHITE_LEVEL:
        raise ValueError("RAW samples exceed 12 bits")
    dark = raw <= BLACK_LEVEL if raw.min() <= BLACK_LEVEL else None
    saturated = raw == WHITE_LEVEL if peak == WHITE_LEVEL else None
    for i, colour in enumerate(order):
        y, x = divmod(i, 2)
        channel = "RGB".index(colour)
        sample = raw[y::8, x::8]
        counts[channel] += np.bincount((sample >> 5).ravel(), minlength=128)
        if dark is not None:
            shadows[channel] += np.count_nonzero(dark[y::2, x::2])
        if saturated is not None:
            highlights[channel] += np.count_nonzero(saturated[y::2, x::2])
    # Two green sites contribute to each cell. Keep both in the clip count.
    counts[1] *= 0.5
    return counts, shadows, highlights


def _draw_clip_warning(draw, x, y):
    draw.polygon(((x, y - 7), (x + 8, y + 6), (x - 8, y + 6)), fill="#ffce49")
    draw.rectangle((x - 1, y - 3, x + 1, y + 1), fill="black")
    draw.rectangle((x - 1, y + 3, x + 1, y + 4), fill="black")


CHANNEL_COLOURS = ("#ff766d", "#78eb90", "#70baff")


def _draw_arrow(draw, high):
    if high:
        draw.arc((4, 16, 26, 38), 55, 360, fill="white", width=3)
        draw.polygon(((20, 26), (30, 26), (25, 32)), fill="white")
    else:
        draw.arc((5, 16, 27, 38), 180, 485, fill="white", width=3)
        draw.polygon(((1, 26), (11, 26), (6, 32)), fill="white")


def _bars(counts, size):
    # Log heights keep small highlights visible alongside the film border.
    bars = np.log1p(counts)
    return np.ceil(bars * size / max(1, bars.max())).astype(int)


def draw_histogram(counts, shadows, highlights):
    low, high = any(shadows), any(highlights)
    # Keep the graphs anchored on the right. Only the left margin expands.
    arrow = low != high
    pad = (32 if arrow else 0) + (18 if low else 0)
    image = Image.new("RGB", (pad + 170, 54), (12, 12, 12))
    draw = ImageDraw.Draw(image)
    if arrow:
        _draw_arrow(draw, high)
    try:
        font = ImageFont.truetype("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf", 14)
    except OSError:
        font = ImageFont.load_default()
    bars = _bars(counts, 15)
    for i, colour in enumerate(CHANNEL_COLOURS):
        y = 9 + 18 * i
        if shadows[i]:
            _draw_clip_warning(draw, pad - 10, y)
        if highlights[i]:
            _draw_clip_warning(draw, pad + 160, y)
        draw.text((pad + 4, y), "RGB"[i], font=font, fill=colour, anchor="lm")
        draw.rectangle((pad + 20, y - 7, pad + 147, y + 7), fill="#252525")
        for x in (52, 84, 116):
            draw.line((pad + x, y - 7, pad + x, y + 7), fill="#484848")
        for x, h in enumerate(bars[i], pad + 20):
            if h:
                draw.line((x, y + 8 - int(h), x, y + 7), fill=colour)
    return np.asarray(image)


def vertical_histogram(counts, shadows, highlights, font):
    """Draw the same 128 bins from bottom to top, with upright warnings."""
    image = Image.new("RGBA", (80, 480), "black")
    draw = ImageDraw.Draw(image)
    low, high = any(shadows), any(highlights)
    if low != high:
        arrow = Image.new("RGBA", (32, 54), "black")
        _draw_arrow(ImageDraw.Draw(arrow), high)
        image.paste(arrow, (24, 95))
    column_width = 18
    bars = _bars(counts, column_width)
    for i, colour in enumerate(CHANNEL_COLOURS):
        x = 9 + i * 22
        right = x + column_width - 1
        draw.rectangle((x, 169, right, 424), fill="#252525")
        for y in (233, 297, 361):
            draw.line((x, y, right, y), fill="#525252")
        for k, width in enumerate(bars[i]):
            if width:
                y = 424 - 2 * k
                width = int(width)
                left = x + (column_width - width) // 2
                draw.rectangle((left, y - 1, left + width - 1, y), fill=colour)
        if highlights[i]:
            _draw_clip_warning(draw, x + 9, 154)
        if shadows[i]:
            _draw_clip_warning(draw, x + 9, 437)
        draw.text((x + 9, 458), "RGB"[i], font=font, fill=colour, anchor="mm")
    return np.asarray(image)


def place_histogram(rgb, image):
    if image is not None:
        h, w = image.shape[:2]
        rgb[-h-3:-3, -w-8:-8, :3] = image


def _draw_meter_outline(rgb, width, height):
    h, w = rgb.shape[:2]
    left, top, right, bottom = inset_bounds(width, height)
    left, right = round(left * w / width), round(right * w / width)
    top, bottom = round(top * h / height), round(bottom * h / height)
    # Blend black and white at 25% just outside the metered cells.
    for offset, tint in ((2, 0), (1, 63)):
        x0, x1 = left - offset, right + offset - 1
        y0, y1 = top - offset, bottom + offset - 1
        for edge in (rgb[y0, x0:x1 + 1], rgb[y1, x0:x1 + 1],
                     rgb[y0 + 1:y1, x0], rgb[y0 + 1:y1, x1]):
            edge[:] = edge - (edge >> 2) + tint


_linear = (np.maximum(0, np.arange(WHITE_LEVEL + 1, dtype=np.float32) - BLACK_LEVEL)
           / (WHITE_LEVEL - BLACK_LEVEL))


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
        sites = _samples(pairs[indices].view("<u2").reshape(h, w, 2), config)
        for col in range(2):
            colour = order[2 * row + col]
            values = sites[:, :, col]
            if colour in planes:
                values = (planes[colour] + values + 1) >> 1
            planes[colour] = values
    for channel, colour in enumerate("RGB"):
        rgb[:, :, channel] = _display_curve(gains[channel])[planes[colour]]


class Histogram:
    """Keep the two views of a measurement together across exposure changes."""

    def __init__(self, samples):
        self.samples = samples
        self.image = draw_histogram(*samples)


class RawPreview:
    def __init__(self, shutter, *, metering=False):
        self.shutter = shutter
        self.after_ns = time.monotonic_ns()
        self.trial_frames = 0
        self.metering = metering
        self.reading = None
        self.last_exposure = None
        self.refresh_at = 0
        self.histogram = None
        self.previous = None

    @property
    def image(self):
        return self.histogram.image if self.histogram else None

    @property
    def previous_histogram(self):
        return self.previous.image if self.previous else None

    def current_histogram(self):
        # A new reading replaces the fallback on the camera thread.
        previous = self.previous
        return self.histogram or previous

    def _refresh_histogram(self, request, buffer, meta, *, check_flat=False):
        exposure = meta.get("ExposureTime")
        if not exposure or meta.get("AnalogueGain") != 1.0:
            if not self.metering:
                self.histogram = None
                self.last_exposure = None
            return
        # Wait for manual exposure after focus zoom. Once live, follow the
        # frames the sensor delivers even while the knob is still moving.
        target = self.shutter
        # Publish one result to the main loop, only from this trial's frames.
        # The sensor rounds requested times to whole lines.
        config = request.config["raw"]
        if self.metering or check_flat:
            self.trial_frames += 1
            if settled_exposure(meta, config["size"], target, self.after_ns,
                                queued=self.trial_frames <= CAMERA_BUFFERS) is None:
                return
        if self.image is None and abs(exposure - target) > max(200, target * 0.05):
            return
        now = time.monotonic()
        if not check_flat and exposure == self.last_exposure and now < self.refresh_at:
            return
        samples = measure(buffer, config)
        self.histogram = Histogram(samples)
        self.previous = None
        self.last_exposure = exposure
        self.refresh_at = now + 0.33
        if self.metering and self.reading is None:
            # The controller can replace this trial as soon as it sees the
            # reading. Publish the plot first so it survives the handoff.
            self.reading = (exposure, *exposure_peak(buffer, config))
        if check_flat:
            peak, clipped = exposure_peak(buffer, config, flat=True)
            _, shadows, highlights = samples
            return exposure, peak, clipped or any(highlights), any(shadows)

    def draw(self, request, mapped_array, *, show_histogram, adjust_wb=True, check_flat=False,
             embed_histogram=True, capture=None):
        """Return the RAW reading for this empty-gate request once it settles."""
        flat = None
        meta = request.get_metadata() if adjust_wb or show_histogram else {}
        gains = _preview_gains(meta) if adjust_wb else (1.0, 1.0, 1.0)
        with mapped_array(request, "raw", write=False) as raw:
            if show_histogram:
                flat = self._refresh_histogram(request, raw.array, meta, check_flat=check_flat)
            # XBGR8888 is RGBX in memory.
            with mapped_array(request, "main") as main:
                width, height = request.config["main"]["size"]
                pixels = main.array[:height, :width]
                rgb = pixels[:, :, :3]
                _draw_rgb(raw.array, request.config["raw"], rgb, gains)
                if show_histogram:
                    _draw_meter_outline(rgb, *request.config["raw"]["size"])
                    # The narrow HDMI fallback paints directly into this buffer.
                    if capture is not None:
                        capture(request, pixels=pixels)
                    if embed_histogram:
                        plot = self.current_histogram()
                        if plot:
                            place_histogram(rgb, plot.image)
        return flat
