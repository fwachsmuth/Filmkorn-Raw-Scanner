"""Pairings shared by the Mac app and the command-line helpers."""

import base64
from contextlib import contextmanager
import fcntl
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile
import time

SOURCE = Path(__file__).resolve().parents[1]


def alias(scanner_id):
    if not isinstance(scanner_id, str) or not re.fullmatch("[0-9a-f]{16}", scanner_id):
        raise ValueError("Invalid scanner ID.")
    return f"filmkorn-scanner-{scanner_id}.local"


def _line(value, field):
    if not isinstance(value, str) or not value.strip() or re.search(r"[\x00-\x1f\x7f]", value):
        raise ValueError(f"Invalid {field}.")
    return value


def _public(key):
    fields = _line(key, "SSH public key").split()
    if len(fields) >= 2 and fields[0] == "ssh-ed25519":
        blob = base64.b64decode(fields[1], validate=True)
        if len(blob) == 51 and blob.startswith(b"\x00\x00\x00\x0bssh-ed25519\x00\x00\x00\x20"):
            return " ".join(fields[:2])
    raise ValueError("Expected an Ed25519 public key.")


def _read(path):
    if path.is_symlink() or (path.exists() and not path.is_file()):
        raise ValueError(f"Expected a regular file at {path}.")
    try:
        return path.read_bytes()
    except FileNotFoundError:
        return b""


def _write(path, data):
    if _read(path) == data:
        return
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as tmp:
        try:
            tmp.write(data)
            tmp.flush()
            os.fsync(tmp.fileno())
            os.replace(tmp.name, path)
        finally:
            Path(tmp.name).unlink(missing_ok=True)


def _directory(path):
    if path.is_symlink():
        raise ValueError(f"Expected a directory at {path}, found a symbolic link.")
    if not path.parent.exists():
        _directory(path.parent)
    path.mkdir(mode=0o700, exist_ok=True)


def _destination(path):
    folder = Path(_line(os.fspath(path), "scan destination"))
    if not folder.is_absolute():
        raise ValueError("Choose an absolute path for the scan destination.")
    try:
        folder = folder.resolve()
    except RuntimeError:
        raise ValueError(f"Cannot resolve the link at {folder}.") from None
    if folder in (Path("/"), Path("/Volumes")) or str(folder).endswith(" "):
        raise ValueError("Select an existing folder on the Mac.")
    return folder


def _authorized(data, record, remove=False):
    key = _public(record["public_key"]).encode()
    entry = key + b" pi@" + alias(record["id"]).encode()
    legacy = key + b" pi@filmkorn-scanner"
    permanent = entry if record["legacy"] else b"restrict " + entry
    managed = permanent
    temporary = re.compile(rb'restrict,expiry-time="[0-9]{14}Z" ' + re.escape(entry))
    if record["pending"] and not record["legacy"]:
        stamp = time.strftime("%Y%m%d%H%M%SZ", time.gmtime(record["expires"]))
        managed = f'restrict,expiry-time="{stamp}" '.encode() + entry
    result = []
    found = False
    for line in data.splitlines(keepends=True):
        content = line.rstrip(b"\r\n")
        if (content == permanent or (not record["legacy"] and temporary.fullmatch(content))
                or (record["legacy"] and content == legacy and (not remove or record["pending"]))):
            if not remove and not found:
                # The final registry write can fail after the key is already permanent.
                result.append((permanent if content == permanent else managed) + b"\n")
            found = True
        elif not remove and not content.lstrip().startswith(b"#") and key.split()[1] in content.split():
            raise ValueError("The scanner key already has a different entry in authorized_keys.")
        else:
            result.append(line)
    if not remove and not found:
        if record["legacy"]:
            raise ValueError("The scanner's transfer key does not match the old Mac pairing.")
        result.insert(0, managed + b"\n")
    return b"".join(result)


def _config(data, scanner_id, remove=False):
    name = alias(scanner_id)
    folder = f"~/.ssh/filmkorn-scanner/{scanner_id}"
    # Restore the global scope for any options above the user's first Host line.
    block = f"""# Filmkorn {scanner_id}
Host {name}
  User pi
  IdentityFile {folder}/id_ed25519
  IdentitiesOnly yes
  IdentityAgent none
  ControlPath none
  StrictHostKeyChecking yes
  UserKnownHostsFile {folder}/known_hosts
  GlobalKnownHostsFile /dev/null
  UpdateHostKeys no
Host *
# End Filmkorn {scanner_id}
""".encode()
    if remove:
        return data.replace(block, b"")
    if block in data:
        return data
    for line in data.splitlines():
        fields = line.lower().replace(b"=", b" ").split()
        if fields[:1] == [b"host"] and name.encode() in fields:
            raise ValueError(f"An SSH entry for {name} already exists. Check ~/.ssh/config.")
    return block + data


class LegacyFolder(ValueError):
    """The user must confirm that an older scanner has stopped writing here."""


class Registry:
    def __init__(self):
        home = Path.home()
        self.root = Path(os.environ.get("FILMKORN_CONFIG_DIR") or
                         home / "Library/Application Support/Filmkorn Scanner")
        self.path = self.root / "scanners.json"
        self.ssh = home / ".ssh"
        self.legacy_key = self.ssh / "id_filmkorn-scanner_ed25519"
        self.legacy_hosts = self.ssh / "known_hosts"
        self.authorized = self.ssh / "authorized_keys"
        self.config = self.ssh / "config"

    def __enter__(self):
        _directory(self.root)
        fd = os.open(self.root / ".registry.lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
        self.lock = os.fdopen(fd, "r+")
        try:
            try:
                fcntl.flock(self.lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise ValueError("Another Filmkorn helper is open. Finish there and try again.") from None
            self.records = {}
            self.imported = False
            self.retired = []
            if self.path.exists() or self.path.is_symlink():
                saved = json.loads(_read(self.path))
                if (not isinstance(saved, dict) or saved.get("version") != 1
                        or not isinstance(saved.get("scanners"), dict)):
                    raise ValueError(f"Cannot read the scanner list in {self.path}.")
                self.records = saved["scanners"]
                self.imported = saved.get("imported") is True
                self.retired = saved.get("retired", [])
                if not isinstance(self.retired, list) or not all(isinstance(p, str) for p in self.retired):
                    raise ValueError(f"Invalid folder list in {self.path}.")
                for scanner_id, record in self.records.items():
                    if not isinstance(record, dict) or record.get("id") != scanner_id:
                        raise ValueError(f"Invalid scanner entry in {self.path}.")
                    self._validate(record)
                for unit, record in list(self.records.items()):
                    if record.get("forgetting"):
                        self.forget(unit)
            return self
        except BaseException:
            self.lock.close()
            raise

    def __exit__(self, *args):
        self.lock.close()

    def _save(self, records):
        imported = self.imported or any(r["legacy"] and not r["pending"] for r in records.values())
        data = {"version": 1, "imported": imported, "scanners": records, "retired": self.retired}
        _write(self.path, (json.dumps(data, indent=2, sort_keys=True) + "\n").encode())
        self.records = records
        self.imported = imported

    def key(self, scanner_id):
        alias(scanner_id)
        directory = self.ssh / "filmkorn-scanner" / scanner_id
        if directory.is_symlink() or directory.parent.is_symlink() or self.ssh.is_symlink():
            raise ValueError("Cannot store scanner credentials in a symbolic link.")
        return directory / "id_ed25519"

    def pin(self, scanner_id):
        path = self.key(scanner_id).with_name("known_hosts")
        if scanner_id in self.records and (path.exists() or path.is_symlink()):
            saved = _read(path)
            if not self.records[scanner_id].get("preparing"):
                expected = f"{alias(scanner_id)} {self.records[scanner_id]['host_key']}\n".encode()
                if saved != expected:
                    raise ValueError("The SSH host key differs from the saved scanner pairing.")
        return path

    def ensure_key(self, scanner_id):
        private = self.key(scanner_id)
        _directory(private.parent)
        if not _read(private):
            if scanner_id in self.records or private.exists():
                raise ValueError(f"Cannot find the control key for {alias(scanner_id)}.")
            with tempfile.TemporaryDirectory(dir=private.parent) as temp:
                key = Path(temp) / "key"
                subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-f", str(key),
                                "-N", "", "-C", f"scanning-{scanner_id}"], check=True, stderr=subprocess.PIPE)
                _write(private, key.read_bytes())
        public = subprocess.check_output(["ssh-keygen", "-y", "-P", "", "-f", str(private)],
                                         text=True, stderr=subprocess.PIPE).strip()
        _public(public)
        _write(private.with_suffix(".pub"), (public + "\n").encode())
        return public

    def check_destination(self, scanner_id, path, *, require_online=True, importing=False):
        alias(scanner_id)
        folder = _destination(path)
        if require_online:
            if folder.parts[:2] == ("/", "Volumes") and not Path(*folder.parts[:3]).is_mount():
                raise ValueError(f"Connect the drive for {folder} before continuing.")
            if not folder.is_dir() or not os.access(folder, os.W_OK | os.X_OK):
                raise ValueError(f"Cannot write to {folder}. Check that the drive is connected.")
        taken = [(r["label"], r[field]) for other, r in self.records.items() if other != scanner_id
                 for field in ("destination", "reserved_destination") if field in r]
        if not importing and not self.imported:
            for root in {self.root, SOURCE}:
                if (root / ".paired").is_file():
                    old = _read(root / ".scan_destination").decode().rstrip("\r\n")
                    if old and str(_destination(old)) not in self.retired:
                        taken.append((None, old))
        for label, destination in taken:
            saved = _destination(destination)
            if folder == saved or (folder.exists() and saved.exists() and folder.samefile(saved)):
                if label is None:
                    raise LegacyFolder(str(saved))
                raise ValueError(f"{label} already uses {folder}. Choose another folder.")
        return str(folder)

    def retire_folder(self, path):
        self.retired.append(str(_destination(path)))
        self._save(self.records)

    @staticmethod
    def _validate(record):
        alias(record.get("id"))
        _line(record.get("label"), "scanner name")
        _line(record.get("user_host"), "Mac login")
        for field in ("destination", "reserved_destination"):
            if field == "reserved_destination" and field not in record:
                continue
            if not Path(_line(record.get(field), "scan destination")).is_absolute():
                raise ValueError("Invalid scan destination.")
        if record.get("preparing"):
            if not record.get("pending") or record.get("legacy"):
                raise ValueError("Invalid pairing request.")
            _public(record.get("server_key"))
        else:
            _public(record.get("public_key"))
            _public(record.get("host_key"))
        if not all(isinstance(record.get(k), bool) for k in ("pending", "legacy")):
            raise ValueError("Invalid scanner pairing status.")
        if record["pending"] and not record["legacy"] and not isinstance(record.get("expires"), int):
            raise ValueError("Missing expiry for an unfinished pairing.")

    def prepare(self, scanner_id, user_host, destination, label, server_key):
        # The scanner may accept a key even if its reply never reaches this Mac.
        record = dict(id=scanner_id, user_host=user_host, destination=destination, label=label,
                      server_key=_public(server_key), preparing=True, pending=True, legacy=False,
                      expires=int(time.time()) + 600)
        self._validate(record)
        self._save({**self.records, scanner_id: record})
        return record

    def _install(self, status, host_key, label, legacy=False, *, expires=None):
        if status.get("protocol") != 1:
            raise ValueError("The scanner uses an unsupported pairing protocol.")
        record = {field: status.get(field) for field in ("id", "user_host", "destination", "public_key")}
        record.update(host_key=_public(host_key), label=label, pending=True, legacy=legacy)
        if not legacy:
            # A scanner on a direct cable may not have network time yet.
            record["expires"] = int(time.time()) + 600 if expires is None else expires
        self._validate(record)
        scanner_id = record["id"]
        online = not legacy and scanner_id not in self.records
        checked = self.check_destination(scanner_id, record["destination"], require_online=online,
                                         importing=legacy)
        if not legacy:
            record["destination"] = checked
        for other, saved in self.records.items():
            if other == scanner_id:
                if saved.get("preparing"):
                    if any(saved[k] != record[k] for k in ("user_host", "destination", "label")):
                        raise ValueError("The pairing request changed.")
                elif saved != record:
                    raise ValueError(f"An existing pairing for {alias(scanner_id)} differs.")
            elif not saved.get("preparing") and (saved["host_key"] == record["host_key"] or
                  _public(saved["public_key"]) == _public(record["public_key"])):
                raise ValueError(f"This scanner shares an SSH key with {saved['label']}.")

        private = self.key(scanner_id)
        pin = self.pin(scanner_id)
        trust = f"{alias(scanner_id)} {record['host_key']}\n".encode()
        if _read(pin) not in (b"", trust):
            raise ValueError("The scanner's SSH host key has changed.")
        authorized = _authorized(_read(self.authorized), record)
        config = _config(_read(self.config), scanner_id)
        if legacy:
            source = _read(self.legacy_key)
            if not source or _read(private) not in (b"", source):
                raise ValueError("Cannot identify the old Mac control key.")
            _directory(private.parent)
            _write(private, source)
        if not _read(private):
            raise ValueError("Create the Mac control key before pairing.")
        self.ensure_key(scanner_id)
        # A lost SSH reply may mean the scanner has already saved this pairing.
        self._save({**self.records, scanner_id: record})
        _write(pin, trust)
        _write(self.config, config)
        _write(self.authorized, authorized)
        return record

    @contextmanager
    def pair(self, status, host_key, label):
        record = self._install(status, host_key, label)
        yield record
        self.finish(record["id"])

    def resume(self, scanner_id):
        record = self.records[scanner_id]
        if not record["pending"]:
            raise ValueError("This scanner is already paired.")
        return self._install(dict(record, protocol=1), record["host_key"],
                             record["label"], record["legacy"], expires=record.get("expires"))

    def finish(self, scanner_id):
        record = dict(self.records[scanner_id], pending=False)
        record.pop("expires", None)
        if not record["legacy"]:
            _write(self.authorized, _authorized(_read(self.authorized), record))
        self._save({**self.records, scanner_id: record})
        return record

    def confirm_destination(self, scanner_id, path, revision):
        """Reconcile a lost reply even if the old drive has since been unplugged."""
        record = self.records[scanner_id].copy()
        if path not in (record["destination"], record.get("reserved_destination")):
            raise ValueError("The scanner reports an unexpected folder. Check the pairing.")
        self.check_destination(scanner_id, path, require_online=False)
        if "reserved_destination" in record:
            if not isinstance(revision, str):
                raise ValueError("Update the scanner to verify the folder change.")
            if "change_id" in record:
                committed = path == record["reserved_destination"] and revision == record["change_id"]
                cancelled = path == record["destination"] and revision == record["prior_revision"]
                if not (committed or cancelled):
                    raise ValueError("Cannot verify the last folder change. Both folders stay reserved.")
                record.pop("change_id")
                record.pop("prior_revision")
            record.pop("reserved_destination")
            record["destination"] = path
            self._save({**self.records, scanner_id: record})
        return record

    def reserve_destination(self, scanner_id, path, change_id, revision):
        """Keep both folders reserved until the scanner confirms which one it uses."""
        record = self.records[scanner_id].copy()
        if record["pending"] or "reserved_destination" in record:
            raise ValueError("Test the connection before changing the scan folder again.")
        destination = self.check_destination(scanner_id, path)
        record["change_id"] = change_id
        record["prior_revision"] = revision
        record["reserved_destination"] = destination
        self._save({**self.records, scanner_id: record})
        return destination

    def update(self, scanner_id, destination=None, label=None, user_host=None):
        record = self.records[scanner_id].copy()
        if destination is not None:
            if "reserved_destination" in record:
                raise ValueError("Test the connection to confirm the previous change.")
            record["destination"] = self.check_destination(scanner_id, destination)
        if label is not None:
            record["label"] = label
        if user_host is not None:
            record["user_host"] = user_host
        self._validate(record)
        self._save({**self.records, scanner_id: record})
        return record

    def forget(self, scanner_id):
        record = self.records[scanner_id]
        private = self.key(scanner_id)
        if not record.get("forgetting"):
            self._save({**self.records, scanner_id: dict(record, forgetting=True)})
        if not record.get("preparing"):
            authorized = _authorized(_read(self.authorized), record, remove=True)
            config = _config(_read(self.config), scanner_id, remove=True)
            _write(self.authorized, authorized)
            _write(self.config, config)
        for path in (private, private.with_suffix(".pub"), private.with_name("known_hosts")):
            path.unlink(missing_ok=True)
        if private.parent.is_dir() and not any(private.parent.iterdir()):
            private.parent.rmdir()
        records = self.records.copy()
        del records[scanner_id]
        self._save(records)

    def legacy_pins(self):
        if not self.legacy_hosts.is_file():
            return []
        found = subprocess.run(["ssh-keygen", "-F", "filmkorn-scanner.local",
                                "-f", str(self.legacy_hosts)], capture_output=True)
        pins, revoked = set(), set()
        for line in found.stdout.splitlines():
            fields = line.split()
            if len(fields) >= 4 and fields[0] == b"@revoked" and fields[2] == b"ssh-ed25519":
                revoked.add(_public(b" ".join(fields[2:4]).decode()))
            elif len(fields) >= 3 and fields[1] == b"ssh-ed25519":
                if (fields[0].startswith(b"|1|") or
                        b"filmkorn-scanner.local" in fields[0].lower().split(b",")):
                    pins.add(_public(b" ".join(fields[1:3]).decode()))
        return sorted(pins - revoked)

    def legacy_matches(self, host_key):
        return self.legacy_key.is_file() and self.legacy_pins() == [_public(host_key)]

    def begin_migration(self, status, host_key, user_host, label):
        """Call only after a pinned SSH login with the old Mac key."""
        if (status.get("pending") or status.get("user_host") != user_host or
                not self.legacy_matches(host_key)):
            raise ValueError("Cannot match the old pairing to this Mac and scanner.")
        # Both copies of .scan_destination can be stale. Use the scanner's value.
        return self._install(status, host_key, label, legacy=True)
