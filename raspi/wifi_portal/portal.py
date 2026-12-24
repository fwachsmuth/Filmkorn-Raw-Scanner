#!/usr/bin/python3
"""Run a single physical Wi-Fi setup session and supervise its access point."""

import fcntl
from http.server import BaseHTTPRequestHandler, HTTPServer
import ipaddress
import json
import os
from pathlib import Path
import re
import secrets
import select
import socket
import subprocess
import sys
import time

if __package__:
    from . import network
else:
    import network


ROOT = Path(__file__).resolve().parent
RUNTIME = network.STATE.parent
ADDRESS = network.ADDRESS
ORIGIN = "http://" + ADDRESS
SUBNET = ipaddress.ip_network(ADDRESS + "/24", strict=False)


class Setup:
    def __init__(self, networks):
        self.networks = networks
        self.token = secrets.token_hex(24)
        self.deadline = time.monotonic() + 300
        self.selection = None

    def choose(self, token, data):
        if (self.selection is not None or time.monotonic() >= self.deadline
                or token != self.token or not isinstance(data, dict)):
            return False
        ssid = data.get("ssid")
        network = next((net for net in self.networks if net["ssid"] == ssid), None)
        password = data.get("password")
        if (not network or not isinstance(password, str)
                or network["open"] != (password == "")
                or any(c in password for c in "\n\r\0")):
            return False
        self.selection = (ssid, password)
        return True


class Handler(BaseHTTPRequestHandler):
    timeout = 3

    def log_message(self, *_):
        # A request path or a malformed request can contain user input.
        pass

    def reply(self, body, content_type, status=200):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.headers.get("Host") != ADDRESS or self.path not in ("/", "/scan", "/logo.png"):
            self.send_response(302)
            self.send_header("Location", ORIGIN + "/")
            self.end_headers()
        elif self.path == "/":
            page = (ROOT / "templates/index.html").read_text()
            theme = (ROOT.parent / "controller-screens/theme.css").read_text()
            page = page.replace("/* scanner theme */", theme)
            self.reply(page.replace("__SESSION__", self.server.setup.token).encode(), "text/html; charset=utf-8")
        elif self.path == "/logo.png":
            self.reply((ROOT.parent / "controller-screens/logo.png").read_bytes(), "image/png")
        else:
            self.reply(json.dumps(self.server.setup.networks).encode(), "application/json")

    def do_POST(self):
        try:
            length = int(self.headers.get("Content-Length", "0"))
            if (self.path != "/connect" or self.headers.get("Host") != ADDRESS
                    or self.headers.get("Origin", ORIGIN) != ORIGIN or not 1 <= length <= 2048
                    or self.headers.get_content_type() != "application/json"
                    or not self.server.setup.choose(self.headers.get("X-Filmkorn-Session"),
                                                    json.loads(self.rfile.read(length)))):
                raise ValueError()
        except (ValueError, RecursionError):
            self.reply(b'{"success":false}', "application/json", 400)
            return
        self.reply(b'{"success":true}', "application/json")


class Portal(HTTPServer):
    def server_bind(self):
        self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_BINDTODEVICE, network.DEVICE.encode() + b"\0")
        # A browser can open a spare connection before sending its captive
        # portal probe. Let Linux wait for data so the probe can go first.
        self.socket.setsockopt(socket.IPPROTO_TCP, socket.TCP_DEFER_ACCEPT, 10)
        super().server_bind()

    def verify_request(self, request, client):
        return ipaddress.ip_address(client[0]) in SUBNET


def hostapd(name, password):
    if not re.fullmatch("Filmkorn [A-F0-9]{4}", name) or not re.fullmatch("[A-HJ-NP-Z2-9]{12}", password):
        raise ValueError("Invalid setup credentials")
    return f"""interface={network.DEVICE}
driver=nl80211
ssid={name}
hw_mode=g
channel=7
wpa=2
wpa_key_mgmt=WPA-PSK
rsn_pairwise=CCMP
wpa_passphrase={password}
ap_isolate=1
max_num_sta=1
"""


def configure(state, name, password):
    setup = Setup(network.scan())
    if not setup.networks:
        raise RuntimeError("No networks found")
    config = RUNTIME / (state["session"] + ".conf")
    ready = RUNTIME / (state["session"] + ".ready")
    config.write_text(hostapd(name, password))
    network.start_ap(state)
    children = []
    try:
        # Keep both daemons in the setup unit. They cannot outlive a timeout.
        radio = subprocess.Popen(["hostapd", config], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        children.append(radio)
        for _ in range(40):
            if radio.poll() is not None:
                sys.exit("Wi-Fi setup could not start hostapd")
            if network.ap_ready(name):
                break
            time.sleep(.15)
        else:
            sys.exit("Wi-Fi radio did not enter access point mode")
        # Answer other record types (including AAAA and HTTPS) locally with
        # no data. There is no upstream DNS server on the setup network.
        children.append(subprocess.Popen(
            ["dnsmasq", "--keep-in-foreground", "--conf-file=", "--pid-file=",
             "--interface=" + network.DEVICE, "--except-interface=lo", "--bind-interfaces",
             "--no-resolv", "--no-hosts", "--local=/#/", "--address=/#/" + ADDRESS, "--leasefile-ro",
             "--dhcp-range=192.168.4.10,192.168.4.100,255.255.255.0,5m"],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL))
        # One request at a time. Stop accepting requests before changing the interface.
        with Portal((ADDRESS, 80), Handler) as server:
            server.setup = setup
            server.timeout = 0.5
            time.sleep(.5)
            next_check = 0
            while setup.selection is None:
                now = time.monotonic()
                if now >= setup.deadline or any(p.poll() is not None for p in children):
                    sys.exit("The setup network stopped")
                if now >= next_check:
                    if not network.ap_ready(name):
                        sys.exit("Wi-Fi radio left access point mode")
                    if not next_check:
                        ready.touch()
                    next_check = now + 3
                server.handle_request()
    finally:
        ready.unlink(missing_ok=True)
        for process in reversed(children):
            process.terminate()
            try:
                process.wait(timeout=2)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=2)
        config.unlink(missing_ok=True)
    time.sleep(0.3)
    network.stop_ap(state)
    return setup.selection


def serve(session):
    path = RUNTIME / session
    settings = json.loads(path.read_text())
    path.unlink()
    state = network.snapshot(session)
    if "ssid" in settings:
        ssid, password = settings["ssid"], None
    else:
        ssid, password = configure(state, settings["name"], settings["password"])
    network.connect(state, ssid, password)
    (RUNTIME / (session + ".result")).write_text(json.dumps(ssid))


def supervise(session):
    # The scanner holds the input pipe open. EOF covers Back, sleep and crashes,
    # including a cancellation that arrives before systemctl starts the unit.
    path = RUNTIME / session
    result = RUNTIME / (session + ".result")
    ready = RUNTIME / (session + ".ready")
    unit = f"filmkorn-wifi@{session}.service"
    settings = sys.stdin.readline(2048)
    if not settings.endswith("\n"):
        return False
    path.write_text(settings)
    try:
        child = subprocess.Popen(["systemctl", "start", unit], stdin=subprocess.DEVNULL)
        deadline = time.monotonic() + 310
        notified = False
        while child.poll() is None:
            if not notified and ready.exists():
                print("READY", flush=True)
                notified = True
            if select.select([sys.stdin], [], [], 0.25)[0] or time.monotonic() >= deadline:
                # A stop can race the initial start request. Wait for the
                # start job and its cleanup before releasing the setup lock.
                try:
                    for _ in range(3):
                        subprocess.run(["systemctl", "stop", "--no-block", unit], timeout=5)
                        if child.poll() is not None:
                            break
                        time.sleep(0.25)
                    subprocess.run(["systemctl", "stop", unit], timeout=50)
                    child.wait(timeout=5)
                finally:
                    if child.poll() is None:
                        child.kill()
                        child.wait(timeout=2)
                return False
        if child.returncode:
            return False
        print(result.read_text())
        return True
    finally:
        path.unlink(missing_ok=True)
        result.unlink(missing_ok=True)


def restore(session):
    (RUNTIME / session).unlink(missing_ok=True)
    (RUNTIME / (session + ".ready")).unlink(missing_ok=True)
    (RUNTIME / (session + ".conf")).unlink(missing_ok=True)
    network.restore(session)


def main(action, session=""):
    if os.geteuid() != 0 or (action != "reset" and not re.fullmatch("[0-9a-f]{32}", session)):
        raise ValueError("Invalid Wi-Fi setup request")
    os.umask(0o077)
    RUNTIME.mkdir(mode=0o700, exist_ok=True)
    if action == "serve":
        serve(session)
    elif action == "restore":
        restore(session)
    elif action in ("start", "reset"):
        with (RUNTIME / "lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            if network.STATE.exists():
                restore(json.loads(network.STATE.read_text())["session"])
            if action == "reset":
                network.forget_all()
            elif not supervise(session):
                sys.exit(1)
    else:
        raise ValueError("Unknown Wi-Fi action")


if __name__ == "__main__":
    try:
        main(*sys.argv[1:])
    except Exception as error:
        sys.exit(f"Wi-Fi setup failed ({type(error).__name__})")
