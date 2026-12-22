"""Manage the scanner's Wi-Fi profiles and restore wlan0 after interrupted setup."""

import json
import os
from pathlib import Path
import ipaddress
import subprocess
import time
import uuid


DEVICE = "wlan0"
ADDRESS = "192.168.4.1"
PREFIX = ADDRESS + "/24"
PROFILES = Path("/etc/NetworkManager/system-connections")
STATE = Path("/run/filmkorn-wifi/state")


def run(*args, timeout=5):
    # nmcli and hostapd diagnostics may include configuration values.
    return subprocess.run(args, env=dict(os.environ, LC_ALL="C.UTF-8"), text=True,
                          capture_output=True, timeout=timeout, check=True).stdout.rstrip("\n")


def fields(line):
    parts = [""]
    escaped = False
    for char in line:
        if escaped:
            parts[-1] += char
            escaped = False
        elif char == "\\":
            escaped = True
        elif char == ":":
            parts.append("")
        else:
            parts[-1] += char
    return parts


def scan():
    wait_for_wifi()
    found = {}
    records = run("nmcli", "-t", "-e", "yes", "-f", "SSID,SIGNAL,SECURITY",
                  "dev", "wifi", "list", "ifname", DEVICE, "--rescan", "yes", timeout=15)
    for line in records.splitlines():
        values = fields(line)
        if len(values) != 3:
            continue
        ssid, strength, security = values
        if not ssid or not strength.isdecimal() or len(ssid.encode()) > 32:
            continue
        if ssid not in found or int(strength) > found[ssid]["signal"]:
            found[ssid] = dict(ssid=ssid, signal=int(strength), security=security,
                               open=security in ("", "--"))
    return sorted(found.values(), key=lambda item: -item["signal"])


def status():
    state, _, identifier = run("nmcli", "-g", "GENERAL.STATE,GENERAL.CON-UUID",
                               "device", "show", DEVICE).partition("\n")
    return int(state.split()[0]), "" if identifier == "--" else identifier


def wait_for_wifi():
    for _ in range(20):
        if status()[0] >= 30:
            return
        time.sleep(0.5)
    raise RuntimeError("Wi-Fi is unavailable")


def activate(identifier, timeout=35):
    wait_for_wifi()
    try:
        run("nmcli", "connection", "up", "uuid", identifier, "ifname", DEVICE, timeout=timeout)
    except (subprocess.TimeoutExpired, subprocess.CalledProcessError):
        pass
    # A connection in the process of activating already has a UUID.
    for _ in range(5):
        if status() == (100, identifier):
            return
        time.sleep(0.5)
    raise RuntimeError("The selected Wi-Fi network is not connected")


def profiles():
    lines = run("nmcli", "-t", "-f", "UUID,TYPE,NAME", "connection", "show").splitlines()
    for line in lines:
        values = fields(line)
        if len(values) != 3 or values[1] not in ("802-11-wireless", "wifi"):
            continue
        identifier, _, name = values
        if str(uuid.UUID(identifier)) != identifier:
            continue
        interface, _, ssid = run("nmcli", "-e", "no", "-g",
                                  "connection.interface-name,802-11-wireless.ssid",
                                  "connection", "show", "uuid", identifier).partition("\n")
        if interface == DEVICE:
            yield identifier, ssid, name == "Filmkorn " + identifier


def forget(identifier):
    run("nmcli", "connection", "delete", "uuid", identifier)
    if any(entry[0] == identifier for entry in profiles()):
        raise RuntimeError("Could not remove a scanner Wi-Fi profile")


def forget_all():
    for identifier, _, owned in list(profiles()):
        if owned:
            forget(identifier)


def profile_path(identifier):
    return PROFILES / f"filmkorn-{uuid.UUID(identifier)}.nmconnection"


def stage(identifier, ssid, password):
    # Use a private NetworkManager keyfile. Only its path reaches nmcli.
    if not 1 <= len(ssid.encode()) <= 32 or any(c in password for c in "\n\r\0"):
        raise ValueError("Invalid Wi-Fi settings")
    raw = "".join(f"{byte};" for byte in ssid.encode())
    config = (f"[connection]\nid=Filmkorn {identifier}\nuuid={identifier}\n"
              f"type=wifi\ninterface-name={DEVICE}\nautoconnect=false\n"
              f"[wifi]\nmode=infrastructure\nssid={raw}\n"
              "[ipv4]\nmethod=auto\n[ipv6]\nmethod=auto\n")
    if password:
        escaped = password.replace("\\", "\\\\").replace(" ", "\\s").replace("\t", "\\t")
        config += f"[wifi-security]\nkey-mgmt=wpa-psk\npsk={escaped}\n"
    path = profile_path(identifier)
    with os.fdopen(os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), "w") as file:
        file.write(config)
    run("nmcli", "connection", "load", str(path))


def persist(state):
    temporary = STATE.with_suffix(".tmp")
    temporary.write_text(json.dumps(state))
    temporary.replace(STATE)


def snapshot(session):
    status_code, previous = status()
    device = json.loads(run("ip", "-j", "addr", "show", "dev", DEVICE))[0]
    addresses = device["addr_info"]
    if status_code not in (10, 20, 30, 100) or (status_code == 100 and not previous):
        raise RuntimeError("Wi-Fi is busy")
    if (status_code == 10 and addresses) or any(addr["local"] == ADDRESS for addr in addresses):
        raise RuntimeError("The setup interface or address is in use")
    state = dict(session=session, managed=status_code != 10, active=previous,
                 up="UP" in device["flags"], address=False, staged="", committed=False)
    persist(state)
    if not state["managed"]:
        run("nmcli", "dev", "set", DEVICE, "managed", "yes")
    return state


def start_ap(state):
    routes = json.loads(run("ip", "-j", "-4", "route", "show", "dev", "eth0"))
    for route in routes:
        destination = route.get("dst", "default")
        if destination != "default" and ipaddress.ip_network(destination).overlaps(ipaddress.ip_network(PREFIX, strict=False)):
            raise RuntimeError("The setup network would overlap Ethernet")
    # Let NetworkManager release the old lease before giving up the device.
    # The supplicant can still put the radio back in station mode during teardown.
    if status()[1]:
        run("nmcli", "-w", "10", "dev", "disconnect", DEVICE, timeout=12)
    run("nmcli", "dev", "set", DEVICE, "managed", "no")
    for _ in range(40):
        if status()[0] == 10 and not (Path("/run/wpa_supplicant") / DEVICE).exists():
            break
        time.sleep(.1)
    else:
        raise RuntimeError("Wi-Fi is still in use")
    run("ip", "link", "set", DEVICE, "down")
    run("ip", "link", "set", DEVICE, "up")
    state["address"] = True
    persist(state)
    run("ip", "addr", "add", PREFIX, "dev", DEVICE)


def ap_ready(name):
    info = run("iw", "dev", DEVICE, "info", timeout=2)
    fields = {line.strip() for line in info.splitlines()}
    return "type AP" in fields and "ssid " + name in fields


def stop_ap(state):
    if state["address"]:
        addresses = json.loads(run("ip", "-j", "addr", "show", "dev", DEVICE))[0]["addr_info"]
        if any(addr["local"] == ADDRESS and addr["prefixlen"] == 24 for addr in addresses):
            run("ip", "addr", "del", PREFIX, "dev", DEVICE)
        run("nmcli", "dev", "set", DEVICE, "managed", "yes")
        state["address"] = False
        persist(state)


def connect(state, ssid, password=None):
    matches = [(identifier, owned) for identifier, name, owned in profiles() if name == ssid]
    if password is None:
        candidates = [identifier for identifier, owned in matches if owned] or [i for i, _ in matches]
        if len(candidates) != 1:
            raise RuntimeError("Select the network again in Wi-Fi setup")
        activate(candidates[0])
    else:
        identifier = state["staged"] = str(uuid.uuid4())
        persist(state)
        stage(identifier, ssid, password)
        activate(identifier)
        run("nmcli", "connection", "modify", "uuid", identifier, "connection.autoconnect", "yes")
        if status() != (100, identifier):
            raise RuntimeError("The Wi-Fi connection was lost")
    state["committed"] = True
    persist(state)
    if password is not None:
        for old, owned in matches:
            if owned:
                forget(old)


def restore(session):
    if not STATE.exists():
        return
    state = json.loads(STATE.read_text())
    if state["session"] != session:
        return
    if not state["committed"]:
        try:
            stop_ap(state)
            identifier = state["staged"]
            if identifier:
                if any(key == identifier and owned for key, _, owned in profiles()):
                    forget(identifier)
                profile_path(identifier).unlink(missing_ok=True)
        finally:
            run("nmcli", "dev", "set", DEVICE, "managed", "yes" if state["managed"] else "no")
            if state["active"]:
                if status() != (100, state["active"]):
                    activate(state["active"], timeout=12)
            else:
                if state["managed"] and status()[1]:
                    run("nmcli", "dev", "disconnect", DEVICE)
                run("ip", "link", "set", DEVICE, "up" if state["up"] else "down")
    STATE.unlink()
