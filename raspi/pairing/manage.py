"""Manage one scanner's Ethernet connection to its Mac over SSH."""

from contextlib import contextmanager
import fcntl
import ipaddress
import json
import os
from pathlib import Path
import re
import secrets
import shlex
import subprocess
import sys
import tempfile
import time

APP = Path(__file__).resolve().parents[1]
if __name__ == "__main__":
    sys.path.insert(0, str(APP))
import ethernet
from roll_receiver import MARKER, ROLL
from scanner_identity import scanner_id

SSH = Path.home() / ".ssh"
LOCK = Path("/tmp/filmkorn-scan.lock")
RAMDISK = Path("/mnt/ramdisk")
OTP = Path("/run/filmkorn-otp.session")
OTP_HELPER = "/usr/local/sbin/filmkorn-otp"
IDENTITY = "id_filmkorn-scanner_ed25519"
RSYNC = ("/opt/homebrew/bin/rsync", "/usr/local/bin/rsync")
COMMAND = "python3 ~/Filmkorn-Raw-Scanner/raspi/pairing/manage.py"


def _read(path):
    try:
        return path.read_text().rstrip("\n")
    except FileNotFoundError:
        return ""


def _run(*args, **kwargs):
    return subprocess.run(args, check=True, capture_output=True, timeout=20,
                          text=True, **kwargs).stdout


def _check_cable():
    connection = os.environ.get("SSH_CONNECTION", "").split()
    if len(connection) != 4:
        raise ValueError("Connect to the scanner by SSH over Ethernet.")
    client, local = (str(ipaddress.IPv4Address(connection[i])) for i in (0, 2))
    interfaces = json.loads(_run("ip", "-j", "-4", "addr", "show", "dev", "eth0", "up"))
    routes = json.loads(_run("ip", "-j", "-4", "route", "get", client, "from", local))
    if (not any(ip["local"] == local for dev in interfaces for ip in dev["addr_info"])
            or not routes or routes[0].get("dev") != "eth0"):
        raise ValueError("Connect the scanner to this Mac by Ethernet.")


def _require_empty(folder):
    for entry in folder.iterdir():
        if (entry.name == MARKER and ROLL.fullmatch(folder.name)
                and not entry.is_symlink() and entry.is_file()):
            continue
        if entry.is_symlink() or not entry.is_dir():
            raise ValueError("Wait for the scanner to finish transferring all scans.")
        _require_empty(entry)


@contextmanager
def _locked(mode):
    fd = os.open(LOCK, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "r+") as lock:
        try:
            fcntl.flock(lock, mode | fcntl.LOCK_NB)
        except BlockingIOError:
            raise ValueError("The scanner is busy. Stop the scan and try again.") from None
        yield


@contextmanager
def idle(*, resetting=False):
    """Keep scans from starting while changing the destination or resetting the scanner."""
    with _locked(fcntl.LOCK_EX):
        if not resetting and (SSH / "filmkorn_reset").exists():
            raise ValueError("Wait for the scanner to finish the factory reset.")
        if not RAMDISK.is_mount():
            raise ValueError("The scanner's RAM disk is unavailable.")
        _require_empty(RAMDISK)
        yield


def _key(value):
    parts = value.split()
    if len(parts) < 2 or parts[0] != "ssh-ed25519" or "\n" in value or "\r" in value:
        raise ValueError("Expected one Ed25519 public key.")
    key = " ".join(parts[:2])
    try:
        _run("ssh-keygen", "-l", "-f", "-", input=key + "\n")
    except subprocess.CalledProcessError:
        raise ValueError("Invalid Ed25519 public key.") from None
    return key


def _host(value):
    if not re.fullmatch(r"[a-zA-Z0-9_][\w.-]{0,62}@[a-zA-Z0-9][a-zA-Z0-9-]{0,62}\.local",
                        value, re.ASCII | re.IGNORECASE):
        raise ValueError("Use the Mac account name and its .local hostname.")
    return value.split("@")[1].lower()


def _destination(value):
    path = value.rstrip("/")
    if (not path.startswith("/") or path == "/Volumes" or path != path.strip()
            or any(part in ("", ".", "..") for part in path.split("/")[1:])
            or re.search(r"[\x00-\x1f\x7f]", path)):
        raise ValueError("Select an existing folder on the Mac.")
    return path


def _rsync(value):
    if value not in RSYNC:
        raise ValueError("Install rsync 3 on the Mac with Homebrew.")
    return value


def rsync_path():
    return _rsync(_read(SSH / "filmkorn_rsync_path") or RSYNC[0])


def rsync_command(destination, binary=None):
    # rsync would otherwise create a missing drive folder on the Mac's startup disk.
    directory = shlex.quote(_destination(destination))
    return f"test -d {directory} && exec {_rsync(binary) if binary else rsync_path()}"


def _ssh_options(pin):
    return [*ethernet.SSH_OPTIONS, "-o", "IdentitiesOnly=yes", "-o", "StrictHostKeyChecking=yes",
            "-o", "UpdateHostKeys=no", "-o", "GlobalKnownHostsFile=/dev/null",
            "-o", f"UserKnownHostsFile={pin}"]


def active_ssh_options():
    pin = SSH / "filmkorn_known_hosts"
    # Earlier releases saved the Mac's key in the user's known_hosts.
    return _ssh_options(pin if pin.exists() else SSH / "known_hosts")


def _probe(user_host, destination, rsync, identity, options):
    env = dict(os.environ, FILMKORN_PAIR_HOST=_host(user_host))
    ssh = ["ssh", "-i", str(identity), "-o", "BatchMode=yes", "-o", "ConnectTimeout=5", *options]
    with tempfile.TemporaryDirectory() as temp:
        probe = Path(temp) / (".filmkorn-" + secrets.token_hex(16))
        contents = secrets.token_hex(24)
        probe.write_text(contents)
        remote = shlex.quote(f"{destination}/{probe.name}")
        try:
            version = _run(*ssh, user_host,
                           f"test -d {shlex.quote(destination)} && {rsync} --version", env=env)
            if not re.match(r"rsync\s+version\s+3\.", version):
                raise ValueError("Install rsync 3 on the Mac with Homebrew.")
            _run("rsync", "--protect-args", "--rsync-path=" + rsync_command(destination, rsync),
                 "-e", shlex.join(ssh),
                 "--", str(probe), f"{user_host}:{destination}/", env=env)
            _run(*ssh, user_host, f"cmp -s - {remote} && rm -f {remote}", input=contents, env=env)
            payload = json.dumps(dict(action="identify", root=destination, usb=False, name="", id=""))
            query = shlex.join(["/usr/bin/python3", "-c", (Path(__file__).resolve().parents[1]
                                / "roll_receiver.py").read_text(), payload])
            target = _run(*ssh, user_host, query, env=env).strip()
            if not target.startswith("net:"):
                raise ValueError("Cannot identify the scan folder.")
            return target
        except subprocess.CalledProcessError as exc:
            if exc.returncode == 255:
                raise ValueError("Cannot reach the paired Mac. Check Ethernet and Remote Login.") from exc
            if exc.returncode == 127:
                raise ValueError("Install rsync 3 on the Mac with Homebrew.") from exc
            raise ValueError("Cannot transfer a test file. Check the folder and Remote Login permissions.") from exc


def _write(path, data):
    if data is None:
        path.unlink(missing_ok=True)
        return
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as file:
        temp = Path(file.name)
        try:
            if file.write(data) != len(data):
                raise OSError("Incomplete settings write.")
            file.flush()
            os.fsync(file.fileno())
            os.replace(temp, path)
        finally:
            temp.unlink(missing_ok=True)


def _revoke_otp(session=None):
    if session is None:
        session = _read(OTP)
    if session:
        _run("sudo", "-n", OTP_HELPER, "revoke", session)


def _apply(changes, *, restart=False, refresh=False):
    if any(p.is_symlink() or (p.exists() and not p.is_file()) for p in changes):
        raise ValueError("Expected regular files for the scanner's pairing settings.")
    previous = {p: p.read_bytes() if p.exists() else None for p in changes}
    sync = (APP / "lsyncd.active.conf").resolve().name == "lsyncd-ethernet.conf"
    if refresh and sync:
        _run("sudo", "systemctl", "stop", "filmkorn-lsyncd.service")
    try:
        for path, data in changes.items():
            _write(path, data)
        if restart:
            _run("sudo", "systemctl", "restart", "filmkorn-scanner.service")
    except Exception:
        for path, data in previous.items():
            _write(path, data)
        if refresh and sync:
            _run("sudo", "systemctl", "start", "filmkorn-lsyncd.service")
        raise
    if refresh:
        # A stale availability flag must not undo the credentials already in effect.
        try:
            _run("sudo", "bash", str(APP / "pairing/wired-discovery.sh"))
        except (OSError, subprocess.SubprocessError) as error:
            print(f"Could not refresh Ethernet discovery. {error}", file=sys.stderr)


def _pending(identifier):
    state = json.loads(_read(SSH / "filmkorn_pending.json") or "{}")
    if state.get("id") == identifier and state["expires"] > time.time():
        return state
    return {}


def _clear_pending():
    return {SSH / name: None for name in
            ("filmkorn_pending.json", "filmkorn_pending", "filmkorn_pending.pub")}


def _authorized(identifier, *, remove_active=False, add=""):
    """Match only Filmkorn's entries for this scanner or its exact legacy Mac."""
    path = SSH / "authorized_keys"
    legacy = _read(APP / ".user_and_host").lower().removesuffix(".local")
    active = []
    keep = []
    for line in (path.read_bytes() if path.exists() else b"").splitlines(keepends=True):
        fields = line.decode(errors="replace").split()
        if (line.startswith(b'restrict,expiry-time="')
                and fields[-1] == f"filmkorn-pending-{identifier}"):
            continue
        if (len(fields) == 3 and fields[0] == "ssh-ed25519"
                and (fields[2] == f"scanning-{identifier}"
                     or (legacy and fields[2].lower() == f"scanning-{legacy}"))):
            active.append(" ".join(fields[:2]))
            if remove_active is True or active[-1] == remove_active:
                continue
        keep.append(line)
    data = b"".join(keep)
    if add:
        if data and not data.endswith(b"\n"):
            data += b"\n"
        data += (add + "\n").encode()
    return active, {path: data}


def _status(identifier, *, staged=False):
    active, _ = _authorized(identifier)
    pending = _pending(identifier) if staged or not active else {}
    identity = "filmkorn_pending" if pending else IDENTITY
    host = pending.get("user_host") or _read(APP / ".user_and_host")
    return dict(id=identifier, protocol=1, pending=bool(pending), user_host=host,
                revision=_read(SSH / "filmkorn_revision"),
                control_key=pending["host_key"] if pending else next(iter(active), ""),
                destination=_read(APP / ".scan_destination") or _read(APP / ".host_path"),
                public_key=_read(SSH / (identity + ".pub")) if (SSH / identity).is_file() else "",
                rsync_path=rsync_path() if host else "")


def _prepare(identifier, request, key):
    host = request["user_host"]
    _host(host)
    current = _read(APP / ".user_and_host")
    if current and current.lower() != host.lower():
        raise ValueError("Unpair the scanner from the other Mac first.")
    server_key = _key(request["server_key"])
    pending = _pending(identifier)
    if pending:
        if (pending["host_key"], pending["user_host"], pending["server_key"]) == (key, host, server_key):
            return
        raise ValueError("Another pairing is in progress. Cancel it or wait ten minutes.")
    expires = int(time.time()) + 600
    state = dict(id=identifier, host_key=key, user_host=host, server_key=server_key, expires=expires,
                 otp=os.environ.get("FILMKORN_OTP_SESSION", ""))
    stamp = time.strftime("%Y%m%d%H%M%SZ", time.gmtime(expires))
    entry = (f'restrict,expiry-time="{stamp}",command="{COMMAND} pending" '
             f'{key} filmkorn-pending-{identifier}')
    _, changes = _authorized(identifier, add=entry)
    with tempfile.TemporaryDirectory(dir=SSH) as temp:
        identity = Path(temp) / "key"
        _run("ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", f"pi@filmkorn-{identifier}",
             "-f", str(identity))
        changes[SSH / "filmkorn_pending"] = identity.read_bytes()
        changes[SSH / "filmkorn_pending.pub"] = (Path(temp) / "key.pub").read_bytes()
    changes[SSH / "filmkorn_pending.json"] = json.dumps(state).encode()
    _apply(changes)


def _commit(identifier, request, key):
    host = request["user_host"]
    name = _host(host)
    destination = _destination(request["destination"])
    rsync = _rsync(request["rsync_path"])
    pending = _pending(identifier)
    changes = {}
    revision = secrets.token_hex(16)
    if pending.get("host_key") == key:
        if host != pending["user_host"]:
            raise ValueError("This pairing belongs to another Mac.")
        pin = f"{name} {pending['server_key']}\n".encode()
        with tempfile.NamedTemporaryFile(dir=SSH) as file:
            file.write(pin)
            file.flush()
            target = _probe(host, destination, rsync, SSH / "filmkorn_pending", _ssh_options(file.name))
        active, changes = _authorized(identifier, remove_active=True, add=f"{key} scanning-{identifier}")
        if len(set(active)) > 1:
            raise ValueError("Found multiple keys for the paired Mac. Check authorized_keys.")
        changes[SSH / "filmkorn_known_hosts"] = pin
        for suffix in ("", ".pub"):
            changes[SSH / (IDENTITY + suffix)] = (SSH / ("filmkorn_pending" + suffix)).read_bytes()
        changes.update(_clear_pending())
    else:
        active, _ = _authorized(identifier)
        if key not in active or host != _read(APP / ".user_and_host"):
            raise ValueError("Pair this Mac with the scanner first.")
        revision = request.get("change_id")
        if not revision:
            raise ValueError("Use the updated Mac pairing app to change the scan folder.")
        if revision != _read(SSH / "filmkorn_change"):
            raise ValueError("This folder change has expired. Select the folder again.")
        target = _probe(host, destination, rsync, SSH / IDENTITY, active_ssh_options())
    changes[SSH / "filmkorn_destination_id"] = target.encode()
    changes[SSH / "filmkorn_rsync_path"] = (rsync + "\n").encode()
    changes[APP / ".scan_destination"] = changes[APP / ".host_path"] = (destination + "\n").encode()
    changes[APP / ".user_and_host"] = (host + "\n").encode()
    changes[SSH / "filmkorn_revision"] = revision.encode()
    changes[SSH / "filmkorn_change"] = None
    changes[SSH / "filmkorn_unpaired"] = None
    _revoke_otp(pending.get("otp", ""))
    _apply(changes, restart=True, refresh=True)


def _unpair(identifier, key=None):
    active, changes = _authorized(identifier, remove_active=key or True)
    if key is not None and key not in active:
        raise ValueError("This Mac does not own the active pairing.")
    changes.update(_clear_pending())
    changes[SSH / "filmkorn_unpaired"] = b""
    for name in (IDENTITY, IDENTITY + ".pub", "filmkorn_known_hosts", "filmkorn_rsync_path",
                 "filmkorn_destination_id", "filmkorn_revision", "filmkorn_change"):
        changes[SSH / name] = None
    for name in (".user_and_host", ".host_path", ".scan_destination", "lsyncd-to-host.conf"):
        changes[APP / name] = None
    _revoke_otp()
    _apply(changes, restart=key is not None, refresh=True)


def factory_reset():
    """Remove the pairing during physical reset. The caller must hold idle()."""
    SSH.mkdir(mode=0o700, exist_ok=True)
    _unpair(scanner_id())


def dispatch(operation, request):
    identifier = scanner_id()
    if not isinstance(request, dict) or request.get("id") != identifier or not identifier:
        raise ValueError("The connected scanner has a different ID.")
    if not all(isinstance(value, str) for value in request.values()):
        raise ValueError("Invalid pairing request.")
    _check_cable()
    forced = operation == "pending"
    if forced:
        original = os.environ.get("SSH_ORIGINAL_COMMAND", "")
        operation = original.removeprefix(COMMAND + " ")
        if (original != COMMAND + " " + operation or operation not in ("status", "commit", "cancel")
                or not _pending(identifier)):
            raise ValueError("Start pairing again on the scanner.")
    if operation == "status" and "begin_change" not in request:
        with _locked(fcntl.LOCK_SH):
            staged = forced or ("host_key" in request and
                                _key(request["host_key"]) == _pending(identifier).get("host_key"))
            return _status(identifier, staged=staged)
    with idle():
        SSH.mkdir(mode=0o700, exist_ok=True)
        if operation == "status":
            state = _status(identifier)
            if forced or state["pending"] or _key(request["begin_change"]) != state["control_key"]:
                raise ValueError("Check which Mac is paired.")
            # Invalidate any delayed request before the Mac releases its reservation.
            state["change_id"] = secrets.token_hex(16)
            _write(SSH / "filmkorn_change", state["change_id"].encode())
            return state
        if operation == "test":
            state = _status(identifier)
            if state["pending"] or not state["public_key"]:
                raise ValueError("Finish pairing first.")
            target = _probe(state["user_host"], _destination(state["destination"]), rsync_path(),
                            SSH / IDENTITY, active_ssh_options())
            saved = _read(SSH / "filmkorn_destination_id")
            if saved and saved != target:
                raise ValueError("Reconnect the original drive or choose the scan folder again.")
            if not saved:
                _write(SSH / "filmkorn_destination_id", target.encode())
            (SSH / "filmkorn_change").unlink(missing_ok=True)
        else:
            key = _key(request["host_key"])
            if forced and key != _pending(identifier).get("host_key"):
                raise ValueError("This key does not match the pending pairing.")
            if operation == "prepare":
                _prepare(identifier, request, key)
                return _status(identifier, staged=True)
            elif operation == "commit":
                _commit(identifier, request, key)
            elif operation == "cancel":
                if _pending(identifier).get("host_key") != key:
                    raise ValueError("This Mac has no pending pairing.")
                _, changes = _authorized(identifier)
                _revoke_otp(_pending(identifier).get("otp", ""))
                _apply({**changes, **_clear_pending()})
            elif operation == "unpair":
                _unpair(identifier, key)
            else:
                raise ValueError("Unknown pairing command.")
        return _status(identifier)


if __name__ == "__main__":
    try:
        print(json.dumps(dispatch(sys.argv[1], json.load(sys.stdin))))
    except (OSError, ValueError, KeyError, IndexError, subprocess.SubprocessError) as error:
        sys.exit(str(error))
