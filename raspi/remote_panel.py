"""Private HDMI screens for remote access and Wi-Fi setup."""

import json
import logging
import socket
import subprocess

import numpy as np
from PIL import Image

import monitor
import scanner_overlays as ui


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


def _setup_page(title, qr, buttons, size):
    layout = ui.Layout(size)
    image, draw = ui.page(layout, title, buttons, private=True)
    # Keep whole QR modules and the four-module white border intact.
    cx, cy = (198, 248) if layout.wide else (175, 233)
    image.paste(qr, (cx - qr.width // 2, cy - qr.height // 2))
    x = 430 if layout.wide else 344
    return image, draw, x, layout.right - x


def wifi_setup_overlay(name, password, translate, *, size=ui.CAMERA_SIZE):
    """Render the scanner hotspot and its manual fallback for HDMI only."""
    qr = _qr_code(f"WIFI:T:WPA;S:{name};P:{password};;")
    image, draw, x, width = _setup_page(translate("wifi.title"), qr, {2: translate("btn.back")}, size)
    ui.line(draw, x, 118, name, width, 27, bold=True)
    ui.line(draw, x, 163, translate("wifi.portal-password"), width, 19, color=ui.GRAY)
    ui.line(draw, x, 194, password, width, 24, bold=True)
    ui.paragraph(draw, translate("wifi.portal-hint"), (x, 219, width, 130), 20)
    ui.line(draw, x, 375, "http://192.168.4.1", width, 22, bold=True)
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

    def render(self, translate, *, size=ui.CAMERA_SIZE):
        title = translate("menu.item.remote")
        buttons = {2: translate("btn.back")}
        if self.page == "options":
            buttons.update({3: translate("btn.up"), 5: translate("btn.down"), 6: translate("btn.ok")})
            actions = [translate("remote." + key) for key in ("keep", "new", "off")]
            return ui.menu(title, actions, selected=self.selection, size=size, private=True,
                           note=translate("remote.revoke"), button_labels=buttons)
        if self.page == "code":
            buttons[6] = translate("remote.options")
            image, draw, x, width = _setup_page(title, self.qr, buttons, size)
            ui.line(draw, x, 126, translate("remote.heading"), width, 26, bold=True)
            ui.paragraph(draw, translate("remote.scan"), (x, 156, width, 175), 20)
            ui.paragraph(draw, translate("remote.private"), (x, 342, width, 62), 19, color=ui.WHITE)
            return np.array(image)
        return ui.update([title, translate("remote." + self.page)], size=size,
                         button_labels=buttons, private=True)
