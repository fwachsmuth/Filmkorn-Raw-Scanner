"""Scanner display and optional controls. Only the HTTP threads encode images."""

import base64
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import io
import json
import logging
import os
from pathlib import Path
import secrets
import tempfile
import threading
import time

import numpy as np
from PIL import Image


KEY_FILE = Path("/run/filmkorn-monitor.key")
CONTROL_FILE = Path("/run/filmkorn-control.key")
SAVED_CONTROL = Path.home() / ".config" / "filmkorn" / "remote.key"
ADDRESS = ("0.0.0.0", 8777)
PRIVATE_SCREEN = "Remote setup"
PAIRING_SCREEN = "Pair on the scanner"
WIFI_SCREEN = "Set up Wi-Fi on the scanner"
SSH_SCREEN = "Temporary SSH access"
PRIVATE_SCREENS = (PRIVATE_SCREEN, PAIRING_SCREEN, WIFI_SCREEN, SSH_SCREEN)

# ControlButton values in scan-controller.ino. The menu bit prevents a late
# navigation press from moving film after someone exits settings at the panel.
BUTTONS = {"zoom": 1, "lamp": 2, "reverse": 3, "back": 4, "stop": 5,
           "step": 6, "forward": 7, "scan": 8, "exposure": 9, "settings": 10,
           "keep": 11, "release": 12}
MENU_BIT = 0x40
STOP_CODES = (BUTTONS["stop"], BUTTONS["stop"] | MENU_BIT)


class FrameDownload:
    def __init__(self, kind, context):
        self.kind = kind
        self.context = context
        self.created = time.monotonic()
        self.done = threading.Event()
        self.data = None


class Controls:
    """Pass one fresh action to the scanner loop. HTTP threads never touch I²C."""

    def __init__(self):
        self.enabled = self._ready = self.suspended = False
        self.local_only = False
        self._lock = threading.Lock()
        self._tickets = {}
        self._pending = None
        self._wake = None
        self._download = None
        self._run = None
        self._renewed = 0

    @property
    def ready(self):
        return self._ready and not self.suspended

    @property
    def stop_only(self):
        return self._ready and self.suspended

    @ready.setter
    def ready(self, value):
        self._ready = value

    def reset(self):
        with self._lock:
            self._tickets.clear()
            self._pending = self._wake = self._run = None
            self._cancel_download()

    def suspend(self):
        # Keep a pending Stop even when a page transition fails.
        with self._lock:
            self.suspended = True
            self._tickets.clear()
            self._run = None
            if self._pending and self._pending[0] not in STOP_CODES:
                self._pending = None
            self._cancel_download()

    def _cancel_download(self):
        if self._download:
            self._download.done.set()
            self._download = None

    def request_frame(self, kind, ticket, context):
        with self._lock:
            now = time.monotonic()
            if (not self.ready or context[0] != "Preview" or kind not in ("jpg", "2k", "4k")
                    or not self._redeem(ticket, context, now) or self._pending or self._download
                    or (self._run and now - self._renewed < 1)):
                return None
            self._download = FrameDownload(kind, context)
            return self._download

    def pending_frame(self, context):
        if self._download is None:
            return None
        with self._lock:
            job = self._download
            if job and (job.context != context or time.monotonic() - job.created > 1):
                self._cancel_download()
                return None
            return job

    def finish_frame(self, job, data=None):
        with self._lock:
            if job is self._download:
                job.data = data
                self._download = None
                job.done.set()

    def ticket(self, context):
        with self._lock:
            ticket = secrets.token_hex(12)
            if len(self._tickets) >= 20:
                del self._tickets[next(iter(self._tickets))]
            self._tickets[ticket] = (time.monotonic(), context)
            return ticket

    def _redeem(self, ticket, context, now):
        issued, previous = self._tickets.pop(ticket, (0, None))
        return previous == context and now - issued <= 1

    def take_wake(self, context):
        with self._lock:
            if self._wake is None:
                return False
            when, previous = self._wake
            self._wake = None
            # While waiting for a USB drive the Pi polls once a second.
            return self.enabled and previous == context and time.monotonic() - when <= 1.5

    def press(self, name, ticket, context, run=None):
        with self._lock:
            now = time.monotonic()
            mode = context[0]
            if mode == "Asleep":
                # The Pi handles wake separately from ordinary remote buttons.
                if name != "wake" or not self.enabled or not self._redeem(ticket, context, now):
                    return False
                self._wake = (now, context)
                return True
            if mode in PRIVATE_SCREENS or not self._ready or name not in BUTTONS:
                return False
            if self.suspended and name not in ("stop", "release"):
                return False
            code = BUTTONS[name]
            if name in ("stop", "release"):
                if name == "release" and (not run or run != self._run):
                    # A quick second tap can reach us before the start request.
                    self._tickets.pop(run, None)
                    return True
                self._run = None
                self._cancel_download()
                self._tickets.clear()
                if name == "stop" and mode == "Menu":
                    code |= MENU_BIT
            else:
                if not self._redeem(ticket, context, now) or self._pending or self._download:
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
            urgent = code in STOP_CODES or code == BUTTONS["release"]
            if stop_only and code not in STOP_CODES:
                return None
            self._pending = None
            if not self._ready or (self.suspended and not urgent):
                return None
            if not urgent:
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
        self.advances = 0
        self.overlay = None
        self.name = "Filmkorn"
        self.label_mtime = None
        self.mode = "Starting"
        self._lock = threading.Lock()
        self._cached = {}
        self.controls = Controls()
        self.server = None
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

    @property
    def watching(self):
        return time.monotonic() < self.until

    def capture(self, request, *, pixels=None):
        now = time.monotonic()
        context = self.context
        mode = context[0]
        if now >= self.until or now < self.next_frame or mode not in ("Preview", "Scanning"):
            return
        # During scans the DNG writer already selects one stationary frame per shot.
        # A second timer here would drop alternate frames just above 2 fps.
        if mode == "Preview":
            self.next_frame = now + 0.2
        elif pixels is not None:
            return  # The scan started while the camera was drawing a preview.
        try:
            # RAW preview already has the clean RGBX buffer mapped. Focus views
            # and saved scan frames come straight from the camera request.
            frame = pixels.copy() if pixels is not None else request.make_array("main")
            if context is self.context:
                self.frame = frame
        except Exception:
            self.until = 0
            logging.exception("Could not copy the monitor preview")

    def snapshot(self, versions, control=False):
        # Only HTTP readers take this lock. A slow viewer never holds up a scan.
        with self._lock:
            self.until = time.monotonic() + 1
            context = self.context
            mode, revision, page = context
            result = {"mode": mode, "advances": self.advances, "name": self.name}
            if self.server:
                result["pageVersion"] = self.server.page_version
            if control and mode == "Asleep" and self.controls.enabled:
                result["wakeTicket"] = self.controls.ticket(context)
            elif control and self.controls.stop_only and mode not in PRIVATE_SCREENS:
                result["stopOnly"] = True
            elif control and self.controls.ready and mode not in PRIVATE_SCREENS:
                result["ticket"] = self.controls.ticket(context)
                result["localOnly"] = self.controls.local_only
                if mode == "Menu":
                    result.update(menuPage=page, menuRevision=revision)
            for kind, pixels in (("jpeg", self.frame), ("png", self.overlay)):
                previous, version, data = self._cached.get(kind, (None, "-", None))
                # Reuse the encoded badge if a redraw produced the same pixels.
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


def _browser_strings():
    shared = {"menu.item.remote", "menu.item.ssh", "btn.back", "btn.up", "btn.down", "btn.ok"}
    languages = {}
    for path in sorted(Path(__file__).with_name("locales").glob("*.json")):
        try:
            messages = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            logging.exception("Could not load monitor translations from %s", path)
            continue
        languages[path.stem] = {key.removeprefix("monitor."): value for key, value in messages.items()
                                if key.startswith("monitor.") or key in shared}
    # Keep translated text inside the inline script, even if it contains </script>.
    return json.dumps(languages, ensure_ascii=False).replace("<", r"\u003c").encode()


class Server(ThreadingHTTPServer):
    def __init__(self, address, monitor, key, control_key=None):
        self.monitor = monitor
        self.access = threading.Lock()
        self.auth = "Bearer " + key if key else None
        self.control_auth = "Bearer " + control_key if control_key and control_key != key else None
        page = Path(__file__).with_name("monitor.html").read_bytes()
        assets = Path(__file__).with_name("controller-screens")
        self.logo = (assets / "logo.png").read_bytes()
        page = page.replace(b"/* scanner theme */", (assets / "theme.css").read_bytes())
        page = page.replace(b"__MONITOR_STRINGS__", _browser_strings())
        self.click = Path(__file__).with_name("click.wav").read_bytes()
        self.page_version = hashlib.sha256(page + self.click).hexdigest()[:16]
        self.page = page.replace(b"__PAGE_VERSION__", self.page_version.encode())
        self.icon = Path(__file__).with_name("decoder-icon.png").read_bytes()
        self.slots = threading.BoundedSemaphore(6)
        self.download = threading.Lock()
        super().__init__(address, Handler)
        monitor.controls.enabled = bool(self.control_auth)
        monitor.server = self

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
        monitor = self.server.monitor
        if self.path == "/frame":
            self.send_frame()
            return
        with self.server.access:
            if self.path != "/press" or not self.authorized(self.server.control_auth):
                status = 403
            elif monitor.context[0] in PRIVATE_SCREENS:
                status = 409
            else:
                ok = monitor.controls.press(self.headers.get("X-Button"), self.headers.get("X-Ticket"),
                                            monitor.context, self.headers.get("X-Run"))
                status = 202 if ok else 409
        self.reply(status)

    def send_frame(self):
        monitor = self.server.monitor
        if not self.authorized(self.server.control_auth):
            return self.reply(403)
        if not self.server.download.acquire(False):
            return self.reply(409)
        try:
            with self.server.access:
                if not self.authorized(self.server.control_auth):
                    return self.reply(403)
                kind = self.headers.get("X-Format")
                job = monitor.controls.request_frame(kind, self.headers.get("X-Ticket"), monitor.context)
            if not job:
                return self.reply(409)
            if not job.done.wait(15):
                monitor.controls.finish_frame(job)
                return self.reply(504)
            if not job.data or not self.authorized(self.server.control_auth):
                return self.reply(409)
            # A slow phone must not block other requests, especially Stop.
            self.connection.settimeout(45)
            mime = "image/jpeg" if kind == "jpg" else "image/x-adobe-dng"
            suffix = "jpg" if kind == "jpg" else kind + ".dng"
            self.reply(200, job.data, mime, time.strftime("Filmkorn-%Y%m%d-%H%M%S.") + suffix)
        except (BrokenPipeError, ConnectionResetError, TimeoutError):
            pass
        finally:
            self.server.download.release()

    def reply(self, status, content=b"", mime="text/plain", filename=None):
        self.send_response(status)
        self.send_header("Content-Type", mime)
        if filename:
            self.send_header("Content-Disposition", f'attachment; filename="{filename}"')
        self.send_header("Cache-Control", "max-age=86400" if mime == "image/png" else "no-store")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Content-Security-Policy", "default-src 'none'; script-src 'unsafe-inline'; "
                         "style-src 'unsafe-inline'; img-src 'self' data:; connect-src 'self'; frame-ancestors 'none'")
        self.send_header("Content-Length", str(len(content)))
        self.end_headers()
        self.wfile.write(content)

    def do_GET(self):
        if self.path == "/":
            self.reply(200, self.server.page, "text/html; charset=utf-8")
        elif self.path == "/logo.png":
            self.reply(200, self.server.logo, "image/png")
        elif self.path == "/apple-touch-icon.png":
            self.reply(200, self.server.icon, "image/png")
        elif self.path not in ("/view", "/click.wav"):
            self.reply(404)
        elif not (self.authorized(self.server.auth) or self.authorized(self.server.control_auth)):
            self.reply(401)
        elif self.path == "/click.wav":
            self.reply(200, self.server.click, "audio/wav")
        else:
            versions = {k: self.headers.get("X-" + k) for k in ("jpeg", "png")}
            control = self.authorized(self.server.control_auth)
            self.reply(200, self.server.monitor.snapshot(versions, control), "application/json")


def _read_key(path):
    if not path.exists():
        return None
    key = path.read_text(encoding="ascii", errors="replace").strip()
    if len(key) == 64 and all(c in "0123456789abcdef" for c in key):
        return key
    if key:
        logging.warning("Ignoring invalid key in %s", path)
    return None


def _listen(monitor, viewer, control):
    server = Server(ADDRESS, monitor, viewer, control)

    def serve():
        os.nice(10)  # Only the HTTP thread and its children on Linux.
        server.serve_forever(poll_interval=0.1)

    threading.Thread(target=serve, name="monitor", daemon=True).start()
    logging.info("Monitor listening on port %d", server.server_port)
    return server


def start(monitor):
    try:
        viewer = _read_key(KEY_FILE)
        control = _read_key(SAVED_CONTROL)
        if viewer and not SAVED_CONTROL.exists():
            control = _read_key(CONTROL_FILE)  # Temporary trial link, valid only this boot.
        if viewer or control:
            _listen(monitor, viewer, control)
    except Exception:
        logging.exception("Could not start the monitor")


def _save_control(key, factory_reset):
    # The /run files may belong to a directory only root can write. Invalidate
    # the trial key in place so it cannot return on the next service restart.
    if CONTROL_FILE.exists():
        CONTROL_FILE.write_bytes(b"")
    if factory_reset and KEY_FILE.exists():
        KEY_FILE.write_bytes(b"")
    if not key:
        SAVED_CONTROL.unlink(missing_ok=True)
        return
    SAVED_CONTROL.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=SAVED_CONTROL.parent) as temp:
        path = Path(temp) / "key"
        with path.open("xb") as f:
            os.fchmod(f.fileno(), 0o600)
            f.write(key.encode("ascii"))
            f.flush()
            os.fsync(f.fileno())
        path.replace(SAVED_CONTROL)


def change_control(monitor, enable, *, factory_reset=False):
    """Only the physical panel can enable, rotate or revoke the private link."""
    key = secrets.token_hex(32) if enable else None
    server = monitor.server
    if not server:
        if not key:
            _save_control(None, factory_reset)
            return
        server = _listen(monitor, None, None)
    try:
        with server.access:
            _save_control(key, factory_reset)
            if factory_reset:
                server.auth = None
            server.control_auth = "Bearer " + key if key else None
            monitor.controls.enabled = monitor.controls.ready = bool(key)
            monitor.controls.reset()
    finally:
        if not server.auth and not server.control_auth:
            server.shutdown()
            server.server_close()
            monitor.server = None
    return key
