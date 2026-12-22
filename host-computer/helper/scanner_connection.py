"""Use the selected Ethernet endpoint for every step of a pairing."""

from pathlib import Path
import ipaddress
import json
import re
import subprocess
import tempfile

from registry import alias

COMMAND = "python3 ~/Filmkorn-Raw-Scanner/raspi/pairing/manage.py"
MONITOR = "cat ~/.config/filmkorn/remote.key"


class LoginError(ValueError):
    """A pinned key login failed before the pairing helper could reply."""


def _public(key):
    return " ".join(key.split()[:2])


def _remote(endpoint, command, pin, identity, data=""):
    name = alias(endpoint.id)
    if endpoint.hostname != name:
        raise ValueError("The scanner name and ID do not match.")
    bootstrap = identity is None
    args = ["/usr/bin/ssh", "-T", "-F", "/dev/null", "-o", endpoint.ssh_proxy(2222 if bootstrap else 22),
            "-o", "HostKeyAlias=" + name, "-o", "HostKeyAlgorithms=ssh-ed25519",
            "-o", "GlobalKnownHostsFile=/dev/null", "-o", "UpdateHostKeys=no",
            "-o", "HashKnownHosts=no", "-o", 'UserKnownHostsFile="' + str(pin) + '"',
            "-o", "ConnectTimeout=6", "-o", "IdentityAgent=none", "-o", "IdentitiesOnly=yes"]
    if bootstrap:
        args += ["-o", "StrictHostKeyChecking=ask", "-o", "PubkeyAuthentication=no",
                 "-o", "PreferredAuthentications=password",
                 "-o", "NumberOfPasswordPrompts=1"]
    else:
        args += ["-o", "StrictHostKeyChecking=yes", "-o", "BatchMode=yes", "-i", str(identity)]
    result = subprocess.run([*args, "pi@" + name, command], input=data, text=True,
                            stdout=subprocess.PIPE, stderr=None if bootstrap else subprocess.PIPE,
                            timeout=150 if bootstrap else 330)
    if result.returncode:
        if result.returncode == 255:
            if bootstrap:
                raise ValueError("Use the current pairing app and scanner software. Check the fingerprint and two-minute password.")
            raise LoginError("Cannot verify the scanner over Ethernet. Check the cable and pairing. "
                             "If you replaced the SD card, verify the scanner before pairing again.")
        if command == MONITOR:
            raise ValueError("Open Remote Control in the scanner settings first.")
        if result.returncode in (2, 127):
            raise ValueError("This scanner needs the 1.3 pairing software.")
        details = (result.stderr or "").strip().splitlines()
        message = details[-1] if details else "Pairing failed. See the message above."
        raise ValueError("".join(c for c in message if c.isprintable())[:500])
    return result.stdout.strip()


def _call(endpoint, op, pin, identity, **fields):
    reply = _remote(endpoint, COMMAND + " " + op, pin, identity,
                    json.dumps(dict(id=endpoint.id, **fields)))
    state = json.loads(reply)
    if (not isinstance(state, dict) or state.get("id") != endpoint.id or state.get("protocol") != 1
            or not isinstance(state.get("pending"), bool)
            or not all(isinstance(state.get(field), str) for field in
                       ("public_key", "destination", "user_host", "control_key"))):
        raise ValueError("The scanner returned an unexpected ID or pairing version.")
    return state


class Connection:
    def __init__(self, registry, endpoint):
        self.reg = registry
        self.endpoint = endpoint
        self.id = endpoint.id
        if not self.id:
            raise ValueError("Update this scanner to 1.3 before pairing.")

    def call(self, op, **fields):
        return _call(self.endpoint, op, self.reg.pin(self.id), self.reg.key(self.id), **fields)

    def import_existing(self, user_host, label):
        pins = self.reg.legacy_pins()
        if len(pins) != 1 or not self.reg.legacy_key.is_file():
            raise ValueError("Cannot identify a unique previous pairing on this Mac.")
        key = subprocess.check_output(["ssh-keygen", "-y", "-P", "", "-f", str(self.reg.legacy_key)],
                                      text=True)
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "known_hosts"
            path.write_text(f"{alias(self.id)} {pins[0]}\n")
            status = _call(self.endpoint, "status", path, self.reg.legacy_key, legacy_key=_public(key))
        if _public(key) != status["control_key"]:
            raise ValueError("The Mac key does not match the previous pairing.")
        return self.reg.migrate(status, pins[0], user_host, label)

    def pair(self, user_host, destination, label, rsync_path, server_key):
        if self.id in self.reg.records:
            raise ValueError("This scanner is already in your list.")
        destination = self.reg.check_destination(self.id, destination)
        private = self.reg.key(self.id)
        created = not private.exists() and not private.with_suffix(".pub").exists()
        self.reg.ensure_key(self.id)
        record = self.reg.prepare(self.id, user_host, destination, label, server_key)
        try:
            return self._prepare(record, rsync_path)
        except (KeyboardInterrupt, ValueError):
            # A cancelled prompt with no accepted key must still allow legacy import.
            if (created and self.reg.records.get(self.id, {}).get("preparing")
                    and not self.reg.pin(self.id).exists()):
                self.reg.forget(self.id)
            raise

    def _prepare(self, record, rsync_path, *, retry=False):
        key = _public(self.reg.ensure_key(self.id))
        path = self.reg.pin(self.id)
        status = None
        if retry and path.exists():
            try:
                status = self.call("status", host_key=key)
            except (LoginError, FileNotFoundError):
                # The pending login may have expired. Keep the same host pin
                # and control key when the operator supplies a fresh password.
                pass
        if status is None:
            status = _call(self.endpoint, "prepare", path, None, host_key=key,
                           server_key=record["server_key"], user_host=record["user_host"])
        fields = path.read_text().split()
        if (len(fields) != 3 or fields[0] != alias(self.id) or fields[1] != "ssh-ed25519"
                or status["control_key"] != key or status["user_host"] != record["user_host"]
                or not status["pending"]):
            raise ValueError("Could not verify the new pairing. Check the scanner ID.")
        status["destination"] = self.reg.check_destination(self.id, record["destination"])
        with self.reg.pair(status, " ".join(fields[1:]), record["label"]):
            self._commit(record["destination"], rsync_path)
        return self.reg.records[self.id]

    def _verify(self, status, *, pending=False):
        record = self.reg.records[self.id]
        if (status["pending"] != pending or status["user_host"] != record["user_host"]
                or (record.get("preparing") and not pending)
                or (not record.get("preparing") and _public(status["public_key"]) != _public(record["public_key"]))
                or status["control_key"] != _public(self.reg.ensure_key(self.id))):
            raise ValueError("The scanner and Mac have different pairing details. Check the scanner ID.")

    def _commit(self, destination, rsync_path, change_id=""):
        status = self.call("commit", destination=destination, rsync_path=rsync_path, change_id=change_id,
                           host_key=_public(self.reg.ensure_key(self.id)),
                           user_host=self.reg.records[self.id]["user_host"])
        self._verify(status)
        if status["destination"] != destination:
            raise ValueError("The scanner reported a different destination. Test the connection again.")

        if change_id and status.get("revision") != change_id:
            raise ValueError("The scanner did not confirm the folder change. Test the connection again.")
        return status

    def resume(self, rsync_path):
        if self.reg.records[self.id].get("preparing"):
            return self._prepare(self.reg.records[self.id], rsync_path, retry=True)
        record = self.reg.resume(self.id)
        status = self.call("status", host_key=_public(self.reg.ensure_key(self.id)))
        self._verify(status, pending=status["pending"])
        if status["pending"]:
            self.reg.check_destination(self.id, record["destination"])
            self._commit(record["destination"], rsync_path)
        elif status["destination"] != record["destination"]:
            raise ValueError("The scanner has a different destination. Check which Mac is paired.")
        return self.reg.finish(self.id)

    def change_destination(self, path, rsync_path):
        path = self.reg.check_destination(self.id, path)
        state = self.call("status", begin_change=_public(self.reg.ensure_key(self.id)))
        self._verify(state)
        change = state.get("change_id")
        revision = state.get("revision")
        if (not isinstance(change, str) or not re.fullmatch("[0-9a-f]{32}", change)
                or not isinstance(revision, str)):
            raise ValueError("Update the scanner before changing its scan folder.")
        self.reg.confirm_destination(self.id, state["destination"], revision)
        self.reg.reserve_destination(self.id, path, change, revision)
        result = self._commit(path, rsync_path, change)
        return self.reg.confirm_destination(self.id, result["destination"], result["revision"])

    def test(self):
        state = self.call("test")
        self._verify(state)
        # Reconcile a destination change whose final SSH reply was lost.
        return self.reg.confirm_destination(self.id, state["destination"], state.get("revision"))

    def unpair(self):
        state = self.call("status", host_key=_public(self.reg.ensure_key(self.id)))
        self._verify(state, pending=state["pending"])
        operation = "cancel" if state["pending"] else "unpair"
        try:
            result = self.call(operation, host_key=_public(self.reg.ensure_key(self.id)))
        except (ConnectionError, subprocess.TimeoutExpired, ValueError) as error:
            raise ValueError(f"{error} Removal was not confirmed. Retry Unpair. "
                             "If you verified removal on the scanner, choose Forget on this Mac.") from error
        if result["pending"] or (operation == "unpair" and result["public_key"]):
            raise ValueError("The scanner did not confirm removal. The Mac pairing was kept.")
        self.reg.forget(self.id)

    def open_monitor(self):
        key = _remote(self.endpoint, MONITOR, self.reg.pin(self.id), self.reg.key(self.id))
        if not re.fullmatch("[a-f0-9]{64}", key):
            raise ValueError("Enable Remote Control on the scanner first.")
        address = ipaddress.IPv4Address(self.endpoint.address)
        # Keep the private link out of process arguments and the Terminal.
        subprocess.run(["/usr/bin/osascript", "-"], input=f'open location "http://{address}:8777/#remote={key}"\n',
                       text=True, stderr=subprocess.DEVNULL, check=True)
