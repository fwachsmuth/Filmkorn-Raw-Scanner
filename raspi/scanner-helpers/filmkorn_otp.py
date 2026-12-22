#!/usr/bin/python3
"""Offer one short-lived, Ethernet-only SSH command to an unpaired Mac."""

import fcntl
import os
from pathlib import Path
import re
import socket
import subprocess
import sys
import tempfile
import time


HELPER = "/usr/local/sbin/filmkorn-otp"
RUN = Path("/run")
SESSION = RUN / "filmkorn-otp.session"
OLD_MARKER = Path("/var/lib/filmkorn/otp_expires_at")
OLD_CONFIG = Path("/etc/ssh/sshd_config.d/filmkorn-password.conf")
HOST_KEY = "/etc/ssh/ssh_host_ed25519_key"
PREPARE = "/usr/bin/python3 /home/pi/Filmkorn-Raw-Scanner/raspi/pairing/manage.py prepare"


def run(*args, data=None):
    return subprocess.run(args, check=True, input=data, capture_output=True,
                          text=True, timeout=8).stdout.strip()


def retire_legacy(boot=False):
    # Older releases wrote a real login password. Ignore the old wall-clock expiry.
    if OLD_MARKER.exists() or OLD_CONFIG.exists():
        OLD_MARKER.parent.mkdir(exist_ok=True)
        OLD_MARKER.touch()
        run("passwd", "-l", "pi")
        if run("passwd", "-S", "pi").split()[:2] != ["pi", "L"]:
            raise RuntimeError("The previous pairing password is still active")
        OLD_CONFIG.unlink(missing_ok=True)
        if not boot:
            run("/usr/sbin/sshd", "-t")
            run("systemctl", "reload", "ssh")
        OLD_MARKER.unlink()


def unit(session):
    if not re.fullmatch("[a-f0-9]{32}", session):
        raise ValueError("Invalid pairing session")
    return f"filmkorn-otp-{session}.service"


def revoke(expected=None):
    if not SESSION.exists():
        return
    session = SESSION.read_text()
    if expected is not None and session != expected:
        return
    name = unit(session)

    def inactive():
        return run("systemctl", "show", "-p", "ActiveState", "--value", name) in ("inactive", "failed")

    if not inactive():
        run("systemctl", "stop", name)
        if not inactive():
            raise RuntimeError("Pairing is still active")
    SESSION.unlink()


def activate(session, code):
    name = unit(session)
    revoke()
    retire_legacy()
    if not re.fullmatch("[0-9]{6}", code):
        raise ValueError("Invalid pairing code")
    # Only the temporary daemon sees this password. A failed launch cannot
    # enable password login on port 22, on the console or after reboot.
    with tempfile.TemporaryDirectory(dir=RUN) as temp:
        shadow = Path(temp) / "shadow"
        password = run("openssl", "passwd", "-6", "-stdin", data=code + "\n")
        if not password.startswith("$6$"):
            raise RuntimeError("Cannot set the temporary password")
        shadow.write_text(f"pi:{password}:::::::\n")
        shadow.chmod(0o600)
        marker = Path(temp) / "session"
        marker.write_text(session)
        marker.chmod(0o644)
        marker.replace(SESSION)
        try:
            run("systemd-run", "--quiet", "--collect", "--unit=" + name,
                "--service-type=notify", "--property=TimeoutStartSec=5s",
                "--property=RuntimeMaxSec=120s", "--property=TimeoutStopSec=1s",
                "--property=KillMode=control-group", "--property=BindsTo=filmkorn-scanner.service",
                "--property=After=filmkorn-scanner.service",
                f"--property=BindReadOnlyPaths={shadow}:/etc/shadow",
                f"--setenv=FILMKORN_SHADOW={shadow}", HELPER, "listen", session)
        except BaseException:
            revoke(session)
            raise


def sshd(session):
    unit(session)
    command = ["/usr/sbin/sshd", "-f", "/dev/null", "-h", HOST_KEY]
    for option in ("UsePAM no", "AllowUsers pi", "PermitRootLogin no", "AuthenticationMethods password",
                   "PasswordAuthentication yes", "PermitEmptyPasswords no", "PubkeyAuthentication no",
                   "KbdInteractiveAuthentication no", "DisableForwarding yes", "PermitTTY no",
                   "PermitUserRC no", "MaxAuthTries 1", "MaxSessions 1", "LoginGraceTime 120",
                   f"ForceCommand FILMKORN_OTP_SESSION={session} {PREPARE}"):
        command.extend(["-o", option])
    return command


def listen(session):
    # Refuse to use the host password database if mount isolation is unavailable.
    if not os.path.samefile(os.environ["FILMKORN_SHADOW"], "/etc/shadow"):
        raise RuntimeError("The temporary password is unavailable")
    command = sshd(session)
    run(*command, "-t")
    with socket.socket() as server:
        server.setsockopt(socket.SOL_SOCKET, socket.SO_BINDTODEVICE, b"eth0\0")
        server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        server.bind(("0.0.0.0", 2222))
        server.listen(1)
        with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as notify:
            address = os.environ["NOTIFY_SOCKET"]
            notify.sendto(b"READY=1", "\0" + address[1:] if address.startswith("@") else address)
        # One login at a time. systemd enforces the deadline even during login.
        for _ in range(5):
            connection, _peer = server.accept()
            with connection:
                result = subprocess.run([*command, "-i"], stdin=connection, stdout=connection)
            if result.returncode == 0:
                return
            time.sleep(1)


def main(action, session=None):
    if action == "listen":
        listen(session)
        return
    with (RUN / "filmkorn-otp.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if action == "activate":
            activate(session, sys.stdin.readline(8).rstrip("\n"))
        elif action == "revoke":
            revoke(session)
        elif action in ("boot", "migrate"):
            retire_legacy(boot=action == "boot")
        else:
            raise ValueError("Invalid pairing command")


if __name__ == "__main__":
    try:
        main(*sys.argv[1:])
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError):
        sys.exit("Could not change temporary SSH access. Check the pairing service.")
