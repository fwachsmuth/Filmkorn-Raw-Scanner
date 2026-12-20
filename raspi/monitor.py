"""Scanner display and optional controls. Only the HTTP threads encode images."""

import base64
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import io
import json
import logging
import os
from pathlib import Path
import secrets
import threading
import time

import numpy as np
from PIL import Image


KEY_FILE = Path("/run/filmkorn-monitor.key")
CONTROL_FILE = Path("/run/filmkorn-control.key")

# ControlButton values in scan-controller.ino. The menu bit prevents a late
# navigation press from moving film after someone exits settings at the panel.
BUTTONS = {"zoom": 1, "lamp": 2, "reverse": 3, "back": 4, "stop": 5,
           "step": 6, "forward": 7, "scan": 8, "exposure": 9, "settings": 10,
           "keep": 11, "release": 12}
MENU_BIT = 0x40


class Controls:
    """Pass one fresh action to the scanner loop. HTTP threads never touch I²C."""

    def __init__(self):
        self.enabled = self.ready = False
        self.local_only = False
        self._lock = threading.Lock()
        self._tickets = {}
        self._pending = None
        self._run = None
        self._renewed = 0

    def ticket(self, context):
        with self._lock:
            ticket = secrets.token_hex(12)
            if len(self._tickets) >= 20:
                del self._tickets[next(iter(self._tickets))]
            self._tickets[ticket] = (time.monotonic(), context)
            return ticket

    def press(self, name, ticket, context, run=None):
        if not self.ready or name not in BUTTONS:
            return False
        code = BUTTONS[name]
        with self._lock:
            now = time.monotonic()
            mode = context[0]
            if name in ("stop", "release"):
                if name == "release" and (not run or run != self._run):
                    # A quick second tap can reach us before the start request.
                    self._tickets.pop(run, None)
                    return True
                self._run = None
                self._tickets.clear()
                if name == "stop" and mode == "Menu":
                    code |= MENU_BIT
            else:
                issued, previous = self._tickets.pop(ticket, (0, None))
                if previous != context or now - issued > 1 or self._pending:
                    return False
                if mode == "Menu":
                    if name not in ("reverse", "back", "step", "forward"):
                        return False
                    if name == "forward" and self.local_only:
                        return False
                    code |= MENU_BIT
                elif mode not in ("Preview", "Status"):
                    return False
                elif name in ("reverse", "forward"):
                    # Only the tab that started this run may keep it alive.
                    if run != ticket or (self._run and now - self._renewed < 1):
                        return False
                    self._run = ticket
                    self._renewed = now
                elif name == "keep":
                    if not run or run != self._run or now - self._renewed >= 1:
                        return False
                    self._renewed = now
            self._pending = (code, now, context)
            return True

    def take(self, context, stop_only=False):
        if self._pending is None:
            return None
        with self._lock:
            if not self._pending:
                return None
            code, when, previous = self._pending
            if stop_only and code != BUTTONS["stop"]:
                return None
            self._pending = None
            if not self.ready:
                return None
            if code not in (BUTTONS["stop"], BUTTONS["release"]):
                if context != previous or time.monotonic() - when > 0.45:
                    return None
            return code


def _image(pixels, kind):
    if pixels is None:
        return None
    if kind == "jpeg":
        import simplejpeg
        data = simplejpeg.encode_jpeg(pixels, quality=80, colorspace="RGBX", colorsubsampling="420")
    else:
        stream = io.BytesIO()
        Image.fromarray(pixels).save(stream, "PNG", compress_level=1)
        data = stream.getvalue()
    return f"data:image/{kind};base64," + base64.b64encode(data).decode("ascii")


class Monitor:
    def __init__(self):
        self.until = self.next_frame = 0
        self.frame = None
        self.overlay = None
        self.mode = "Starting"
        self._lock = threading.Lock()
        self._cached = {}
        self.controls = Controls()
        self.context = (self.mode, 0, 0)
        self._menu_page = None

    def screen(self, overlay=None, mode="Preview", menu_page=None):
        # The scanner replaces each overlay and never paints into a published array.
        if mode != self.mode:
            self.frame = None
            self.next_frame = 0
        self.overlay = overlay
        if mode != self.mode or mode == "Menu":
            # A redraw changes the ticket. Entering a different menu also
            # cancels any arrow taps still waiting in the browser.
            _, revision, page = self.context
            if mode != self.mode or menu_page != self._menu_page:
                page += 1
            self._menu_page = menu_page
            self.context = (mode, revision + 1, page)
        self.mode = mode

    def capture(self, request):
        now = time.monotonic()
        if now >= self.until or now < self.next_frame or self.mode not in ("Preview", "Scanning"):
            return
        # During scans the DNG writer already selects one stationary frame per shot.
        # A second timer here would drop alternate frames just above 2 fps.
        if self.mode == "Preview":
            self.next_frame = now + 0.2
        try:
            # make_array copies the display buffer before Picamera2 reuses it.
            self.frame = request.make_array("main")
        except Exception:
            self.until = 0
            logging.exception("Could not copy the monitor preview")

    def snapshot(self, versions, control=False):
        # Only HTTP readers take this lock. A slow viewer never holds up a scan.
        with self._lock:
            self.until = time.monotonic() + 1
            context = self.context
            mode, revision, page = context
            result = {"mode": mode}
            if control and self.controls.ready:
                result["ticket"] = self.controls.ticket(context)
                result["localOnly"] = self.controls.local_only
                if mode == "Menu":
                    result.update(menuPage=page, menuRevision=revision)
            for kind, pixels in (("jpeg", self.frame), ("png", self.overlay)):
                previous, version, data = self._cached.get(kind, (None, "-", None))
                # The scanner redraws the same shutter and rounded fps badges on each shot.
                if (kind == "png" and mode == "Scanning" and previous is not pixels
                        and np.array_equal(previous, pixels)):
                    self._cached[kind] = (pixels, version, data)
                elif previous is not pixels:
                    version = secrets.token_hex(8)
                    data = _image(pixels, kind)
                    self._cached[kind] = (pixels, version, data)
                result[kind + "Id"] = version
                if versions.get(kind) != version:
                    result[kind] = data
            return json.dumps(result).encode()


class Server(ThreadingHTTPServer):
    def __init__(self, address, monitor, key, control_key=None):
        self.monitor = monitor
        self.auth = "Bearer " + key
        self.control_auth = "Bearer " + control_key if control_key and control_key != key else None
        monitor.controls.enabled = bool(self.control_auth)
        self.page = Path(__file__).with_name("monitor.html").read_bytes()
        self.slots = threading.BoundedSemaphore(6)
        super().__init__(address, Handler)

    def process_request(self, request, address):
        if not self.slots.acquire(False):
            self.shutdown_request(request)
            return
        super().process_request(request, address)

    def process_request_thread(self, *args):
        try:
            super().process_request_thread(*args)
        finally:
            self.slots.release()


class Handler(BaseHTTPRequestHandler):
    timeout = 3

    def log_message(self, *args):
        pass

    def authorized(self, expected):
        return bool(expected) and secrets.compare_digest(
            self.headers.get("Authorization", "").encode(), expected.encode())

    def do_POST(self):
        if self.path != "/press" or not self.authorized(self.server.control_auth):
            self.reply(403)
            return
        monitor = self.server.monitor
        ok = monitor.controls.press(self.headers.get("X-Button"), self.headers.get("X-Ticket"),
                                    monitor.context, self.headers.get("X-Run"))
        self.reply(202 if ok else 409)

    def reply(self, status, content=b"", mime="text/plain"):
        self.send_response(status)
        self.send_header("Content-Type", mime)
        self.send_header("Cache-Control", "no-store")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Content-Security-Policy", "default-src 'none'; script-src 'unsafe-inline'; "
                         "style-src 'unsafe-inline'; img-src data:; connect-src 'self'; frame-ancestors 'none'")
        self.send_header("Content-Length", str(len(content)))
        self.end_headers()
        self.wfile.write(content)

    def do_GET(self):
        if self.path == "/":
            self.reply(200, self.server.page, "text/html; charset=utf-8")
        elif self.path != "/view":
            self.reply(404)
        elif not (self.authorized(self.server.auth) or self.authorized(self.server.control_auth)):
            self.reply(401)
        else:
            versions = {k: self.headers.get("X-" + k) for k in ("jpeg", "png")}
            control = self.authorized(self.server.control_auth)
            self.reply(200, self.server.monitor.snapshot(versions, control), "application/json")


def start(monitor):
    if not KEY_FILE.exists():
        return
    try:
        key = KEY_FILE.read_text().strip()
        if len(key) != 64 or not all(c in "0123456789abcdef" for c in key):
            raise ValueError("Invalid monitor key")
        control = CONTROL_FILE.read_text().strip() if CONTROL_FILE.exists() else None
        if control and (len(control) != 64 or not all(c in "0123456789abcdef" for c in control)):
            logging.warning("Invalid control key. Monitor is read-only.")
            control = None
        server = Server(("0.0.0.0", 8777), monitor, key, control)

        def serve():
            os.nice(10)  # On Linux this affects only this thread and its children.
            server.serve_forever()

        threading.Thread(target=serve, name="monitor", daemon=True).start()
        logging.info("Monitor listening on port 8777")
    except Exception:
        logging.exception("Could not start the monitor")
