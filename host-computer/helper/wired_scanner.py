"""Find scanners on Mac Ethernet ports and Internet Sharing bridges."""

from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from ipaddress import IPv4Address
import re
import socket
import subprocess
from typing import Optional


NAME = "filmkorn-scanner.local"  # Before 1.3
SERVICE = "_filmkorn._tcp"


@dataclass(frozen=True)
class Endpoint:
    id: str
    hostname: str
    address: str
    port: str
    version: str = ""
    available: Optional[bool] = None

    @property
    def proxy(self):
        return self.ssh_proxy(22)

    def ssh_proxy(self, port):
        return f"ProxyCommand=/usr/bin/nc -4 -b {self.port} -G 5 {self.address} {port}"


def wired(interface):
    if not re.fullmatch(r"(en|bridge)[0-9]+", interface):
        return False
    info = subprocess.check_output(["/sbin/ifconfig", interface], text=True, stderr=subprocess.PIPE)
    if "status: active" not in info:
        return False
    if interface.startswith("bridge"):
        members = re.findall(r"member: (\w+)", info)
        return bool(members) and all(port.startswith("en") and wired(port) for port in members)
    # Wi-Fi also uses enN. Require a negotiated Ethernet medium.
    return bool(re.search(r"media: .*\b\d+(?:\.\d+)?[GM]?base", info, re.I))


def _lookup(*args):
    with subprocess.Popen(["/usr/bin/dns-sd", *args], stdout=subprocess.PIPE,
                          text=True, errors="replace", stderr=subprocess.PIPE) as lookup:
        try:
            records, _ = lookup.communicate(timeout=2)
            if lookup.returncode:
                raise subprocess.CalledProcessError(lookup.returncode, lookup.args)
        except subprocess.TimeoutExpired:
            lookup.terminate()
            records, _ = lookup.communicate()
    return records


def _answers(records, width):
    # Keep the Bonjour interface index, which getaddrinfo drops for IPv4.
    answers = set()
    for line in records.splitlines():
        fields = line.lower().split()
        if len(fields) < 4 + width or not re.fullmatch(r"[0-9]{1,9}", fields[3]) or fields[3] == "0":
            continue
        key = (int(fields[3]), *fields[4:4 + width])
        if fields[1] == "add":
            answers.add(key)
        elif fields[1] == "rmv":
            answers.discard(key)
    return answers


def _routes(records, hostname):
    for index, name, value in _answers(records, 2):
        if name.rstrip(".") != hostname:
            continue
        try:
            address = IPv4Address(value)
            if address.is_loopback or address.is_multicast or address.is_unspecified:
                continue
            port = socket.if_indextoname(index)
            # Internet Sharing can report both the bridge and its member.
            # Bind to the one that owns the direct route to the scanner.
            route = subprocess.check_output(["/sbin/route", "-n", "get", str(address)],
                                            text=True, stderr=subprocess.PIPE)
            match = re.search(r"interface: (\w+)", route)
            if match and match[1] == port and "GATEWAY" not in route and wired(port):
                yield index, port, address
        except (OSError, ValueError, subprocess.CalledProcessError):
            continue  # The adapter may have disappeared during discovery.


def _details(records, hostname, index):
    marker = f" can be reached at {hostname}.:22 (interface {index})"
    lines = records.splitlines()
    for i in reversed(range(len(lines) - 1)):
        if marker in lines[i].lower():
            return dict(item.split("=", 1) for item in lines[i + 1].split() if "=" in item)
    return {}


def _service_details(records, addresses, hostname, indices, route):
    index, port, address = route
    if index in indices:
        details = _details(records, hostname, index)
        if details:
            return details
    if not port.startswith("bridge"):
        return {}
    # On Internet Sharing, dns-sd -L may report only the physical member,
    # even when -B and -G both list the bridge. The socket stays on the bridge.
    try:
        info = subprocess.check_output(["/sbin/ifconfig", port], text=True, stderr=subprocess.PIPE)
        members = re.findall(r"member: (en[0-9]+)\b", info)
        for other, name, value in _answers(addresses, 2):
            if (other in indices and value == str(address) and name.rstrip(".") == hostname
                    and socket.if_indextoname(other) in members):
                details = _details(records, hostname, other)
                if details:
                    return details
    except (OSError, subprocess.CalledProcessError):
        pass
    return {}


def discover():
    # Resolve each scanner's service and IPv4 address in parallel. Require
    # the browse, SRV/TXT and address answers on the same wired interface.
    matches = set()
    with ThreadPoolExecutor(max_workers=8) as pool:
        legacy = pool.submit(_lookup, "-G", "v4", NAME)
        instances = {}
        for index, domain, kind, name in _answers(_lookup("-B", SERVICE, "local."), 3):
            if (domain == "local." and kind.rstrip(".") == SERVICE and
                    re.fullmatch(r"filmkorn-scanner-[0-9a-f]{16}", name)):
                instances.setdefault(name, set()).add(index)
        if len(instances) > 32:
            raise OSError("Too many Filmkorn scanners responded to Bonjour.")
        queries = {
            name: (pool.submit(_lookup, "-L", name, SERVICE, "local."),
                   pool.submit(_lookup, "-G", "v4", name + ".local"))
            for name in instances
        }
        for name, (lookup, addresses) in queries.items():
            hostname = name + ".local"
            scanner_id = name[-16:]
            for index, port, address in _routes(addresses.result(), hostname):
                txt = _service_details(lookup.result(), addresses.result(), hostname,
                                       instances[name], (index, port, address))
                if txt.get("id") != scanner_id:
                    continue
                version = txt.get("version", "")
                if not re.fullmatch(r"[a-zA-Z0-9._+-]{1,64}", version):
                    version = ""
                available = {"0": False, "1": True}.get(txt.get("available"))
                matches.add(Endpoint(scanner_id, hostname, str(address), port, version, available))
        for _, port, address in _routes(legacy.result(), NAME):
            matches.add(Endpoint("", NAME, str(address), port))

    # Never choose between conflicting advertisements for an ID or address.
    ids = Counter(entry.id for entry in matches)
    addresses = Counter(entry.address for entry in matches)
    return sorted((entry for entry in matches
                   if ids[entry.id] == addresses[entry.address] == 1), key=lambda entry: entry.id)
