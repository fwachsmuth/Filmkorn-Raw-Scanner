"""Renew a lost Ethernet lease when the switch keeps the Pi's link up."""

import json
import logging
import subprocess

from ethernet import INTERFACE


def _output(*args):
    return subprocess.run(args, check=True, capture_output=True, text=True, timeout=5).stdout.strip()


def link_issue():
    link, = json.loads(_output("ip", "-j", "addr", "show", "dev", INTERFACE))
    if "LOWER_UP" not in link["flags"]:
        return "ethernet-down"
    if not any(a["family"] == "inet" and a["scope"] == "global" for a in link["addr_info"]):
        return "ethernet-no-ipv4"
    return None


def _retry_dhcp():
    # IPv6 can keep NetworkManager connected after the IPv4 lease expires.
    state, path, uuid = _output("nmcli", "-g", "GENERAL.STATE,GENERAL.DBUS-PATH,GENERAL.CON-UUID",
                                "device", "show", INTERFACE).splitlines()
    if state.split()[0] != "100":
        return
    saved = _output("nmcli", "-g", "ipv4.method,ipv4.dhcp-timeout", "connection", "show", "--active",
                    "uuid", uuid)
    if saved.splitlines() != ["auto", "0"]:
        return
    # Reapplying unchanged settings leaves DHCP idle. Alternate the live
    # timeout with the default so a later retry can start another request.
    settings, _ = json.loads(_output(
        "busctl", "--json=short", "call", "org.freedesktop.NetworkManager", path,
        "org.freedesktop.NetworkManager.Device", "GetAppliedConnection", "u", "0"))["data"]
    ipv4 = settings["ipv4"]
    timeout = ipv4.get("dhcp-timeout", {}).get("data", 0)
    if (settings["connection"]["uuid"]["data"] != uuid or ipv4["method"]["data"] != "auto"
            or timeout not in (0, 60) or link_issue() != "ethernet-no-ipv4"):
        return
    _output("sudo", "-n", "nmcli", "device", "modify", INTERFACE,
            "ipv4.dhcp-timeout", "0" if timeout else "60")
    logging.info("Requested a new IPv4 lease on %s", INTERFACE)


def watch(stop):
    """Keep retrying during standby and while queued frames wait for the Mac."""
    delay = 15
    while not stop.wait(delay):
        delay = 75  # Give each DHCP request time to finish.
        try:
            if link_issue() == "ethernet-no-ipv4":
                _retry_dhcp()
            else:
                delay = 15
        except (OSError, ValueError, IndexError, KeyError, TypeError, subprocess.SubprocessError) as exc:
            logging.warning("Could not check Ethernet on %s: %s", INTERFACE, exc)
