"""One SSH login requested at the scanner's physical controls."""

import ipaddress
import json
from pathlib import Path
import secrets
import socket
import subprocess
import time

from pairing import manage


def endpoint():
    links = json.loads(manage._run("ip", "-j", "-4", "addr", "show", "up"))
    for interface in ("eth0", "wlan0"):
        for link in links:
            if link["ifname"] != interface or "LOWER_UP" not in link["flags"]:
                continue
            for entry in link["addr_info"]:
                if entry["scope"] in ("global", "link"):
                    return interface, str(ipaddress.IPv4Address(entry["local"]))
    return None


class Access:
    def __init__(self):
        self.hostname = socket.gethostname()
        self.session = None
        self.interface = self.address = self.command = self.fingerprint = ""
        self.connected = False
        self.error = ""
        self.retry_at = None

    def start(self):
        """Return the password only for the initial HDMI render."""
        target = endpoint()
        if not target:
            self.error = "ssh.offline"
            return
        self.interface, self.address = target
        self.fingerprint = manage._run("ssh-keygen", "-lf", str(manage.HOST_KEY), "-E", "sha256").split()[1]
        self.session = secrets.token_hex(16)
        self.marker = Path("/run") / f"filmkorn-ssh-{self.session}" / "connected"
        password = f"{secrets.randbelow(10**10):010d}"
        port = manage._run("sudo", "-n", manage.OTP_HELPER, "ssh", self.session, *target,
                           input=password + "\n").strip()
        self.command = f"ssh -p {int(port)} pi@{self.address}"
        self.deadline = time.monotonic() + 120
        return password

    def poll(self, now):
        if self.retry_at is not None:
            return "close" if now >= self.retry_at else None
        if self.session is None:
            return
        try:
            connected = self.marker.stat().st_size > 0
        except OSError:
            return "close"
        if connected and not self.connected:
            self.connected = True
            return "redraw"
        if not connected and now >= self.deadline:
            return "close"

    def close(self):
        """Cancel an unused login or leave an authenticated shell running."""
        if self.session:
            try:
                manage._run("sudo", "-n", manage.OTP_HELPER, "dismiss-ssh", self.session)
            except (OSError, subprocess.SubprocessError):
                self.error = "ssh.revoke-error"
                self.retry_at = time.monotonic() + 2
                return False
            self.session = None
        return True
