"""Use the selected Ethernet endpoint for every step of a pairing."""

from contextlib import contextmanager
import errno
import ipaddress
import json
import logging
import os
from pathlib import Path
import re
import subprocess
import tempfile

from registry import alias, _public as checked_public
from terminal_input import number

log = logging.getLogger("filmkorn.pairing")
log.addHandler(logging.NullHandler())
log.propagate = False
COMMAND = "python3 ~/Filmkorn-Raw-Scanner/raspi/pairing/manage.py"
MONITOR = "cat ~/.config/filmkorn/remote.key"


class LoginError(ValueError):
    """A pinned key login failed before the pairing helper could reply."""


def _public(key):
    return " ".join(key.split()[:2])


def _read_code():
    prompt = "  Pairing code (6 digits)   "
    while True:
        code = number(prompt).replace(" ", "")
        if not code:
            raise KeyboardInterrupt
        if re.fullmatch("[0-9]{6}", code):
            return code
        prompt = "  Enter all six digits or press Return to cancel   "


def _verify_scanner(endpoint, pin, code):
    try:
        from pairing_code import scanner_key
        key = checked_public(scanner_key(endpoint, code))
    except ImportError:
        raise ValueError("The pairing app is incomplete. Use the latest copy from Filmkorn Tools.") from None
    except (ValueError, OSError) as exc:
        log.warning("scanner verification failed (%s, errno=%s)", type(exc).__name__, getattr(exc, "errno", None))
        if isinstance(exc, ConnectionRefusedError):
            raise ValueError("Open Connections → Pair with Mac on the scanner and leave it open "
                             "while you enter the code.") from None
        if isinstance(exc, OSError) and exc.errno in (errno.EHOSTUNREACH, errno.ENETUNREACH,
                                                     errno.EPERM, errno.EACCES):
            raise ValueError("This Mac found the scanner but couldn’t reach it. "
                             "Check Ethernet and local network access, then reopen the pairing app.") from None
        raise ValueError("Couldn’t verify the code. Open Connections → Pair with Mac again for a new code. "
                         "Check that the scanner and Mac app are up to date.") from None
    expected = f"{alias(endpoint.id)} {key}\n"
    if pin.exists():
        if pin.read_text() != expected:
            log.error("saved scanner key mismatch")
            raise ValueError("The scanner’s identity changed. Check the scanner and its SD card.")
    else:
        with pin.open("x") as f:
            f.write(expected)
    log.info("scanner identity verified")


@contextmanager
def _askpass(code):
    # OpenSSH can request the code once. Only the pipe carries it, never
    # command arguments, process environment, shell history or file contents.
    with tempfile.TemporaryDirectory() as temp:
        script = Path(temp) / "askpass"
        script.write_text('#!/bin/sh\nIFS= read -r code < "$0.pipe" || exit 1\nprintf "%s\\n" "$code"\n')
        script.chmod(0o700)
        pipe = str(script) + ".pipe"
        os.mkfifo(pipe, 0o600)
        fd = os.open(pipe, os.O_RDWR | os.O_NONBLOCK)
        try:
            os.write(fd, (code + "\n").encode("ascii"))
            yield dict(os.environ, SSH_ASKPASS=str(script), SSH_ASKPASS_REQUIRE="force", LC_ALL="C")
        finally:
            os.close(fd)


def _remote(endpoint, command, pin, identity, data=""):
    name = alias(endpoint.id)
    if endpoint.hostname != name:
        raise ValueError("The scanner name and ID do not match.")
    bootstrap = identity is None
    args = ["/usr/bin/ssh", "-T", "-F", "/dev/null", "-o", endpoint.ssh_proxy(2222 if bootstrap else 22),
            "-o", "HostKeyAlias=" + name, "-o", "HostKeyAlgorithms=ssh-ed25519",
            "-o", "GlobalKnownHostsFile=/dev/null", "-o", "UpdateHostKeys=no",
            "-o", "HashKnownHosts=no", "-o", 'UserKnownHostsFile="' + str(pin) + '"',
            "-o", "ConnectTimeout=6", "-o", "IdentityAgent=none", "-o", "IdentitiesOnly=yes",
            "-o", "StrictHostKeyChecking=yes", "-o", "LogLevel=ERROR"]
    target = ["pi@" + name, command]
    log.info("request %s", command.split()[-1] if command.startswith(COMMAND + " ") else "remote")
    if bootstrap:
        if command != COMMAND + " prepare":
            raise ValueError("Only pairing can use a temporary code.")
        code = _read_code()
        _verify_scanner(endpoint, pin, code)
        print("\n  Pairing…", flush=True)
        args += ["-o", "PubkeyAuthentication=no",
                 "-o", "PreferredAuthentications=password",
                 "-o", "NumberOfPasswordPrompts=1"]
        with _askpass(code) as env:
            result = subprocess.run(args + target, input=data, text=True, capture_output=True,
                                    timeout=25, env=env)
    else:
        args += ["-o", "BatchMode=yes", "-i", str(identity)]
        result = subprocess.run(args + target, input=data, text=True, capture_output=True, timeout=330)
    if result.returncode:
        log.warning("SSH exit %d", result.returncode)
        if result.returncode == 255:
            if bootstrap:
                raise ValueError("Pairing stopped. Check Ethernet and open Connections → Pair with Mac for a fresh code.")
            raise LoginError("Cannot verify the scanner over Ethernet. Check the cable and pairing. "
                             "If you replaced the SD card, verify the scanner before pairing again.")
        if command == MONITOR:
            raise ValueError("Open Remote Control in the scanner settings first.")
        if result.returncode in (2, 127):
            raise ValueError("This scanner needs the 1.3 pairing software.")
        details = (result.stderr or "").strip().splitlines()
        message = details[-1] if details else "The scanner couldn’t finish pairing. Check Ethernet and try again."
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
                                      text=True, stderr=subprocess.PIPE)
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "known_hosts"
            path.write_text(f"{alias(self.id)} {pins[0]}\n")
            status = _call(self.endpoint, "status", path, self.reg.legacy_key)
        if _public(key) != status["control_key"]:
            raise ValueError("The Mac key does not match the previous pairing.")
        # Reserve the folder and check the transfer key before enabling scans.
        record = self.reg.begin_migration(status, pins[0], user_host, label)
        return self._finish_import(record)

    def _finish_import(self, record):
        state = self.call("status", legacy_key=_public(self.reg.ensure_key(self.id)),
                          public_key=record["public_key"], user_host=record["user_host"],
                          destination=record["destination"])
        self._verify(state)
        if state["destination"] != record["destination"]:
            raise ValueError("The scan folder changed during import. Check the pairing.")
        return self.reg.finish(self.id)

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
        except (KeyboardInterrupt, EOFError, ValueError):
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
                           user_host=self.reg.records[self.id]["user_host"],
                           label=self.reg.records[self.id]["label"])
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
        if record["legacy"]:
            return self._finish_import(record)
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
        state = self.call("test", label=self.reg.records[self.id]["label"],
                          host_key=_public(self.reg.ensure_key(self.id)))
        self._verify(state)
        # Reconcile a destination change whose final SSH reply was lost.
        return self.reg.confirm_destination(self.id, state["destination"], state.get("revision"))

    def rename(self, label):
        state = self.call("rename", label=label, host_key=_public(self.reg.ensure_key(self.id)))
        self._verify(state)
        self.reg.update(self.id, label=label)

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
