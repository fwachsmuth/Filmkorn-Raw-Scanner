"""Read-only scanner display. Only the HTTP threads encode images."""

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

    def screen(self, overlay=None, mode="Preview"):
        # The scanner replaces each overlay and never paints into a published array.
        if mode != self.mode:
            self.frame = None
            self.next_frame = 0
        self.mode = mode
        self.overlay = overlay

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

    def snapshot(self, versions):
        # Only HTTP readers take this lock. A slow viewer never holds up a scan.
        with self._lock:
            self.until = time.monotonic() + 1
            mode = self.mode
            result = {"mode": mode}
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
    def __init__(self, address, monitor, key):
        self.monitor = monitor
        self.auth = "Bearer " + key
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
        elif not secrets.compare_digest(self.headers.get("Authorization", "").encode(),
                                        self.server.auth.encode()):
            self.reply(401)
        else:
            versions = {k: self.headers.get("X-" + k) for k in ("jpeg", "png")}
            self.reply(200, self.server.monitor.snapshot(versions), "application/json")


def start(monitor):
    if not KEY_FILE.exists():
        return
    try:
        key = KEY_FILE.read_text().strip()
        if len(key) != 64 or not all(c in "0123456789abcdef" for c in key):
            raise ValueError("Invalid monitor key")
        server = Server(("0.0.0.0", 8777), monitor, key)

        def serve():
            os.nice(10)  # On Linux this affects only this thread and its children.
            server.serve_forever()

        threading.Thread(target=serve, name="monitor", daemon=True).start()
        logging.info("Read-only monitor listening on port 8777")
    except Exception:
        logging.exception("Could not start the monitor")
