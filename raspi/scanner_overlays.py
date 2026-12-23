"""Render the scanner's screens and badges as RGBA arrays."""

from functools import lru_cache
import logging
import os

import numpy as np
from PIL import Image, ImageDraw, ImageFont


SCREEN_DEFINITIONS = {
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
    "target-dir-does-not-exist": {
        "icon_name": "warning.png",
        "title_key": "screen.target-dir-does-not-exist.title",
        "description_key": "screen.target-dir-does-not-exist.description",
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
}

_icon_cache = {}
_LOGO_SCALE = 0.8  # Display the logo at 80% of its original size


def get_logo_height() -> int:
    """Get the scaled height of the logo if it exists, otherwise return 0."""
    logo_path = "controller-screens/logo.png"
    if not os.path.exists(logo_path):
        return 0
    try:
        logo = Image.open(logo_path)
        return round(logo.size[1] * _LOGO_SCALE)
    except Exception:
        return 0


def _stamp_logo(base_img: Image.Image) -> Image.Image:
    """Stamp a logo onto the base image if logo.png exists in controller-screens/.

    The logo is scaled to _LOGO_SCALE and placed at the top center.
    If the logo doesn't exist, the image is returned unchanged.
    """
    logo_path = "controller-screens/logo.png"
    if not os.path.exists(logo_path):
        return base_img

    try:
        logo = Image.open(logo_path).convert("RGBA")
        new_w = round(logo.size[0] * _LOGO_SCALE)
        new_h = round(logo.size[1] * _LOGO_SCALE)
        logo = logo.resize((new_w, new_h), Image.LANCZOS)
        x = (base_img.size[0] - new_w) // 2  # Center horizontally
        y = 0  # At the very top
        base_img.paste(logo, (x, y), logo)
    except Exception as e:
        logging.warning(f"Failed to stamp logo: {e}")

    return base_img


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
    try:
        font = ImageFont.truetype("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf", 16)
    except OSError:
        font = ImageFont.load_default()
    green = "#76eb90"
    draw.rounded_rectangle((12, y, 104, y + 27), radius=5, fill=(0, 0, 0, 175))
    draw.text((33, y + 13), "FFC", font=font, anchor="lm", fill=green)
    draw.line([(70, y + 13), (75, y + 18), (85, y + 8)], fill=green, width=3)


def _draw_text_badge(base_img, text: str, position: str, y_offset: int = 0, *, size, locked=False):
    draw = ImageDraw.Draw(base_img)
    font = None
    try:
        font = ImageFont.truetype("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf", 20)
    except OSError:
        font = ImageFont.load_default()
    if hasattr(draw, "textbbox"):
        bbox = draw.textbbox((0, 0), text, font=font)
        text_w, text_h = bbox[2] - bbox[0], bbox[3] - bbox[1]
    else:
        text_w, text_h = draw.textsize(text, font=font)
    pad = 0
    margin = 12
    if locked:
        text_w += 20
    if position == "bottom-right":
        x = max(0, size[0] - text_w - margin)
    elif position == "bottom-center":
        x = max(0, (size[0] - text_w) // 2)
    elif position == "top-right":
        x = max(0, size[0] - text_w - margin)
    elif position == "top-left":
        x = margin
    else:
        x = margin
    if position == "top-left" or position == "top-right":
        y = y_offset  # Start at actual top, no margin
    else:
        y = max(0, size[1] - text_h - margin)
    draw.rectangle(
        (x - pad, y - pad, x + text_w + pad, y + text_h + pad),
        fill=(0, 0, 0, 160),
    )
    draw.text((x, y), text, font=font, fill=(160, 160, 160, 255))
    if locked:
        _draw_padlock(draw, x + text_w - 14, y + 3)


def status(message, translate, *, size):
    screen = SCREEN_DEFINITIONS.get(message)
    if screen:
        title = translate(screen["title_key"])
        description = translate(screen["description_key"]) if "description_key" in screen else None
        icon_name = screen.get("icon_name")
    else:
        logging.warning("No screen definition for '%s'", message)
        title = message.replace("-", " ").title()
        description = icon_name = None
    if size is None:
        return None

    base = Image.new("RGBA", size, (0, 0, 0, 255))
    draw = ImageDraw.Draw(base)

    has_description = description is not None and description.strip()
    title_size = 36 if has_description else 48

    try:
        title_font = ImageFont.truetype("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf", title_size)
    except OSError:
        title_font = ImageFont.load_default()
    try:
        desc_font = ImageFont.truetype("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf", 22)
    except OSError:
        desc_font = ImageFont.load_default()

    logo_height = get_logo_height()
    w, h = size

    icon_img = None
    if icon_name:
        icon_img = _icon_cache.get(icon_name)
        if icon_img is None:
            icon_path = os.path.join("controller-screens", "icons", icon_name)
            if os.path.exists(icon_path):
                try:
                    icon_img = Image.open(icon_path).convert("RGBA")
                    _icon_cache[icon_name] = icon_img
                except Exception:
                    pass

    def _text_block_height(text, font):
        lines = text.split("\n")
        total = 0
        for line in lines:
            if hasattr(draw, "textbbox"):
                bbox = draw.textbbox((0, 0), line or " ", font=font)
                total += bbox[3] - bbox[1]
            else:
                total += draw.textsize(line or " ", font=font)[1]
        total += 6 * max(0, len(lines) - 1)
        return total

    icon_h = icon_img.size[1] if icon_img else 0
    icon_gap = 35 if icon_img else 0
    title_gap = 20
    desc_gap = 25

    title_h = _text_block_height(title, title_font)
    desc_h = _text_block_height(description, desc_font) if has_description else 0

    content_h = icon_h + (icon_gap > 0) * icon_gap + title_h + (desc_h > 0) * (desc_gap + desc_h)
    available = h - logo_height - 10
    start_y = logo_height + 10 + max(0, (available - content_h) // 2)

    y = start_y

    if icon_img:
        icon_x = (w - icon_img.size[0]) // 2
        base.paste(icon_img, (icon_x, y), icon_img)
        y += icon_h + title_gap

    title_lines = title.split("\n")
    for line in title_lines:
        if hasattr(draw, "textbbox"):
            bbox = draw.textbbox((0, 0), line, font=title_font)
            tw, th = bbox[2] - bbox[0], bbox[3] - bbox[1]
        else:
            tw, th = draw.textsize(line, font=title_font)
        tx = (w - tw) // 2
        draw.text((tx, y), line, font=title_font, fill=(255, 255, 255, 255))
        y += th + 6

    if has_description:
        y += desc_gap - 6
        desc_lines = description.split("\n")
        for line in desc_lines:
            if hasattr(draw, "textbbox"):
                bbox = draw.textbbox((0, 0), line or " ", font=desc_font)
                tw, th = bbox[2] - bbox[0], bbox[3] - bbox[1]
            else:
                tw, th = draw.textsize(line or " ", font=desc_font)
            tx = (w - tw) // 2
            draw.text((tx, y), line, font=desc_font, fill=(200, 200, 200, 255))
            y += th + 6

    base = _stamp_logo(base)

    rgba = np.array(base, dtype=np.uint8)
    rgba[..., 3] = 255
    return rgba


def rgb565(rgba):
    """Pack an overlay for the Pi's 16-bit console before the camera takes over."""
    red, green, blue = rgba[:, :, :3].astype(np.uint16).transpose(2, 0, 1)
    pixels = ((red >> 3) << 11) | ((green >> 2) << 5) | (blue >> 3)
    return pixels.astype("<u2", copy=False).tobytes()


def pairing(label, identifier, code, translate, *, size):
    """Draw the private HDMI page without saving the code in the overlay cache."""
    w, h = size
    scale = min(w / 640, h / 480)
    base = Image.new("RGBA", size, "black")
    draw = ImageDraw.Draw(base)

    def line(text, y, points, *, x=.5, bold=False, color="white"):
        filename = "DejaVuSans-Bold.ttf" if bold else "DejaVuSans.ttf"
        try:
            font = ImageFont.truetype("/usr/share/fonts/truetype/dejavu/" + filename,
                                      max(12, round(points * scale)))
        except OSError:
            font = _menu_font(max(12, round(points * scale)))
        while len(text) > 1 and draw.textlength(text, font=font) > .91 * w:
            text = text[:-2] + "…"
        left, top, right, bottom = draw.textbbox((0, 0), text, font=font)
        draw.text((round(x*w - (left+right)/2), round(y*h - (top+bottom)/2)),
                  text, font=font, fill=color)

    line(label, .13, 36, bold=True)
    line(identifier, .22, 23, color="#B5BBC4")
    line(translate("pairing.code-title"), .385, 27, color="#F1C677")
    line(code[:3] + " " + code[3:], .545, 102, bold=True)
    line(translate("pairing.code-hint"), .745, 23, color="#D6DBE2")
    line(translate("btn.back"), .94, 24, x=.2875)
    return np.array(base, dtype=np.uint8)


def update(lines, *, size, footer_left=None, footer_right=None, button_labels=None, scroll_offset=0):
    if size is None:
        return None
    base = Image.new("RGBA", size, (0, 0, 0, 255))
    draw = ImageDraw.Draw(base)
    try:
        text_font = ImageFont.truetype("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf", 28)
    except OSError:
        text_font = ImageFont.load_default()

    def _measure_mixed(text: str):
        width = 0
        height = 0
        for ch in text:
            if hasattr(draw, "textbbox"):
                bbox = draw.textbbox((0, 0), ch, font=text_font)
                w, h = bbox[2] - bbox[0], bbox[3] - bbox[1]
            else:
                w, h = draw.textsize(ch, font=text_font)
            width += w
            height = max(height, h)
        return width, height

    def _draw_mixed(text: str, x: int, y: int):
        for ch in text:
            draw.text((x, y), ch, font=text_font, fill=(255, 255, 255, 255))
            if hasattr(draw, "textbbox"):
                bbox = draw.textbbox((0, 0), ch, font=text_font)
                x += bbox[2] - bbox[0]
            else:
                x += draw.textsize(ch, font=text_font)[0]

    # Get logo height to avoid overlapping
    logo_height = get_logo_height()
    logo_margin = 10  # Small margin below logo

    # Calculate button label area height if labels are provided
    button_area_height = 0
    if button_labels:
        try:
            label_font = ImageFont.truetype("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf", 24)
        except OSError:
            label_font = ImageFont.load_default()
        if hasattr(draw, "textbbox"):
            bbox = draw.textbbox((0, 0), "Test", font=label_font)
            button_area_height = (bbox[3] - bbox[1]) + 20  # Add padding
        else:
            button_area_height = draw.textsize("Test", font=label_font)[1] + 20

    metrics = []
    for line in lines:
        line_w, line_h = _measure_mixed(line)
        metrics.append((line, line_w, line_h))
    spacing = 10
    total_height = sum(h for _, _, h in metrics) + spacing * (len(metrics) - 1)

    # Calculate available height: screen - logo - button labels - footer space
    footer_space = 40 if (footer_left or footer_right) else 0
    available_height = size[1] - logo_height - logo_margin - button_area_height - footer_space

    # Calculate how many lines fit on screen
    if not metrics:
        visible_metrics = []
    else:
        # Estimate lines that fit (using average line height)
        avg_line_height = total_height / len(metrics) if metrics else 0
        if avg_line_height > 0:
            max_visible_lines = int(available_height / (avg_line_height + spacing))
        else:
            max_visible_lines = len(metrics)

        # Clamp scroll_offset
        max_scroll = max(0, len(metrics) - max_visible_lines)
        scroll_offset = max(0, min(scroll_offset, max_scroll))

        # Determine which lines to render
        visible_metrics = metrics[scroll_offset:]

    # Start y position below logo
    start_y = logo_height + logo_margin
    y = start_y
    for line, w, h in visible_metrics:
        # Only draw if it fits in available space
        if y + h <= size[1] - button_area_height - footer_space:
            x = max(0, (size[0] - w) // 2)
            _draw_mixed(line, x, y)
            y += h + spacing
        else:
            break  # Stop if we've run out of space

    if footer_left or footer_right:
        margin = 16
        footer_h = 0
        if footer_left:
            _, h = _measure_mixed(footer_left)
            footer_h = max(footer_h, h)
        if footer_right:
            _, h = _measure_mixed(footer_right)
            footer_h = max(footer_h, h)
        footer_y = max(0, size[1] - footer_h - margin)
        if footer_left:
            footer_left_x = int(size[0] * 9 / 16)
            _draw_mixed(footer_left, footer_left_x, footer_y)
        if footer_right:
            footer_right_w, _ = _measure_mixed(footer_right)
            footer_right_x = max(0, size[0] - footer_right_w)
            _draw_mixed(footer_right, footer_right_x, footer_y)

    # Draw button labels at the bottom
    if button_labels:
        try:
            label_font = ImageFont.truetype("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf", 24)
        except OSError:
            label_font = ImageFont.load_default()
        # Make slots 15% smaller and center them
        slot_width = (size[0] / 6) * 0.85
        total_width = slot_width * 6
        start_x = (size[0] - total_width) / 2
        label_y = size[1] - button_area_height + 10
        for slot in range(1, 7):  # Slots 1-6
            if slot in button_labels:
                label_text = button_labels[slot]
                # Center the label in its slot
                if hasattr(draw, "textbbox"):
                    bbox = draw.textbbox((0, 0), label_text, font=label_font)
                    label_w = bbox[2] - bbox[0]
                else:
                    label_w = draw.textsize(label_text, font=label_font)[0]
                label_x = start_x + (slot - 1) * slot_width + (slot_width - label_w) / 2
                draw.text((label_x, label_y), label_text, font=label_font, fill=(255, 255, 255, 255))

    # Stamp logo before converting to numpy
    base = _stamp_logo(base)

    rgba = np.array(base, dtype=np.uint8)
    rgba[..., 3] = 255
    return rgba


@lru_cache(maxsize=3)
def _menu_font(size, symbols=False):
    name = "noto/NotoSansSymbols2-Regular.ttf" if symbols else "dejavu/DejaVuSans.ttf"
    try:
        return ImageFont.truetype("/usr/share/fonts/truetype/" + name, size)
    except OSError:
        return ImageFont.load_default()


@lru_cache(maxsize=256)
def _menu_glyph(ch):
    # Reuse the same mask on both sides of the highlight. Never cache a menu page.
    font = _menu_font(28, ch in "⏪⏩⏺⏹")
    left, top, right, bottom = font.getbbox(ch)
    mask = Image.new("L", (right - left, bottom - top))
    if mask.width and mask.height:
        ImageDraw.Draw(mask).text((-left, -top), ch, font=font, fill=255)
    return left, top, mask


def menu(lines, *, size, button_labels=None, scroll_offset=0, highlighted_line=None):
    """Build a left-aligned menu overlay with optional button labels at the bottom.

    button_labels: dict with keys 2-6 (slot numbers) mapping to label text.
                   For example: {2: "Back", 3: "Up", 5: "Down", 6: "OK"}
    scroll_offset: Number of lines to skip from the top (for scrolling)
    """
    if size is None:
        return None
    base = Image.new("RGBA", size, (0, 0, 0, 255))
    draw = ImageDraw.Draw(base)
    label_font = _menu_font(24)

    def _draw_mixed(text: str, x: int, y: int, fill=(255, 255, 255, 255)):
        for ch in text:
            left, top, mask = _menu_glyph(ch)
            if mask.width and mask.height:
                draw.bitmap((x + left, y + top), mask, fill=fill)
            x += mask.width

    # Get logo height to avoid overlapping
    logo_height = get_logo_height()
    logo_margin = 10  # Small margin below logo

    # Calculate button label area height if labels are provided
    button_area_height = 0
    if button_labels:
        # Measure label height
        if hasattr(draw, "textbbox"):
            bbox = draw.textbbox((0, 0), "Test", font=label_font)
            button_area_height = (bbox[3] - bbox[1]) + 20  # Add padding
        else:
            button_area_height = draw.textsize("Test", font=label_font)[1] + 20

    metrics = [(line, max((_menu_glyph(ch)[2].height for ch in line), default=0)) for line in lines]
    spacing = 20
    total_height = sum(h for _, h in metrics) + spacing * (len(metrics) - 1)

    # Calculate available height: screen - logo - button labels
    available_height = size[1] - logo_height - logo_margin - button_area_height

    # Start y position below logo
    start_y = logo_height + logo_margin

    # Calculate how many lines fit on screen
    if not metrics:
        visible_metrics = []
        visible_lines = 0
    else:
        # Estimate lines that fit (using average line height)
        avg_line_height = total_height / len(metrics) if metrics else 0
        if avg_line_height > 0:
            max_visible_lines = int(available_height / (avg_line_height + spacing))
        else:
            max_visible_lines = len(metrics)

        # Clamp scroll_offset
        max_scroll = max(0, len(metrics) - max_visible_lines)
        scroll_offset = max(0, min(scroll_offset, max_scroll))

        # Determine which lines to render
        visible_metrics = metrics[scroll_offset:]
        visible_lines = len(visible_metrics)

    # Vertical padding around each row (top and bottom of highlight rect)
    row_pad_top = 8
    row_pad_bottom = 14  # Extra for descenders

    # Draw visible lines starting below logo
    y = start_y
    left_margin = 20  # Left margin for menu alignment
    for render_idx, (line, h) in enumerate(visible_metrics):
        # Only draw if it fits in available space
        if y + h <= size[1] - button_area_height:
            abs_line_idx = scroll_offset + render_idx
            if highlighted_line is not None and abs_line_idx == highlighted_line:
                draw.rectangle((0, y - row_pad_top, size[0], y + h + row_pad_bottom), fill=(140, 140, 140, 255))
                _draw_mixed(line, left_margin, y, fill=(0, 0, 0, 255))
            else:
                _draw_mixed(line, left_margin, y)
            y += h + spacing
        else:
            break  # Stop if we've run out of space

    # Draw button labels at the bottom
    if button_labels:
        # Make slots 15% smaller and center them
        slot_width = (size[0] / 6) * 0.85
        total_width = slot_width * 6
        start_x = (size[0] - total_width) / 2
        label_y = size[1] - button_area_height + 10
        for slot in range(1, 7):  # Slots 1-6
            if slot in button_labels:
                label_text = button_labels[slot]
                # Center the label in its slot
                if hasattr(draw, "textbbox"):
                    bbox = draw.textbbox((0, 0), label_text, font=label_font)
                    label_w = bbox[2] - bbox[0]
                else:
                    label_w = draw.textsize(label_text, font=label_font)[0]
                label_x = start_x + (slot - 1) * slot_width + (slot_width - label_w) / 2
                draw.text((label_x, label_y), label_text, font=label_font, fill=(255, 255, 255, 255))

    # Stamp logo before converting to numpy
    base = _stamp_logo(base)

    rgba = np.array(base, dtype=np.uint8)
    rgba[..., 3] = 255
    return rgba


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


def transfer(overlay, label, *, size, usb):
    image = Image.fromarray(overlay.copy(), "RGBA") if overlay is not None else Image.new("RGBA", size)
    draw = ImageDraw.Draw(image)
    try:
        font = ImageFont.truetype("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf", 20)
    except OSError:
        font = ImageFont.load_default()
    left, top, right, bottom = draw.textbbox((0, 0), label, font=font)
    # Keep the icon still when the ellipsis changes to a single digit.
    width = max(20, right - left)
    x = max(8, size[0] - 12 - width - 32)
    draw.rounded_rectangle((x - 7, 0, size[0] - 6, 27), radius=5, fill=(0, 0, 0, 175))
    if usb:
        _draw_usb(draw, x + 12, 13)
    else:
        _draw_ethernet(draw, x, 5)
    text_x = x + 32 + (width - right - left) // 2
    draw.text((text_x, 14 - (top + bottom) // 2), label, font=font, fill="#c8c8c8")
    return np.asarray(image)


def scan(base_overlay, *, size, fps, resolution, shutter, locked, flat, version, show_logo):
    if base_overlay is not None:
        base_img = Image.fromarray(base_overlay.copy(), "RGBA")
    else:
        base_img = Image.new("RGBA", size, (0, 0, 0, 0))
    if fps is not None:
        _draw_text_badge(base_img, fps, "bottom-left", size=size)
    # Draw resolution label and shutter speed in top-left, stacked vertically
    top_left_y_offset = 0
    if resolution:
        # Calculate actual badge height for proper spacing
        try:
            font = ImageFont.truetype("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf", 20)
        except OSError:
            font = ImageFont.load_default()
        draw = ImageDraw.Draw(base_img)
        if hasattr(draw, "textbbox"):
            bbox = draw.textbbox((0, 0), resolution, font=font)
            text_h = bbox[3] - bbox[1]
        else:
            text_h = draw.textsize(resolution, font=font)[1]
        badge_height = text_h  # No padding, just text height
        _draw_text_badge(base_img, resolution, "top-left", top_left_y_offset, size=size)
        # Offset for next badge: text height + 1/4 character height spacing
        spacing = int(text_h * 0.25)  # 1/4 of character height
        top_left_y_offset = badge_height + spacing
    if shutter is not None:
        _draw_text_badge(base_img, shutter, "top-left", top_left_y_offset, size=size, locked=locked)
        if flat:
            _draw_flat_badge(base_img, top_left_y_offset + 25)
    if version:
        _draw_text_badge(base_img, version, "top-right", size=size)
    if show_logo:
        base_img = _stamp_logo(base_img)
    return np.array(base_img, dtype=np.uint8)


def preview(text, *, size, locked, hint, flat, empty_gate):
    image = Image.new("RGBA", size)
    draw = ImageDraw.Draw(image)
    try:
        font = ImageFont.truetype("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf", 16)
    except OSError:
        font = ImageFont.load_default()
    label_width = round(draw.textlength(text, font=font))
    content_width = label_width + (20 if locked else 0)
    if hint:
        hint_offset = content_width + 16
        before, bulb, after = hint.partition("💡")
        bulb_width = 15 if bulb else 0
        before_width = round(draw.textlength(before, font=font))
        content_width = hint_offset + before_width + bulb_width + round(draw.textlength(after, font=font))
    width = max(92, content_width + 20)
    draw.rounded_rectangle((12, 12, 12 + width, 39), radius=5, fill=(0, 0, 0, 175))
    x = 12 + (width - content_width) // 2
    draw.text((x, 25), text, font=font, anchor="lm", fill="white")
    if locked:
        _draw_padlock(draw, x + label_width + 6, 17)
    if hint:
        hint_x = x + hint_offset
        draw.text((hint_x, 25), before, font=font, anchor="lm", fill="white")
        if bulb:
            _draw_lightbulb(draw, hint_x + before_width, 16)
            draw.text((hint_x + before_width + bulb_width, 25), after, font=font, anchor="lm", fill="white")
    if flat:
        _draw_flat_badge(image, 43)
    elif empty_gate is not None:
        right = 32 + round(draw.textlength(empty_gate, font=font))
        draw.rounded_rectangle((12, 43, right, 70), radius=5, fill=(0, 0, 0, 175))
        draw.text((22, 56), empty_gate, font=font, anchor="lm", fill="white")
    return np.array(image)
