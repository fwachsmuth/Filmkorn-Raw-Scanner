"""Private HDMI screens for remote access and Wi-Fi setup."""

import json
import logging
import socket
import subprocess
import textwrap

import numpy as np
from PIL import Image, ImageDraw, ImageFont

import monitor


def _host():
    # Keep phone access independent of the wired pairing name.
    try:
        result = subprocess.run(["ip", "-j", "-4", "addr", "show", "up", "scope", "global"],
                                check=True, capture_output=True, timeout=2)
        links = json.loads(result.stdout)
        for interface in ("wlan0", "eth0"):
            for link in links:
                if link["ifname"] == interface and link["addr_info"]:
                    return link["addr_info"][0]["local"]
    except (OSError, subprocess.SubprocessError, ValueError, KeyError):
        pass
    return socket.gethostname().split(".")[0] + ".local"


def _qr_image(key):
    return _qr_code(f"http://{_host()}:{monitor.ADDRESS[1]}/#remote={key}")


def _qr_code(text):
    # Project Nayuki's qrcodegen 1.8.0 is bundled for offline scanner updates.
    from vendor.qrcodegen import QrCode

    code = QrCode.encode_text(text, QrCode.Ecc.MEDIUM)
    size = code.get_size()
    pixels = np.full((size + 8, size + 8), 255, dtype=np.uint8)
    for y in range(size):
        for x in range(size):
            if code.get_module(x, y):
                pixels[y + 4, x + 4] = 0
    # Keep four white modules on each side and scale in whole pixels.
    side = (310 // len(pixels)) * len(pixels)
    return Image.fromarray(pixels).resize((side, side), Image.Resampling.NEAREST)


def _font(size):
    try:
        return ImageFont.truetype("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf", size)
    except OSError:
        return ImageFont.load_default(size=size)


def wifi_setup_overlay(name, password, translate):
    """Render the scanner hotspot and its manual fallback for HDMI only."""
    # The scanner generates the network name and password from letters, digits,
    # spaces and hyphens, so neither field needs escaping in the Wi-Fi payload.
    qr = _qr_code(f"WIFI:T:WPA;S:{name};P:{password};;")
    image = Image.new("RGBA", (640, 480), "#0c111b")
    draw = ImageDraw.Draw(image)
    draw.text((320, 38), translate("wifi.portal-connect"), anchor="mm", font=_font(28), fill="white")
    image.paste(qr, (175 - qr.width // 2, 233 - qr.height // 2))

    def line(y, text, size, color="white"):
        font = _font(size)
        while size > 14 and draw.textlength(text, font=font) > 280:
            size -= 1
            font = _font(size)
        draw.text((480, y), text, anchor="mm", font=font, fill=color)

    line(111, name, 28)
    line(161, translate("wifi.portal-password"), 19)
    line(196, password, 27, "#ffce78")
    draw.multiline_text((480, 284), translate("wifi.portal-hint"), anchor="mm", align="center",
                        spacing=6, font=_font(19), fill="white")
    line(367, "http://192.168.4.1", 22)
    draw.line((20, 415, 620, 415), fill="#41689a")
    draw.text((185, 445), translate("btn.back"), anchor="mm", font=_font(19), fill="white")
    return np.array(image)


class RemotePanel:
    def __init__(self, display):
        self.display = display
        self.selection = 0
        self.qr = None
        try:
            key = monitor._read_key(monitor.SAVED_CONTROL)
            if not key:
                key = monitor.change_control(display, True)
            elif not display.server or display.server.control_auth != "Bearer " + key:
                raise RuntimeError("The saved remote link is unavailable")
            self.qr = _qr_image(key)
            self.page = "code"
        except Exception:
            logging.exception("Could not display the remote code")
            self.page = "error"

    def move(self, delta):
        if self.page == "options":
            self.selection = (self.selection + delta) % 3

    def confirm(self):
        if self.page == "code":
            self.page = "options"
            self.selection = 0
        elif self.page == "options" and self.selection == 0:
            self.page = "code"
        elif self.page == "options":
            try:
                key = monitor.change_control(self.display, self.selection == 1)
                self.qr = _qr_image(key) if key else None
                self.page = "code" if key else "disabled"
            except Exception:
                logging.exception("Could not change remote access")
                self.page = "error"

    def render(self, translate):
        # The HDMI preview is 640 × 480. Never put this image in the overlay cache.
        image = Image.new("RGBA", (640, 480), "#0c111b")
        draw = ImageDraw.Draw(image)
        title, body, small = _font(28), _font(22), _font(19)
        draw.text((320, 38), translate("menu.item.remote"), anchor="mm", font=title, fill="white")
        labels = {2: "btn.back"}
        if self.page == "code":
            image.paste(self.qr, (175 - self.qr.width // 2, 233 - self.qr.height // 2))
            lines = textwrap.fill(translate("remote.scan"), 23)
            draw.multiline_text((480, 208), lines, anchor="mm", font=body, fill="white",
                                align="center", spacing=7)
            draw.text((480, 352), translate("remote.private"), anchor="mm", font=small, fill="#ffce78")
            labels[6] = "remote.options"
        elif self.page == "options":
            draw.multiline_text((320, 115), textwrap.fill(translate("remote.revoke"), 45),
                                anchor="mm", font=body, fill="#ffce78", align="center", spacing=7)
            for i, action in enumerate(("remote.keep", "remote.new", "remote.off")):
                y = 206 + i * 68
                if self.selection == i:
                    draw.rounded_rectangle((54, y - 28, 586, y + 28), radius=6, fill="#20528c")
                draw.text((320, y), translate(action), anchor="mm", font=body, fill="white")
            labels.update({3: "btn.up", 5: "btn.down", 6: "btn.ok"})
        else:
            lines = textwrap.fill(translate("remote." + self.page), 42)
            draw.multiline_text((320, 222), lines, anchor="mm", font=body, fill="white",
                                align="center", spacing=10)
        draw.line((20, 415, 620, 415), fill="#41689a")
        for slot, label in labels.items():
            draw.text((320 + (slot - 3.5) * 90, 445), translate(label), anchor="mm", font=small, fill="white")
        return np.array(image)
