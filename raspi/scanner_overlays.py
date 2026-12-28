"""Render the scanner's screens and badges as RGBA arrays."""

from functools import lru_cache
import os
from typing import NamedTuple

import numpy as np
from PIL import Image, ImageDraw, ImageFont

from raw_histogram import vertical_histogram


PAIRING_MIGRATION_SCREENS = {
    "pairing-update": None,
    "pairing-copying": "hourglass.png",
    "pairing-ready": None,
    "pairing-import": None,
    "pairing-copy-failed": "warning.png",
}

MAC_ERRORS = {
    "ethernet-down", "ethernet-no-ipv4", "mac-unreachable", "mac-drive-missing",
    "mac-folder-missing", "mac-folder-changed", "mac-write-failed", "mac-full", "mac-check-failed",
}

SCREEN_DEFINITIONS = {
    name: {"icon_name": icon, "title_key": f"screen.{name}.title", "description_key": f"screen.{name}.description"}
    for name, icon in {**PAIRING_MIGRATION_SCREENS, **dict.fromkeys(MAC_ERRORS, "warning.png")}.items()
}
SCREEN_DEFINITIONS.update({
    "connecting-mac": {
        "icon_name": "hourglass.png",
        "title_key": "pairing.connecting",
        "description_key": "pairing.restarting",
    },
    "checking-host": {
        "icon_name": "hourglass.png",
        "title_key": "target.checking",
    },
    "transport-error": {
        "icon_name": "warning.png",
        "title_key": "screen.transport-error.title",
        "description_key": "screen.transport-error.description",
    },
    "controller-error": {
        "icon_name": "warning.png",
        "title_key": "screen.controller-error.title",
    },
    "roll-conflict": {
        "icon_name": "warning.png",
        "title_key": "screen.roll-conflict.title",
        "description_key": "screen.roll-conflict.description",
    },
    "storage-error": {
        "icon_name": "warning.png",
        "title_key": "screen.storage-error.title",
    },
    "dng-error": {
        "icon_name": "warning.png",
        "title_key": "screen.dng-error.title",
    },
    "insert-film": {
        "icon_name": "film.png",
        "title_key": "screen.insert-film.title",
    },
    "no-drive-connected": {
        "icon_name": "warning.png",
        "title_key": "screen.no-drive-connected.title",
    },
    "usb-check-failed": {
        "icon_name": "warning.png",
        "title_key": "screen.usb-check-failed.title",
    },
    "checking-filesystem": {
        "icon_name": "hourglass.png",
        "title_key": "screen.checking-filesystem.title",
    },
    "generating-debug-log": {
        "icon_name": "bug.png",
        "title_key": "screen.generating-debug-log.title",
    },
    "updating-ino": {
        "icon_name": "lightning.png",
        "title_key": "screen.updating-ino.title",
    },
    "waiting-for-files-to-sync": {
        "icon_name": "hourglass.png",
        "title_key": "screen.waiting-for-files-to-sync.title",
    },
    "ready-to-scan": {
        "title_key": "screen.ready-to-scan.title",
    },
    "ready-to-scan-local": {
        "title_key": "screen.ready-to-scan.title",
    },
    "ready-to-scan-net": {
        "title_key": "screen.ready-to-scan-net.title",
    },
    "no-host-computer-paired-yet": {
        "icon_name": "warning.png",
        "title_key": "screen.no-host-computer-paired-yet.title",
        "description_key": "screen.no-host-computer-paired-yet.description",
    },
    "too-much-power": {
        "icon_name": "warning.png",
        "title_key": "screen.too-much-power.title",
        "description_key": "screen.too-much-power.description",
    },
    "no-usb3-drive": {
        "icon_name": "snail.png",
        "title_key": "screen.no-usb3-drive.title",
        "description_key": "screen.no-usb3-drive.description",
    },
    "unpaired-from-client": {
        "icon_name": "construction.png",
        "title_key": "screen.unpaired-from-client.title",
        "description_key": "screen.unpaired-from-client.description",
    },
    "motor-calibration-failed": {
        "icon_name": "warning.png",
        "title_key": "screen.motor-calibration-failed.title",
        "description_key": "screen.motor-calibration-failed.description",
    },
    "calibrating-motor": {
        "icon_name": "hourglass.png",
        "title_key": "screen.calibrating-motor.title",
    },
})

ASSETS = os.path.join(os.path.dirname(__file__), "controller-screens")
BLACK = "#000000"
RED = "#d51b2a"
WHITE = "#f5f5f5"
GRAY = "#bcbcbf"
RULE = "#39393b"
FOCUS = "#2b2b2e"
CAMERA_SIZE = (640, 480)
PANEL_SIZE = (800, 480)
HEADER = 70
FOOTER = 426
ROW = 44


@lru_cache(maxsize=64)
def font(size, bold=False):
    name = "DejaVuSans-Bold.ttf" if bold else "DejaVuSans.ttf"
    try:
        return ImageFont.truetype("/usr/share/fonts/truetype/dejavu/" + name, size)
    except OSError:
        try:
            return ImageFont.truetype(name, size)
        except OSError:
            return ImageFont.load_default(size=size)


def fit(text, width, size, bold=False, minimum=16):
    text = " ".join(text.splitlines())
    while size > minimum and font(size, bold).getlength(text) > width:
        size -= 1
    face = font(size, bold)
    while len(text) > 1 and face.getlength(text) > width:
        text = text[:-2] + "…"
    return text, face


def line(draw, x, y, text, width, size, *, bold=False, color=WHITE, anchor="lm"):
    text, face = fit(text, width, size, bold)
    draw.text((x, y), text, font=face, fill=color, anchor=anchor)


def wrap(text, face, width):
    lines = []
    for word in text.split():
        if lines and face.getlength(lines[-1] + " " + word) <= width:
            lines[-1] += " " + word
        else:
            lines.append(word)
    return lines


def paragraph(draw, text, box, size=22, *, color=GRAY, bold=False, center=False):
    x, y, w, h = box
    for points in range(size, 13, -1):
        lines = wrap(text, font(points, bold), w)
        if len(lines) * (points + 6) <= h:
            break
    count = h // (points + 6)
    if len(lines) > count:
        lines = lines[:count]
        lines[-1] += "…"
    y += (h - len(lines) * (points + 6)) // 2 + (points + 6) // 2
    for part in lines:
        line(draw, x + (w // 2 if center else 0), y, part, w, points, bold=bold,
             color=color, anchor="mm" if center else "lm")
        y += points + 6


@lru_cache(maxsize=10)
def _asset(name):
    with Image.open(os.path.join(ASSETS, name)) as source:
        image = source.convert("RGBA")
    if name == "logo.png":
        image.thumbnail((158, 40), Image.Resampling.LANCZOS)
    return image


class Layout:
    """Keep the physical keys at the same pitch on both HDMI layouts."""

    def __init__(self, size):
        self.wide = size == PANEL_SIZE
        self.size = PANEL_SIZE if self.wide else CAMERA_SIZE
        self.width = self.size[0]
        self.center = self.width // 2
        self.margin = 32 if self.wide else 24
        self.right = self.width - self.margin
        self.content = self.right - self.margin
        self.logo = self.right - 158

    def button_x(self, slot):
        return self.center + (slot - 3.5) * 90


def page(layout, title, buttons=None, *, private=False, version_space=False):
    image = Image.new("RGBA", layout.size, BLACK)
    draw = ImageDraw.Draw(image)
    for y in (HEADER, FOOTER):
        draw.line((layout.margin, y, layout.right, y), fill=RULE)
    image.alpha_composite(_asset("logo.png"), (layout.logo, 16))
    x = layout.margin
    if private:
        _draw_padlock(draw, x, 26)
        x += 26
    title_right = layout.logo - (154 if version_space else 20)
    line(draw, x, 35, title, title_right - x, 30, bold=True)
    for slot, label in (buttons or {}).items():
        x = layout.button_x(slot)
        if slot in (3, 5) and label:
            # Draw the two navigation keys as exact reflections around the footer center.
            dy = 7 if slot == 3 else -7
            draw.polygon([(x, 452 - dy), (x - 9, 452 + dy), (x + 9, 452 + dy)], fill=WHITE)
        else:
            line(draw, x, 452, label, 87, 20, anchor="mm")
    return image, draw


def pixels(image, size):
    if image.size != size:
        image = image.resize(size, Image.Resampling.LANCZOS)
    return np.array(image, dtype=np.uint8)


def _draw_padlock(draw, x, y):
    # Draw the icon directly so it also works on scanners without emoji fonts.
    draw.arc((x + 2, y, x + 11, y + 10), 180, 360, fill="white", width=2)
    for dx in (2, 10):
        draw.rectangle((x + dx, y + 5, x + dx + 1, y + 7), fill="white")
    draw.rounded_rectangle((x, y + 7, x + 13, y + 16), radius=2, fill="#ffce49")
    draw.ellipse((x + 5, y + 9, x + 8, y + 12), fill="#302410")
    draw.rectangle((x + 6, y + 12, x + 7, y + 14), fill="#302410")


def _draw_lightbulb(draw, x, y):
    # The scanner font has no lightbulb glyph.
    draw.ellipse((x + 1, y, x + 13, y + 12), fill="#ffce49")
    draw.rectangle((x + 4, y + 10, x + 10, y + 12), fill="#ffce49")
    draw.line([(x + 4, y + 6), (x + 7, y + 9), (x + 10, y + 6)], fill="#805410")
    draw.line((x + 7, y + 9, x + 7, y + 12), fill="#805410")
    draw.rectangle((x + 4, y + 14, x + 10, y + 15), fill="white")
    draw.line((x + 5, y + 17, x + 9, y + 17), fill="white")


def _draw_flat_badge(image, y):
    draw = ImageDraw.Draw(image)
    face = font(16)
    green = "#76eb90"
    draw.rounded_rectangle((12, y, 104, y + 27), radius=5, fill=(0, 0, 0, 175))
    draw.text((33, y + 13), "FFC", font=face, anchor="lm", fill=green)
    draw.line([(70, y + 13), (75, y + 18), (85, y + 8)], fill=green, width=3)


def status(message, translate, *, size, name="Filmkorn", hint=""):
    if size is None:
        return None
    screen = SCREEN_DEFINITIONS.get(message, {})
    title = translate(screen["title_key"]) if screen else message.replace("-", " ").title()
    body = translate(screen["description_key"]) if "description_key" in screen else ""
    layout = Layout(size)
    image, draw = page(layout, name, version_space=True)
    icon = screen.get("icon_name")
    if icon:
        symbol = _asset("icons/" + icon)
        image.alpha_composite(symbol, ((layout.width - symbol.width) // 2, 122 if body else 162))
    y = (215 if body else 252) if icon else (126 if body else 168)
    height = 94 if body else 146
    if layout.wide and message == "insert-film":
        y, height = 226, 94
    paragraph(draw, title, (layout.margin, y, layout.content, height),
              41, color=WHITE, bold=True, center=True)
    if body:
        paragraph(draw, body, (layout.margin + 8, y + 94, layout.content - 16, 406 - y - 94), center=True)
    if hint:
        stop = layout.button_x(4)
        draw.line([(stop, 479), (stop, 456), (stop + 4, 452), (stop + 9, 452)], fill=GRAY, width=2)
        line(draw, stop + 16, 452, hint, layout.right - stop - 16, 19, color=GRAY)
    return pixels(image, size)


def rgb565(rgba):
    """Pack an overlay for the Pi's 16-bit console before the camera takes over."""
    red, green, blue = rgba[:, :, :3].astype(np.uint16).transpose(2, 0, 1)
    pixels = ((red >> 3) << 11) | ((green >> 2) << 5) | (blue >> 3)
    return pixels.astype("<u2", copy=False).tobytes()


def update_progress(title, message, warning, step, total, tick, *, size):
    layout = Layout(size)
    image, draw = page(layout, title)
    line(draw, layout.center, 213 if step else 244, message, layout.content, 38, bold=True, anchor="mm")
    if step:
        # Each segment represents one operation. Only the active one moves.
        pitch = layout.content // (total + 1)
        left = layout.center - pitch * total // 2
        for index in range(1, total + 1):
            x = left + (index - 1) * pitch + 4
            color = WHITE if index < step else RED if index == step else RULE
            draw.rectangle((x, 277, x + pitch - 9, 288), fill=color)
            if index == step and tick is not None:
                offset = (pitch - 8) * (4 - abs(tick % 8 - 4)) // 5
                draw.rectangle((x + offset, 277, x + offset + (pitch - 8) // 5 - 1, 288),
                               fill="#ff7983")
        line(draw, layout.right, 452, f"{step} / {total}", 84, 21, anchor="rm")
    line(draw, layout.margin, 452, warning, layout.content - 96, 21, color=GRAY)
    return pixels(image, size)


def pairing(label, identifier, code, translate, *, size):
    """Keep the one-time code out of the public overlay and text caches."""
    layout = Layout(size)
    image, draw = page(layout, translate("pairing.code-title"), {2: translate("btn.back")}, private=True)
    label, face = fit(label, layout.content - 182, 29, True)
    width = face.getlength(label)
    suffix = "·  " + identifier
    x = (layout.width - width - 14 - font(22).getlength(suffix)) / 2
    draw.text((x, 154), label, font=face, fill=WHITE, anchor="lm")
    line(draw, x + width + 14, 154, suffix, 134, 22, color=GRAY)
    line(draw, layout.center, 235 if layout.wide else 245, code[:3] + " " + code[3:],
         layout.content, 106, bold=True, anchor="mm")
    paragraph(draw, translate("pairing.code-hint"), (layout.margin, 308, layout.content, 70), center=True)
    _draw_ethernet(draw, layout.right - 128, 444)
    line(draw, layout.right, 452, "Ethernet", 96, 19, color=GRAY, anchor="rm")
    return pixels(image, size)


def ssh(access, password, translate, *, size):
    layout = Layout(size)
    image, draw = page(layout, translate("menu.item.ssh"), {2: translate("btn.back")}, private=True)
    x, width = layout.center, layout.content
    def identifier(text, y, points, *, bold=False, color=WHITE):
        # Never abbreviate a hostname or fingerprint with an ellipsis.
        label, face = fit(text, width, points, bold)
        if label == text:
            draw.text((x, y), label, font=face, fill=color, anchor="mm")
        else:
            mid = len(text) // 2
            for offset, part in ((-11, text[:mid]), (11, text[mid:])):
                line(draw, x, y + offset, part, width, 16, bold=bold, color=color, anchor="mm")

    identifier(access.hostname, 107, 25, bold=True)
    if access.address:
        network = "Ethernet" if access.interface == "eth0" else "Wi-Fi"
        line(draw, x, 145, f"{network}  ·  {access.address}", width, 23, color=GRAY, anchor="mm")
    if access.error or access.connected:
        paragraph(draw, translate(access.error or "ssh.connected"), (layout.margin, 175, width, 185),
                  26, center=True, color=WHITE)
    elif password:
        line(draw, x, 202, access.command, width, 30, bold=True, anchor="mm")
        line(draw, x, 265, translate("ssh.password"), width, 22, color=GRAY, anchor="mm")
        line(draw, x, 319, password, width, 59, bold=True, anchor="mm")
        identifier(access.fingerprint, 393, 18, color=GRAY)
    return pixels(image, size)


def update(lines, *, size, footer_left=None, footer_right=None, button_labels=None, private=False):
    if size is None:
        return None
    layout = Layout(size)
    box = (layout.margin + 6, 95, layout.content - 12, 306)
    if any(lines[1:]):
        image, draw = page(layout, lines[0], button_labels, private=private)
        paragraph(draw, " ".join(lines[1:]), box, 26, center=True)
    else:
        image, draw = page(layout, "Filmkorn", button_labels, private=private)
        paragraph(draw, lines[0], box, 38, center=True, color=WHITE, bold=True)
    if footer_left:
        line(draw, layout.margin, 452, footer_left, layout.content // 2 - 14, 20)
    if footer_right:
        line(draw, layout.right, 452, footer_right, layout.content // 2 - 14, 20, anchor="rm")
    return pixels(image, size)


@lru_cache(maxsize=128)
def _label_mask(text, width, size, bold):
    # Reuse public labels while moving the cursor. Private pages bypass this cache.
    text, face = fit(text, width, size, bold)
    mask = Image.new("L", (width, ROW))
    ImageDraw.Draw(mask).text((0, ROW // 2), text, fill=255, font=face, anchor="lm")
    return mask


class Highlights(NamedTuple):
    row: int
    title: str
    items: tuple[str, ...]


def _draw_highlights(draw, highlights, top, layout):
    left = layout.margin + 16
    width = layout.content - 32
    blocks = []
    for item in highlights.items:
        lines = wrap(item, font(19), width - 24)
        if len(lines) > 2:
            lines = [lines[0], lines[1] + "…"]
        blocks.append(lines)

    # Keep continuation lines aligned with the text, clear of the bullet.
    height = 32 + 22 * sum(map(len, blocks)) + 6 * (len(blocks) - 1)
    y = top + (FOOTER - top - height) // 2 + 11
    line(draw, left, y, highlights.title, width, 21, bold=True)
    y += 32
    for lines in blocks:
        draw.ellipse((left + 3, y - 3, left + 9, y + 3), fill=GRAY)
        for text in lines:
            line(draw, left + 24, y, text, width - 24, 19, color=GRAY)
            y += 22
        y += 6


def menu(title, labels, *, size, button_labels, selected, values=None, note="", checked=None,
         groups=(), branches=False, private=False, warning=None, highlights=None):
    if size is None:
        return None
    layout = Layout(size)
    image, draw = page(layout, title, button_labels, private=private)
    left, end = layout.margin, layout.right
    # Keep the rows in place when the cursor moves off the announced version.
    reserved = 184 if highlights else 88 if note else 0
    available = FOOTER - HEADER - 16 - reserved - 14 * len(groups)
    if highlights:
        height = min(ROW, available // min(len(labels), 4))
    else:
        height = min(ROW, available // len(labels)) if len(labels) <= 7 else ROW
    visible = max(1, available // height)
    first = max(0, min(selected - visible + 1, len(labels) - visible))
    y = HEADER + 8
    for i in range(first, min(first + visible, len(labels))):
        if i in groups:
            draw.line((left, y + 7, end, y + 7), fill=RULE)
            y += 14
        focused = selected == i
        if focused:
            draw.rectangle((left, y, end - 1, y + height - 1), fill=FOCUS)
            draw.rectangle((left, y, left + 5, y + height - 1), fill=RED)
        mid = y + height // 2
        x, right = left + 16, end - 16
        if i == warning:
            image.alpha_composite(_asset("icons/warning.png").resize((24, 24)), (x, mid - 12))
            x += 34
        if i == checked:
            draw.line([(right - 20, mid), (right - 14, mid + 6), (right - 2, mid - 7)], fill=WHITE, width=3)
            right -= 34
        elif branches:
            draw.line([(right - 8, mid - 6), (right - 2, mid), (right - 8, mid + 6)],
                      fill=WHITE if focused else GRAY, width=2)
            right -= 24
        if values and values[i]:
            value, face = fit(values[i], 304 if layout.wide else 255, 21 if layout.wide else 20)
            draw.text((right, mid), value, font=face, anchor="rm", fill=WHITE if focused else GRAY)
            right -= round(face.getlength(value)) + 15
        points = min(24 if layout.wide else 23, height - 6)
        if private:
            line(draw, x, mid, labels[i], right - x, points, bold=focused)
        else:
            mask = _label_mask(labels[i], right - x, points, focused)
            draw.bitmap((x, mid - ROW // 2), mask, fill=WHITE)
        y += height
    if len(labels) > visible:
        length = FOOTER - HEADER - 16 - reserved
        start = HEADER + 8
        bar = end + 10
        draw.line((bar, start, bar, start + length), width=3, fill=RULE)
        draw.line((bar, start + length * first // len(labels),
                   bar, start + length * (first + visible) // len(labels)), width=3, fill=GRAY)
    if highlights and selected == highlights.row:
        _draw_highlights(draw, highlights, y, layout)
    elif note:
        paragraph(draw, note, (left + 16, FOOTER - 89, layout.content - 32, 84), 21)
    return pixels(image, size)


def _draw_ethernet(draw, x, y):
    draw.rounded_rectangle((x, y, x + 23, y + 17), radius=3, fill="#c8c8c8")
    draw.rectangle((x + 3, y + 3, x + 20, y + 11), fill="black")
    draw.rectangle((x + 8, y + 12, x + 15, y + 14), fill="black")
    for dx in (5, 9, 13, 17):
        draw.rectangle((x + dx, y + 3, x + dx + 1, y + 7), fill="#ffce49")


def _draw_usb(draw, x, y):
    ink = "#c8c8c8"
    draw.line((x, y - 4, x, y + 8), fill=ink, width=2)
    draw.polygon([(x, y - 11), (x - 4, y - 4), (x + 4, y - 4)], fill=ink)
    draw.line([(x, y + 5), (x - 7, y), (x - 7, y - 2)], fill=ink, width=2)
    draw.ellipse((x - 9, y - 6, x - 5, y - 2), fill=ink)
    draw.line([(x, y + 2), (x + 7, y - 3), (x + 7, y - 5)], fill=ink, width=2)
    draw.rectangle((x + 5, y - 8, x + 9, y - 4), fill=ink)
    draw.ellipse((x - 3, y + 5, x + 3, y + 11), fill=ink)


def transfer_page(message, translate, *, name, version, usb, count, filename):
    """Keep the filename and pending count separate from the scanner identity."""
    layout = Layout(PANEL_SIZE)
    image, draw = page(layout, name, version_space=True)
    if version:
        line(draw, layout.logo - 20, 35, version, 126, 16, color=GRAY, anchor="rm")
    screen = SCREEN_DEFINITIONS["storage-error" if filename else message]
    symbol = _asset("icons/" + screen["icon_name"])
    image.alpha_composite(symbol, ((layout.width - symbol.width) // 2, 112 if filename else 148))
    line(draw, layout.center, 244 if filename else 282, translate(screen["title_key"]),
         layout.content, 38, bold=True, anchor="mm")
    if filename:
        line(draw, layout.center, 302, filename, layout.content, 22, color=GRAY, anchor="mm")
    if usb:
        _draw_usb(draw, layout.margin + 12, 452)
    else:
        _draw_ethernet(draw, layout.margin, 443)
    label = "…"
    if count:
        label = translate("transfer.one-waiting") if count == 1 else translate("transfer.waiting", count=count)
    line(draw, layout.margin + 34, 452, label, layout.content - 34, 19, color=GRAY)
    return np.asarray(image)


def transfer(overlay, label, *, size, usb, on_page=False, warning=False):
    image = Image.fromarray(overlay.copy(), "RGBA") if overlay is not None else Image.new("RGBA", size)
    draw = ImageDraw.Draw(image)
    face = font(20)
    if on_page:
        # Keep the queue visible without covering the page title or the controls.
        layout = Layout(size)
        x = layout.logo if len(label) < 8 else layout.logo - 158
        draw.rectangle((x, 0, layout.width - 1, HEADER - 1), fill=BLACK)
        if usb:
            _draw_usb(draw, x + 12, 35)
        else:
            _draw_ethernet(draw, x, 26)
        right = layout.right
        if warning:
            image.alpha_composite(_asset("icons/warning.png").resize((24, 24)), (right - 24, 23))
            right -= 32
        line(draw, x + 34, 35, label, right - 34 - x, 19)
        return np.asarray(image)
    left, top, right, bottom = draw.textbbox((0, 0), label, font=face)
    # Keep the icon still when the ellipsis changes to a single digit.
    width = max(20, right - left)
    x = max(8, size[0] - 12 - width - 32)
    draw.rounded_rectangle((x - 7, 0, size[0] - 6, 27), radius=5, fill=(0, 0, 0, 175))
    if usb:
        _draw_usb(draw, x + 12, 13)
    else:
        _draw_ethernet(draw, x, 5)
    text_x = x + 32 + (width - right - left) // 2
    draw.text((text_x, 14 - (top + bottom) // 2), label, font=face, fill="#c8c8c8")
    return np.asarray(image)


def scan(base_overlay, *, size, fps, resolution, shutter, locked, flat, version, status_page, usb=None,
         notice="", usb_notice=None):
    if base_overlay is not None:
        base_img = Image.fromarray(base_overlay.copy(), "RGBA")
    else:
        base_img = Image.new("RGBA", size, (0, 0, 0, 0))
    if fps is not None:
        draw = ImageDraw.Draw(base_img)
        width = round(font(20).getlength(fps))
        draw.rounded_rectangle((12, size[1] - 42, 32 + width, size[1] - 12), radius=4, fill=(0, 0, 0, 175))
        draw.text((22, size[1] - 27), fps, anchor="lm", fill=WHITE, font=font(20))
    if status_page:
        # Status pages reserve the bottom left for capture information.
        draw = ImageDraw.Draw(base_img)
        layout = Layout(size)
        if usb_notice:
            title, hint = usb_notice
            compact = status_page == "no-usb3-drive"
            y = 84 if compact else 98
            line(draw, layout.center, y, title, layout.content, 20 if compact else 23,
                 bold=True, color="#ffc36b", anchor="mm")
            line(draw, layout.center, y + (23 if compact else 29), hint, layout.content,
                 18 if compact else 20, color=WHITE, anchor="mm")
        x = layout.margin
        if usb is not None:
            if usb:
                _draw_usb(draw, x + 10, 452)
            else:
                _draw_ethernet(draw, x, 443)
            x += 34
        for text in (resolution, shutter):
            if text:
                line(draw, x, 452, text, 94, 18)
                x += round(font(18).getlength(text)) + 14
        if shutter and locked:
            _draw_padlock(draw, x, 443)
            x += 25
        if shutter and flat:
            line(draw, x, 452, "FFC ✓", 67, 17, color="#76eb90")
        if version:
            line(draw, layout.logo - 20, 35, version, 126, 16, color=GRAY, anchor="rm")
        if notice:
            y = 388 if status_page == "insert-film" else 308
            line(draw, layout.center, y, notice, layout.content - 18, 22, color="#b0cfe4", anchor="mm")
    return np.array(base_img, dtype=np.uint8)


class Panel:
    """Shared 800 × 480 canvas. The middle 640 pixels share the camera coordinates."""

    def __init__(self, pixels=None):
        self.pixels = pixels if pixels is not None else np.zeros((480, 800, 4), dtype=np.uint8)
        self.left = self.pixels[:, :80]
        self.center = self.pixels[:, 80:720]
        self.right = self.pixels[:, 720:]
        if pixels is None:
            self.left[:, :, 3] = self.right[:, :, 3] = 255


def _destination_icon(usb):
    image = Image.new("RGBA", (80, 48), BLACK)
    draw = ImageDraw.Draw(image)
    if usb:
        _draw_usb(draw, 40, 28)
    else:
        _draw_ethernet(draw, 28, 19)
    return np.asarray(image)


def _count_label(label):
    image = Image.new("RGBA", (80, 32), BLACK)
    if label:
        line(ImageDraw.Draw(image), 40, 15, label, 76, 22, bold=True, anchor="mm")
    return np.asarray(image)


class ScanPanel(Panel):
    """Keep scan progress clear of the film and redraw each margin independently."""

    def __init__(self, *, usb):
        super().__init__()
        self.pending = None
        self.right[:48] = _destination_icon(usb)

    def set_fps(self, label):
        image = Image.new("RGBA", (80, 80), BLACK)
        draw = ImageDraw.Draw(image)
        line(draw, 40, 32, label.removesuffix(" fps"), 76, 25, bold=True, anchor="mm")
        line(draw, 40, 58, "fps", 76, 18, color=GRAY, anchor="mm")
        self.left[:80] = np.asarray(image)

    def update_pending(self, count):
        if count == self.pending:
            return False
        self.pending = count
        self.right[48:80] = _count_label(str(count) if count is not None else "")
        return True


class PreviewPanel(Panel):
    def __init__(self, text, *, locked, hint, flat, empty_gate):
        super().__init__()
        self.histogram = None
        image = Image.new("RGBA", (80, 480), "black")
        draw = ImageDraw.Draw(image)
        short = font(14).getlength(text) <= 74
        if short:
            label, face = fit(text, 74, 19, True, minimum=14)
            draw.text((40, 27), label, font=face, fill=WHITE, anchor="mm")
        if locked:
            _draw_padlock(draw, 33, 45)
        if flat:
            y = 86 if locked else 56
            draw.text((29, y), "FFC", font=font(16, True), fill="#76eb90", anchor="mm")
            draw.line([(51, y), (56, y + 5), (66, y - 5)], fill="#76eb90", width=3)
        self.left[:] = np.asarray(image)
        # Temporary instructions still need the width of the camera area.
        if hint or empty_gate or not short:
            self.center[:] = preview("" if short else text, size=(640, 480), locked=False,
                                     hint=hint, flat=False, empty_gate=empty_gate)

    def show_transfer(self, label, usb):
        self.left[390:438] = _destination_icon(usb)
        self.left[438:470] = _count_label(label)

    def update_histogram(self, plot):
        if plot is self.histogram:
            return False
        if plot is None:
            self.right[:] = (0, 0, 0, 255)
        else:
            pixels = vertical_histogram(*plot.samples, font=font(18, True))
            if np.array_equal(self.right, pixels):
                self.histogram = plot
                return False
            self.right[:] = pixels
        self.histogram = plot
        return True


def preview(text, *, size, locked, hint, flat, empty_gate):
    image = Image.new("RGBA", size)
    draw = ImageDraw.Draw(image)
    face = font(16)
    label_width = round(draw.textlength(text, font=face))
    content_width = label_width + (20 if locked else 0)
    if hint:
        hint_offset = content_width + (16 if text else 0)
        before, bulb, after = hint.partition("💡")
        bulb_width = 15 if bulb else 0
        before_width = round(draw.textlength(before, font=face))
        content_width = hint_offset + before_width + bulb_width + round(draw.textlength(after, font=face))
    width = max(92, content_width + 20)
    if text or hint:
        draw.rounded_rectangle((12, 12, 12 + width, 39), radius=5, fill=(0, 0, 0, 175))
    x = 12 + (width - content_width) // 2
    draw.text((x, 25), text, font=face, anchor="lm", fill="white")
    if locked:
        _draw_padlock(draw, x + label_width + 6, 17)
    if hint:
        hint_x = x + hint_offset
        draw.text((hint_x, 25), before, font=face, anchor="lm", fill="white")
        if bulb:
            _draw_lightbulb(draw, hint_x + before_width, 16)
            draw.text((hint_x + before_width + bulb_width, 25), after, font=face, anchor="lm", fill="white")
    if flat:
        _draw_flat_badge(image, 43)
    elif empty_gate is not None:
        right = 32 + round(draw.textlength(empty_gate, font=face))
        draw.rounded_rectangle((12, 43, right, 70), radius=5, fill=(0, 0, 0, 175))
        draw.text((22, 56), empty_gate, font=face, anchor="lm", fill="white")
    return np.array(image)
