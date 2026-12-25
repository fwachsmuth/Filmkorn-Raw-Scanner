#!/usr/bin/python3
"""Isolate Mac pairing and local maintenance logins from the normal SSH service."""

import fcntl
import ipaddress
import os
from pathlib import Path
import pwd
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
SSH_PORT = 2225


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


def revoke(expected=None, *, keep_shell=False):
    if not SESSION.exists():
        return
    session = SESSION.read_text()
    if expected is not None and session != expected:
        return
    name = unit(session)
    if keep_shell:
        # serve_shell closes the listening socket before starting sshd. Once
        # signed in, the client can finish even if another login is offered.
        try:
            connected = login_marker(session).stat().st_size > 0
        except FileNotFoundError:
            connected = False
        if connected:
            SESSION.unlink()
            return

    def inactive():
        return run("systemctl", "show", "-p", "ActiveState", "--value", name) in ("inactive", "failed")

    if not inactive():
        run("systemctl", "stop", name)
        if not inactive():
            raise RuntimeError("Pairing is still active")
    SESSION.unlink()


def activate(session, code, endpoint=None):
    name = unit(session)
    if endpoint is None:
        if not re.fullmatch("[0-9]{6}", code):
            raise ValueError("Invalid pairing code")
        lifetime = "--property=RuntimeMaxSec=120s"
        listener = ["listen", session]
    else:
        interface, address = endpoint
        if interface not in ("eth0", "wlan0") or not re.fullmatch("[0-9]{10}", code):
            raise ValueError("Invalid SSH access request")
        ip = ipaddress.IPv4Address(address)
        if ip.is_unspecified or ip.is_multicast or ip.is_loopback:
            raise ValueError("Invalid SSH address")
        # The scanner watches this directory until systemd removes it on logout.
        lifetime = f"--property=RuntimeDirectory=filmkorn-ssh-{session}"
        listener = ["listen-ssh", session, interface, str(ip)]
    revoke()
    retire_legacy()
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
                lifetime, "--property=TimeoutStopSec=1s",
                "--property=KillMode=control-group", "--property=BindsTo=filmkorn-scanner.service",
                "--property=After=filmkorn-scanner.service",
                f"--property=BindReadOnlyPaths={shadow}:/etc/shadow",
                f"--setenv=FILMKORN_SHADOW={shadow}", HELPER, *listener)
        except BaseException:
            revoke(session)
            raise


def sshd(session, *, shell=False):
    unit(session)
    command = ["/usr/sbin/sshd", "-f", "/dev/null", "-h", HOST_KEY]
    if shell:
        options = ("PermitTTY yes", "MaxAuthTries 3", "ClientAliveInterval 15", "ClientAliveCountMax 3",
                   f"ForceCommand {HELPER} shell {session}")
    else:
        options = ("PermitTTY no", "MaxAuthTries 1", f"ForceCommand FILMKORN_OTP_SESSION={session} {PREPARE}")
    for option in ("UsePAM no", "AllowUsers pi", "PermitRootLogin no", "AuthenticationMethods password",
                   "PasswordAuthentication yes", "PermitEmptyPasswords no", "PubkeyAuthentication no",
                   "KbdInteractiveAuthentication no", "DisableForwarding yes", "PermitUserRC no",
                   "MaxSessions 1", "LoginGraceTime 120", *options):
        command.extend(["-o", option])
    return command


def login_marker(session):
    unit(session)
    return RUN / f"filmkorn-ssh-{session}" / "connected"


def shell(session):
    # sshd runs this as pi after authentication. Hide the password on HDMI.
    account = pwd.getpwnam("pi")
    if os.getuid() != account.pw_uid or os.geteuid() != account.pw_uid:
        raise RuntimeError("Only pi may open a temporary shell")
    login_marker(session).write_text("1")
    program = account.pw_shell
    if "SSH_ORIGINAL_COMMAND" in os.environ:
        os.execl(program, program, "-c", os.environ["SSH_ORIGINAL_COMMAND"])
    os.execl(program, "-" + Path(program).name)


def serve_shell(server, command, marker):
    # Allow one connection. Starting a handshake must not restart the clock.
    deadline = time.monotonic() + 120
    server.settimeout(120)
    try:
        connection, _peer = server.accept()
    except TimeoutError:
        return
    server.close()
    with connection, subprocess.Popen([*command, "-i"], stdin=connection, stdout=connection) as child:
        try:
            child.wait(timeout=max(0, deadline - time.monotonic()))
        except subprocess.TimeoutExpired:
            if not marker.stat().st_size:
                child.kill()
            # An authenticated shell lasts until logout or scanner service shutdown.
            child.wait()


def listen(session, endpoint=None):
    # Refuse to use the host password database if mount isolation is unavailable.
    if not os.path.samefile(os.environ["FILMKORN_SHADOW"], "/etc/shadow"):
        raise RuntimeError("The temporary password is unavailable")
    command = sshd(session, shell=endpoint is not None)
    run(*command, "-t")
    if endpoint is None:
        interface, address, port = "eth0", "0.0.0.0", 2222
    else:
        interface, address = endpoint
        port = SSH_PORT
        marker = login_marker(session)
        marker.touch(mode=0o644, exist_ok=False)
        os.chown(marker, pwd.getpwnam("pi").pw_uid, -1)
    with socket.socket() as server:
        server.setsockopt(socket.SOL_SOCKET, socket.SO_BINDTODEVICE, interface.encode() + b"\0")
        server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        server.bind((address, port))
        server.listen(1)
        with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as notify:
            path = os.environ["NOTIFY_SOCKET"]
            notify.sendto(b"READY=1", "\0" + path[1:] if path.startswith("@") else path)
        if endpoint is not None:
            return serve_shell(server, command, marker)
        # One login at a time. systemd enforces the deadline even during login.
        for _ in range(5):
            connection, _peer = server.accept()
            with connection:
                result = subprocess.run([*command, "-i"], stdin=connection, stdout=connection)
            if result.returncode == 0:
                return
            time.sleep(1)


def main(action, session=None, *endpoint):
    if action == "shell":
        return shell(session)
    if action == "listen-ssh":
        return listen(session, endpoint)
    if action == "listen" and not endpoint:
        return listen(session)
    with (RUN / "filmkorn-otp.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if action == "activate":
            activate(session, sys.stdin.readline(8).rstrip("\n"))
        elif action == "ssh":
            activate(session, sys.stdin.readline(12).rstrip("\n"), endpoint)
            print(SSH_PORT)
        elif action == "dismiss-ssh" and session:
            revoke(session, keep_shell=True)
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
