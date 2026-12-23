"""Verify the scanner's SSH key with the code on its display, before SSH login."""

from pathlib import Path
import re
import socket
import sys
import threading
import time

# Use the pure Python backend on both machines, including offline Macs with
# only Apple's Python. Both upstream wheels include their MIT licenses.
_vendor = Path(__file__).resolve().parent / "vendor"
sys.path[:0] = [str(_vendor / "srp-1.0.22-py3-none-any.whl/srp"),
                str(_vendor / "six-1.17.0-py2.py3-none-any.whl")]
try:
    import _pysrp as srp
finally:
    del sys.path[:2]

srp.rfc5054_enable()
PARAMS = dict(hash_alg=srp.SHA256, ng_type=srp.NG_4096)
PORT = 2223
DISPLAY_PORT = 2224


def _request(unit):
    if not re.fullmatch(r"[0-9a-f]{16}", unit):
        raise ValueError("Invalid scanner ID.")
    return b"SHOW " + unit.encode("ascii") + b"\n"


def _connect(client, endpoint, port):
    if sys.platform != "darwin":
        raise ValueError("Open the pairing app on your Mac.")
    # IP_BOUND_IF from Darwin's netinet/in.h is missing in Apple's Python.
    client.setsockopt(socket.IPPROTO_IP, getattr(socket, "IP_BOUND_IF", 25),
                      socket.if_nametoindex(endpoint.port))
    client.connect((endpoint.address, port))


def request_display(endpoint):
    """Ask the selected scanner to show a code. No pairing data comes back."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as client:
        client.settimeout(3)
        _connect(client, endpoint, DISPLAY_PORT)
        client.sendall(_request(endpoint.id))
        return client.recv(1) == b"+"


class DisplayRequests:
    """Poll one short request at a time without blocking the scanner controls."""

    def __init__(self, unit):
        self.message = _request(unit)
        self.listener = self.peer = None
        self.waiting = False
        self.retry_at = 0

    def close(self):
        if self.listener is not None:
            self.listener.close()
            self.listener = None
        if self.peer is not None:
            self.peer.close()
            self.peer = None
        self.waiting = False

    def shown(self):
        if self.waiting:
            try:
                self.peer.send(b"+")
            except OSError:
                pass
            self.close()

    def poll(self, now, idle):
        if self.waiting:
            if now >= self.deadline:
                self.close()
            return False
        if not idle or now < self.retry_at:
            self.close()
            return False
        try:
            if self.listener is None:
                self.listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
                self.listener.setsockopt(socket.SOL_SOCKET, socket.SO_BINDTODEVICE, b"eth0\0")
                self.listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                self.listener.setblocking(False)
                self.listener.bind(("0.0.0.0", DISPLAY_PORT))
                self.listener.listen(1)
            if self.peer is None:
                self.peer, _ = self.listener.accept()
                self.peer.setblocking(False)
                self.deadline, self.data = now + 1, b""
            if now >= self.deadline:
                self.close()
                return False
            chunk = self.peer.recv(len(self.message) + 1)
            self.data += chunk
            if not chunk or not self.message.startswith(self.data):
                self.close()
            elif self.data == self.message:
                self.listener.close()
                self.listener = None
                self.waiting = True
                self.deadline = now + 2
                self.retry_at = now + 15
                return True
        except BlockingIOError:
            pass
        except OSError:
            self.close()
            self.retry_at = now + 5
        return False


def _identity(unit, key):
    # Both sides must authenticate the same serial and complete SSH key.
    if not re.fullmatch(r"[0-9a-f]{16}", unit) or not re.fullmatch(r"ssh-ed25519 [A-Za-z0-9+/]{68}", key):
        raise ValueError("Invalid scanner identity.")
    return "filmkorn-1/" + unit + "/" + key


def _send(stream, *fields):
    stream.write(b" ".join(field.hex().encode("ascii") for field in fields) + b"\n")
    stream.flush()


def _receive(stream, *sizes):
    line = stream.readline(1200)
    fields = line.rstrip(b"\n").split(b" ")
    if not line.endswith(b"\n") or len(fields) != len(sizes) or any(
            not 0 < len(field) <= 2 * size or not re.fullmatch(rb"[0-9a-f]+", field)
            for field, size in zip(fields, sizes)):
        raise ValueError("Incomplete pairing response.")
    return [bytes.fromhex(field.decode("ascii")) for field in fields]


def verify(stream, unit, code):
    key = _receive(stream, 96)[0].decode("ascii")
    client = srp.User(_identity(unit, key), code, **PARAMS)
    _send(stream, client.start_authentication()[1])
    proof = client.process_challenge(*_receive(stream, 16, 512))
    if not proof:
        raise ValueError("Invalid scanner response.")
    _send(stream, proof)
    client.verify_session(_receive(stream, 32)[0])
    if not client.authenticated():
        raise ValueError("The scanner did not confirm the code.")
    return key


def prove(stream, unit, key, code, before_reply=None):
    _send(stream, key.encode("ascii"))
    public, = _receive(stream, 512)
    name = _identity(unit, key)
    salt, verifier = srp.create_salted_verification_key(name, code, salt_len=16, **PARAMS)
    server = srp.Verifier(name, salt, verifier, public, **PARAMS)
    challenge = server.get_challenge()
    if not all(challenge):
        raise ValueError("Invalid pairing request.")
    _send(stream, *challenge)
    proof = server.verify_session(_receive(stream, 32)[0])
    if not proof or not server.authenticated():
        raise ValueError("Pairing code did not match.")
    if before_reply:
        before_reply()
    _send(stream, proof)


def scanner_key(endpoint, code):
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as client:
        client.settimeout(6)
        _connect(client, endpoint, PORT)
        with client.makefile("rwb") as stream:
            return verify(stream, endpoint.id, code)


class DisplaySession:
    """Listen only while the physical pairing page and its login are active."""

    def __init__(self, unit, key, code, deadline, *, defer_login=False):
        _identity(unit, key)
        self.stopped = threading.Event()
        self.login_requested = threading.Event()
        self.login_ready = threading.Event()
        self.deferred_code = code if defer_login else None
        self.server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.peer = None
        try:
            self.server.setsockopt(socket.SOL_SOCKET, socket.SO_BINDTODEVICE, b"eth0\0")
            self.server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            self.server.bind(("0.0.0.0", PORT))
            self.server.listen(1)
            self.server.settimeout(.25)
            threading.Thread(target=self._serve, args=(unit, key, code, deadline), daemon=True).start()
        except BaseException:
            self.close()
            raise

    def close(self):
        self.stopped.set()
        self.login_ready.set()
        self.deferred_code = None
        self.server.close()
        peer = self.peer
        if peer is not None:
            try:
                peer.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass

    def _wait_for_login(self):
        # Only the scanner loop can grant access. It also owns Back and expiry.
        self.login_requested.set()
        if not self.login_ready.wait(5) or self.stopped.is_set():
            raise ValueError("Pairing ended before login.")

    def _serve(self, unit, key, code, deadline):
        attempts = 0
        with self.server:
            while not self.stopped.is_set() and attempts < 5 and time.monotonic() < deadline:
                try:
                    peer, _ = self.server.accept()
                except socket.timeout:
                    continue
                except OSError:
                    return
                attempts += 1
                self.peer = peer
                try:
                    with peer, peer.makefile("rwb") as stream:
                        remaining = deadline - time.monotonic()
                        if self.stopped.is_set() or remaining <= 0:
                            return
                        peer.settimeout(min(4, remaining))
                        prove(stream, unit, key, code, self._wait_for_login if self.deferred_code else None)
                        return
                except (OSError, ValueError):
                    pass
                finally:
                    self.peer = None
