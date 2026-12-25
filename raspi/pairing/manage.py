"""Manage one scanner's Ethernet connection to its Mac over SSH."""

from contextlib import contextmanager
import base64
import fcntl
import hashlib
import ipaddress
import json
import logging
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
HOST_KEY = Path("/etc/ssh/ssh_host_ed25519_key.pub")
OWNER = "filmkorn_owner.json"
PAIRING_APP = "filmkorn_pairing_app"
LABEL = "filmkorn_label"
JOURNAL = "filmkorn_transaction.json"
QUARANTINE = "filmkorn_quarantine"
APP_FILES = (".user_and_host", ".host_path", ".scan_destination", "lsyncd-to-host.conf")
SSH_FILES = (IDENTITY, IDENTITY + ".pub", "filmkorn_known_hosts", "filmkorn_rsync_path",
             "filmkorn_destination_id", "filmkorn_revision", "filmkorn_change", OWNER, LABEL, PAIRING_APP)


class Busy(ValueError):
    """Another process owns the scan lock."""


def _read(path):
    try:
        return path.read_text().rstrip("\n")
    except FileNotFoundError:
        return ""


def _run(*args, **kwargs):
    # A scanner restart waits for controller verification and systemd readiness.
    timeout = 300 if "filmkorn-scanner.service" in args else 20
    return subprocess.run(args, check=True, capture_output=True, timeout=timeout,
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
            raise Busy("The scanner is busy. Stop the scan and try again.") from None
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


def active_ssh_options(user_host=None, destination=None):
    if not is_paired(user_host, destination):
        raise ValueError("Check the pairing on this scanner before transferring files.")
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


def _sync_directory(folder):
    fd = os.open(folder, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _write(path, data):
    if data is None:
        path.unlink(missing_ok=True)
        _sync_directory(path.parent)
        return
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as file:
        temp = Path(file.name)
        try:
            if file.write(data) != len(data):
                raise OSError("Incomplete settings write.")
            file.flush()
            os.fsync(file.fileno())
            os.replace(temp, path)
            _sync_directory(path.parent)
        finally:
            temp.unlink(missing_ok=True)


def _revoke_otp(session=None):
    if session is None:
        session = _read(OTP)
    if session:
        _run("sudo", "-n", OTP_HELPER, "revoke", session)


def _encode(data):
    return None if data is None else base64.b64encode(data).decode()


def _decode(data):
    return None if data is None else base64.b64decode(data, validate=True)


def _paths():
    paths = {p.name: p for p in _clear_pending()}
    paths.update({name: SSH / name for name in (*SSH_FILES, "authorized_keys", "filmkorn_unpaired",
                                                 QUARANTINE)})
    paths.update({name: APP / name for name in APP_FILES})
    return paths


def _contents(path):
    if path.is_symlink() or (path.exists() and not path.is_file()):
        raise ValueError("Expected regular files for the scanner's pairing settings.")
    return path.read_bytes() if path.exists() else None


def _complete(transaction, *, boot=False):
    if transaction["id"] != scanner_id() or transaction["host"] != _host_key():
        raise ValueError("The unfinished pairing belongs to another scanner.")
    paths = _paths()
    changes = {}
    for name, pair in transaction["changes"].items():
        path = paths[name]
        if _encode(_contents(path)) not in pair:
            raise ValueError(f"Pairing file changed during recovery. Check {name}.")
        changes[path] = _decode(pair[0 if transaction.get("rollback") else 1])
    sync = (APP / "lsyncd.active.conf").resolve().name == "lsyncd-ethernet.conf"
    refresh = transaction["refresh"] and not boot
    if refresh and sync:
        _run("sudo", "systemctl", "stop", "filmkorn-lsyncd.service")
    # Change incoming permissions last. Until then the old login still
    # works, and every file can be reconciled against the journal.
    for path in sorted(changes, key=lambda p: p.name == "authorized_keys"):
        _write(path, changes[path])
    if not boot and transaction["restart"]:
        action = "start" if transaction.get("rollback") else "restart"
        _run("sudo", "systemctl", action, "filmkorn-scanner.service")
    if refresh and sync and transaction.get("rollback"):
        _run("sudo", "systemctl", "start", "filmkorn-lsyncd.service")
    _write(SSH / JOURNAL, None)
    if refresh and not transaction.get("rollback"):
        try:
            _run("sudo", "bash", str(APP / "pairing/wired-discovery.sh"))
        except (OSError, subprocess.SubprocessError) as error:
            print(f"Could not refresh Ethernet discovery. {error}", file=sys.stderr)


def _apply(changes, *, restart=False, refresh=False):
    if (SSH / JOURNAL).exists():
        raise ValueError("Finish the previous pairing first.")
    transaction = dict(id=scanner_id(), host=_host_key(), restart=restart, refresh=refresh,
                       changes={p.name: [_encode(_contents(p)), _encode(data)]
                                for p, data in changes.items()})
    _write(SSH / JOURNAL, json.dumps(transaction).encode())
    try:
        _complete(transaction)
    except Exception:
        transaction["rollback"] = True
        _write(SSH / JOURNAL, json.dumps(transaction).encode())
        _complete(transaction)
        raise


def _host_key():
    fields = _read(HOST_KEY).split()
    if len(fields) < 2 or fields[0] != "ssh-ed25519":
        raise ValueError("Cannot identify the scanner's SSH host key.")
    return " ".join(fields[:2])


def _label(text):
    if not text.strip() or not text.isprintable():
        raise ValueError("Choose a scanner name on one line.")
    return text.strip()[:80].encode()


def display_name():
    if is_paired():
        text = _read(SSH / LABEL)
        if text and text != "Filmkorn" and text.isprintable():
            return text[:80]
    return "Unnamed Scanner"


def available():
    return (not any((SSH / name).exists() for name in (OWNER, JOURNAL, QUARANTINE, "filmkorn_reset"))
            and not _authorized(scanner_id())[0])


def _owner(identifier, control, changes):
    def value(path):
        return changes[path].decode().rstrip("\n") if path in changes else _read(path)

    private = SSH / IDENTITY
    data = changes[private] if private in changes else _contents(private)
    return dict(id=identifier, host=_host_key(), control=control,
                identity=hashlib.sha256(data or b"").hexdigest(),
                public=value(SSH / (IDENTITY + ".pub")), pin=value(SSH / "filmkorn_known_hosts"),
                user_host=value(APP / ".user_and_host"), destination=value(APP / ".scan_destination"),
                rsync=value(SSH / "filmkorn_rsync_path"), revision=value(SSH / "filmkorn_revision"))


def is_paired(user_host=None, destination=None):
    """EEPROM restores may supply folder names. They cannot establish trust."""
    try:
        if any((SSH / name).exists() for name in (QUARANTINE, "filmkorn_unpaired", "filmkorn_reset")):
            return False
        saved = json.loads(_read(SSH / OWNER) or "{}")
        if not saved:
            return False
        identifier = scanner_id()
        keys, _ = _authorized(identifier)
        return ((user_host is None or saved["user_host"] == user_host)
                and (destination is None or saved["destination"] == destination)
                and keys == [saved["control"]] and _owner(identifier, keys[0], {}) == saved
                and (SSH / IDENTITY).is_file() and bool(saved["public"])
                and saved["destination"] == _read(APP / ".host_path")
                and bool(_destination(saved["destination"])) and bool(_host(saved["user_host"])))
    except (OSError, ValueError, KeyError, TypeError):
        return False


def legacy_pairing():
    """Identify a pre-1.3 pairing for the display. Only the Mac can request import."""
    try:
        if (not (SSH / IDENTITY).is_file()
                or any((SSH / name).exists() for name in
                       (OWNER, JOURNAL, QUARANTINE, "filmkorn_unpaired", "filmkorn_reset", "filmkorn_pending.json"))):
            return None
        public = _read(SSH / (IDENTITY + ".pub"))
        if not public.startswith("ssh-ed25519 ") or not public.endswith(" pi@filmkorn-scanner"):
            return None
        host = _read(APP / ".user_and_host")
        _host(host)
        destination = _read(APP / ".scan_destination")
        _destination(destination)
        identifier = scanner_id()
        active, _ = _authorized(identifier)
        if len(active) != 1 or destination != _read(APP / ".host_path"):
            return None
        return hashlib.sha256("\n".join((identifier, host, active[0], public)).encode()).hexdigest()
    except (OSError, ValueError):
        return None


def pairing_app_copied(pairing, *, remember=False):
    """Remember a successful USB copy across sleep and restarts for this pairing only."""
    try:
        path = SSH / PAIRING_APP
        if path.is_file() and path.read_bytes() == pairing.encode():
            return True
        if remember:
            _write(path, pairing.encode())
            return True
    except OSError as exc:
        logging.warning("Could not save or read pairing app status: %s", exc)
    return False


def _quarantine(owner):
    # Limit removal to Filmkorn's generated entries. A migrated pairing may
    # still use the old Mac-specific comment instead of the scanner ID.
    path = SSH / "authorized_keys"
    previous = _contents(path) or b""
    kept = []
    legacy = owner.get("user_host", "").lower().removesuffix(".local")
    for line in previous.splitlines(keepends=True):
        fields = line.decode(errors="replace").split()
        exact_old_key = (len(fields) == 3 and legacy and " ".join(fields[:2]) == owner.get("control")
                         and fields[2].lower() == "scanning-" + legacy)
        if (re.fullmatch(rb"ssh-ed25519 [^ ]+ scanning-[0-9a-f]{16}", line.strip()) or
                exact_old_key or
                (line.startswith(b'restrict,expiry-time="') and
                 re.search(rb" filmkorn-pending-[0-9a-f]{16}$", line.strip()))):
            continue
        kept.append(line)
    _write(SSH / QUARANTINE, b"Reset pairing on this scanner before using the card.\n")
    if previous != b"".join(kept):
        _write(path, b"".join(kept))


def _reconcile(identifier, *, boot=False):
    journal = json.loads(_read(SSH / JOURNAL) or "{}")
    owner = json.loads(_read(SSH / OWNER) or "{}")
    pending = json.loads(_read(SSH / "filmkorn_pending.json") or "{}")
    auth = (_contents(SSH / "authorized_keys") or b"").decode(errors="replace")
    labels = re.findall(r"^ssh-ed25519 [^ ]+ scanning-([0-9a-f]{16})$", auth, re.MULTILINE)
    if ((SSH / QUARANTINE).exists() or any(unit != identifier for unit in labels)
            or any(entry and (entry["id"] != identifier or ("host" in entry and entry["host"] != _host_key()))
                   for entry in (owner, journal, pending))):
        _quarantine(owner)
        return False
    if journal:
        if not boot or RAMDISK.is_mount():
            _require_empty(RAMDISK)
        _complete(journal, boot=boot)
    if (SSH / OWNER).exists() and not (SSH / "filmkorn_reset").exists() and not is_paired():
        _quarantine(owner)
        return False
    return True


def reconcile(*, before_ssh=False):
    """Check grants before SSH starts, even if the RAM disk is not mounted."""
    if not SSH.is_dir():
        return True
    try:
        with _locked(fcntl.LOCK_EX):
            identifier = scanner_id()
            if not _reconcile(identifier, boot=True):
                return False
            if not (SSH / "filmkorn_reset").exists():
                _adopt_existing(identifier, None)
            return True
    except Busy:
        # A pairing or update can itself restart the scanner under this lock.
        if before_ssh:
            raise
        return is_paired()


def _adopt_existing(identifier, legacy_key):
    # The Mac requests import over its pinned SSH connection. Serial-bound
    # pairings from earlier builds can also be identified by their two keys.
    if (SSH / OWNER).exists() or (SSH / "filmkorn_unpaired").exists():
        return
    active, _ = _authorized(identifier)
    if len(active) != 1 or not (SSH / IDENTITY).is_file():
        return
    record = _owner(identifier, active[0], {})
    if legacy_key:
        if _key(legacy_key) != active[0]:
            raise ValueError("The old Mac control key does not match.")
    elif (not record["public"].endswith(" pi@filmkorn-" + identifier)
          or not record["pin"]
          or f"{active[0]} scanning-{identifier}" not in _read(SSH / "authorized_keys").splitlines()):
        return
    derived = _run("ssh-keygen", "-y", "-P", "", "-f", str(SSH / IDENTITY)).strip()
    if _key(derived) != _key(record["public"]):
        raise ValueError("The previous scanner key does not match.")
    if not record["public"] or not record["destination"] or record["destination"] != _read(APP / ".host_path"):
        raise ValueError("The previous pairing is incomplete.")
    _host(record["user_host"])
    _destination(record["destination"])
    _write(SSH / OWNER, json.dumps(record).encode())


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
                revision=_read(SSH / "filmkorn_revision"), expires=pending.get("expires"),
                control_key=pending["host_key"] if pending else next(iter(active), ""),
                destination=_read(APP / ".scan_destination") or _read(APP / ".host_path"),
                public_key=_read(SSH / (identity + ".pub")) if (SSH / identity).is_file() else "",
                rsync_path=rsync_path() if host else "")


def _prepare(identifier, request, key):
    host = request["user_host"]
    _host(host)
    current = _read(APP / ".user_and_host") if is_paired() else ""
    if current and current.lower() != host.lower():
        raise ValueError("Unpair the scanner from the other Mac first.")
    server_key = _key(request["server_key"])
    pending = _pending(identifier)
    if pending:
        if (pending["host_key"], pending["user_host"], pending["server_key"]) == (key, host, server_key):
            session = os.environ.get("FILMKORN_OTP_SESSION")
            if session and session != pending.get("otp"):
                pending["otp"] = session
                _write(SSH / "filmkorn_pending.json", json.dumps(pending).encode())
            return
        raise ValueError("Another pairing is in progress. Cancel it or wait ten minutes.")
    expires = int(time.time()) + 600
    state = dict(id=identifier, host_key=key, user_host=host, server_key=server_key, expires=expires,
                 host=_host_key(),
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
    if "label" in request:
        changes[SSH / LABEL] = _label(request["label"])
    elif pending.get("host_key") == key:
        changes[SSH / LABEL] = None
    changes[SSH / "filmkorn_rsync_path"] = (rsync + "\n").encode()
    changes[APP / ".scan_destination"] = changes[APP / ".host_path"] = (destination + "\n").encode()
    changes[APP / ".user_and_host"] = (host + "\n").encode()
    changes[SSH / "filmkorn_revision"] = revision.encode()
    changes[SSH / "filmkorn_change"] = None
    changes[SSH / "filmkorn_unpaired"] = None
    changes[SSH / OWNER] = json.dumps(_owner(identifier, key, changes)).encode()
    _revoke_otp(pending.get("otp", ""))
    _apply(changes, restart=True, refresh=True)


def _unpair(identifier, key=None):
    active, changes = _authorized(identifier, remove_active=key or True)
    if key is not None and key not in active:
        raise ValueError("This Mac does not own the active pairing.")
    changes.update(_clear_pending())
    changes[SSH / "filmkorn_unpaired"] = b""
    for name in (*SSH_FILES, QUARANTINE):
        changes[SSH / name] = None
    for name in APP_FILES:
        changes[APP / name] = None
    _revoke_otp()
    _apply(changes, restart=key is not None, refresh=True)


def factory_reset():
    """Remove the pairing during physical reset. The caller must hold idle()."""
    SSH.mkdir(mode=0o700, exist_ok=True)
    identifier = scanner_id()
    if not _reconcile(identifier, boot=True):
        _write(SSH / JOURNAL, None)
    _unpair(identifier)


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
                or (not _pending(identifier) and not (SSH / JOURNAL).exists())):
            raise ValueError("Start pairing again on the scanner.")
    elif operation == "status" and set(request) == {"id", "host_key"}:
        # A lost commit reply can leave the Mac's transfer key expired while
        # frames are queued. Let the same Mac confirm the committed pairing.
        with _locked(fcntl.LOCK_SH):
            if not (SSH / JOURNAL).exists() and is_paired():
                state = _status(identifier)
                if (state["control_key"] == request["host_key"] and
                        _pending(identifier).get("host_key") != request["host_key"]):
                    return state
    with idle():
        SSH.mkdir(mode=0o700, exist_ok=True)
        if not _reconcile(identifier):
            raise ValueError("This card belongs to another scanner. Reset the pairing on the scanner.")
        if not forced and operation == "status" and "legacy_key" in request:
            state = _status(identifier)
            if _key(request["legacy_key"]) != state["control_key"]:
                raise ValueError("The old Mac control key does not match.")
            if state["pending"] or any(request.get(field) != state[field]
                                       for field in ("destination", "user_host", "public_key")):
                raise ValueError("Pairing details changed. Import again with the latest Mac pairing app.")
            _adopt_existing(identifier, request["legacy_key"])
            if not is_paired():
                raise ValueError("Could not verify the old pairing.")
            return state
        if operation == "status" and "begin_change" not in request:
            staged = forced or ("host_key" in request and
                                _key(request["host_key"]) == _pending(identifier).get("host_key"))
            return _status(identifier, staged=staged)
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
            if "label" in request and request["label"] != _read(SSH / LABEL):
                if _key(request["host_key"]) != state["control_key"]:
                    raise ValueError("Only the paired Mac can rename this scanner.")
                _write(SSH / LABEL, _label(request["label"]))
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
            elif operation == "rename":
                if not is_paired() or key != _status(identifier)["control_key"]:
                    raise ValueError("Only the paired Mac can rename this scanner.")
                _write(SSH / LABEL, _label(request["label"]))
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
        if sys.argv[1] == "reconcile":
            reconcile(before_ssh=True)
        elif sys.argv[1] == "available":
            print(int(available()))
        else:
            print(json.dumps(dispatch(sys.argv[1], json.load(sys.stdin))))
    except (OSError, ValueError, KeyError, IndexError, subprocess.SubprocessError) as error:
        sys.exit(str(error))
