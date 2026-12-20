"""Find the scanner on a Mac Ethernet port or its Internet Sharing bridge."""

from ipaddress import IPv4Address
import re
import socket
import subprocess
import sys


NAME = "filmkorn-scanner.local"


def wired(interface):
    if not re.fullmatch(r"(en|bridge)[0-9]+", interface):
        return False
    info = subprocess.check_output(["/sbin/ifconfig", interface], text=True)
    if "status: active" not in info:
        return False
    if interface.startswith("bridge"):
        members = re.findall(r"member: (\w+)", info)
        return bool(members) and all(port.startswith("en") and wired(port) for port in members)
    # Wi-Fi also uses enN. Require a negotiated Ethernet medium.
    return bool(re.search(r"media: .*\b\d+(?:\.\d+)?[GM]?base", info, re.I))


def find_scanner():
    # Keep the Bonjour interface index, which getaddrinfo drops for IPv4.
    with subprocess.Popen(["/usr/bin/dns-sd", "-G", "v4", NAME], stdout=subprocess.PIPE,
                          text=True) as lookup:
        try:
            records, _ = lookup.communicate(timeout=3)
        except subprocess.TimeoutExpired:
            lookup.terminate()
            records, _ = lookup.communicate()
    return select_endpoint(records)


def select_endpoint(records):
    candidates = set()
    for line in records.splitlines():
        fields = line.split()
        if len(fields) < 6 or fields[4].lower().rstrip(".") != NAME:
            continue
        if fields[5] == "No":
            continue
        endpoint = (int(fields[3]), IPv4Address(fields[5]))
        if fields[1] == "Add":
            candidates.add(endpoint)
        elif fields[1] == "Rmv":
            candidates.discard(endpoint)
    ports = [(socket.if_indextoname(index), address) for index, address in candidates if index]
    # Internet Sharing can report the same answer on the bridge and its
    # member port. Bind to the interface that owns the route to that address.
    matches = []
    for address in {addr for _, addr in ports}:
        route = subprocess.check_output(["/sbin/route", "-n", "get", str(address)], text=True)
        match = re.search(r"interface: (\w+)", route)
        if not match or "GATEWAY" in route:
            continue
        port = match[1]
        if (port, address) in ports and wired(port):
            matches.append((port, address))
    if len(matches) != 1:
        sys.exit("Connect one Filmkorn scanner by Ethernet and check Internet Sharing on the Mac.")
    return matches[0]


if __name__ == "__main__":
    try:
        port, address = find_scanner()
        command = ["/usr/bin/nc", "-4", "-b", port, "-G", "5", str(address), "22"]
        subprocess.run([command[0], "-z", *command[1:]], check=True, stderr=subprocess.DEVNULL)
        print("ProxyCommand=" + " ".join(command))
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        sys.exit(f"Could not verify the scanner’s Ethernet connection: {error}")
