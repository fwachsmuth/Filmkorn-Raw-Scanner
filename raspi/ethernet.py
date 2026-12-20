#!/usr/bin/python3
"""Open the paired Mac's SSH socket on eth0 and hand it directly to OpenSSH."""

import json
import os
from pathlib import Path
import socket
import subprocess
import sys


INTERFACE = "eth0"
SSH_OPTIONS = ["-o", "ControlPath=none", "-o", "ProxyUseFdpass=yes",
               "-o", f"ProxyCommand={Path(__file__).resolve()}"]


def resolve(host):
    if not host.lower().rstrip(".").endswith(".local"):
        return socket.gethostbyname(host)
    # A Mac can advertise different addresses on Wi-Fi and the direct cable.
    index = socket.if_nametoindex(INTERFACE)
    result = subprocess.run([
        "busctl", "--json=short", "call", "org.freedesktop.Avahi", "/",
        "org.freedesktop.Avahi.Server", "ResolveHostName", "iisiu",
        str(index), "0", host.rstrip("."), "0", "0",
    ], check=True, timeout=5, capture_output=True, text=True)
    return json.loads(result.stdout)["data"][4]


def connect(host):
    address = resolve(host)
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as connection:
        connection.setsockopt(socket.SOL_SOCKET, socket.SO_BINDTODEVICE, INTERFACE.encode())
        connection.settimeout(5)
        connection.connect((address, 22))
        connection.setblocking(True)
        with socket.socket(fileno=1) as ssh:
            socket.send_fds(ssh, [b"x"], [connection.fileno()])


if __name__ == "__main__":
    try:
        # Pairing validates the new host before saving it.
        host = os.getenv("FILMKORN_PAIR_HOST")
        if not host:
            host = Path(__file__).with_name(".user_and_host").read_text().strip().split("@")[-1]
        connect(host)
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        sys.exit(f"Could not connect over Ethernet: {error}")
