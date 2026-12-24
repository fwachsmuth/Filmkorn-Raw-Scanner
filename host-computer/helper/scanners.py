"""Terminal interface for the Filmkorn pairing app and its command-line tools."""

import argparse
import logging
from logging.handlers import RotatingFileHandler
import os
from pathlib import Path
import pwd
import shlex
import socket
import subprocess
import sys

from registry import LegacyFolder, Registry
from scanner_connection import Connection
from terminal_input import number
from wired_scanner import discover

HERE = Path(__file__).resolve().parent
SERVER_KEY = Path("/etc/ssh/ssh_host_ed25519_key.pub")
ERRORS = (ValueError, OSError, subprocess.SubprocessError)
log = logging.getLogger("filmkorn.pairing")
LOG_PATH = Path.home() / "Library/Logs/Filmkorn Scanner/Pairing.log"


class PairingLog(RotatingFileHandler):
    def _open(self):
        def private(path, flags):
            return os.open(path, flags | os.O_NOFOLLOW, 0o600)
        return open(self.baseFilename, self.mode, encoding=self.encoding, opener=private)


def start_log():
    # Use fixed events and error types. Command lines and subprocess output
    # can contain private paths, hostnames, pairing data and remote links.
    logging.raiseExceptions = False
    try:
        LOG_PATH.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        if LOG_PATH.parent.is_symlink() or LOG_PATH.is_symlink():
            return
        handler = PairingLog(LOG_PATH, maxBytes=256*1024, backupCount=2, encoding="utf-8")
        handler.setFormatter(logging.Formatter("%(asctime)s  %(levelname)s  %(message)s"))
        log.addHandler(handler)
        log.setLevel(logging.INFO)
    except OSError:
        pass


def color(text, style, stream=sys.stdout):
    if stream.isatty() and "NO_COLOR" not in os.environ and os.getenv("TERM") != "dumb":
        return f"\033[{style}m{text}\033[0m"
    return text


def heading(text):
    print("\n  " + color(text, "1") + "\n", flush=True)


def success(text, path=None):
    print("\n  " + color("✓  " + text, "1;32"))
    if path:
        print("     " + str(path))
    print(flush=True)


def failure(error):
    log.error("operation failed (%s, errno=%s)", type(error).__name__, getattr(error, "errno", None))
    if isinstance(error, subprocess.TimeoutExpired):
        message = "The scanner didn’t respond in time. Check Ethernet and try again."
    elif isinstance(error, subprocess.SubprocessError):
        message = "The Mac couldn’t finish this step. Check Remote Login and try again."
    elif isinstance(error, OSError) and not error.args:
        message = "Check your Ethernet cable and the scan drive."
    else:
        message = "".join(c for c in str(error) if c.isprintable())[:500]
    print("\n  " + color(message, "1;31", sys.stderr), file=sys.stderr)
    if any(isinstance(handler, PairingLog) for handler in log.handlers):
        print("  Support log   ~/Library/Logs/Filmkorn Scanner/Pairing.log\n", file=sys.stderr)


def scanner_name(unit, label, *, show_id=False, full_id=False):
    code = unit.upper() if full_id else unit[-6:].upper()
    if not label or label in ("Filmkorn", "Unnamed Scanner"):
        return "Unnamed Scanner " + code
    return f"{label}   ·   {code}" if show_id else label


def code_instructions(device, label):
    heading("Connect " + scanner_name(device.id, label, show_id=True))
    name = scanner_name(device.id, label)
    if getattr(device, "available", None) is True:
        try:
            from pairing_code import request_display
            if request_display(device):
                log.info("pairing page opened")
                print("  Enter the six digits on the scanner display.\n")
                return
        except (ImportError, OSError, ValueError) as exc:
            log.info("manual pairing page (%s, errno=%s)", type(exc).__name__, getattr(exc, "errno", None))
    print(f"  On {name}, hold Stop for two seconds.")
    print("  Open Settings → Connections → Pair with Mac.\n")


def paired(reg, unit):
    record = reg.records[unit]
    if record["pending"]:
        raise ValueError("Pairing is unfinished. Choose Continue pairing.")
    success(f"{scanner_name(unit, record['label'])} is paired. Scans will arrive in", record["destination"])
    print("  Move the Target Switch on the scanner to its upward position.\n")


def mac_login():
    name = subprocess.check_output(["/usr/sbin/scutil", "--get", "LocalHostName"],
                                   text=True, stderr=subprocess.PIPE).strip()
    return f"{pwd.getpwuid(os.getuid()).pw_name}@{name}.local"


def receiver():
    for path in ("/opt/homebrew/bin/rsync", "/usr/local/bin/rsync"):
        if os.access(path, os.X_OK) and SERVER_KEY.is_file():
            try:
                with socket.create_connection(("127.0.0.1", 22), timeout=2):
                    return path
            except OSError:
                break
    return None


def setup():
    path = receiver()
    if not path:
        log.info("Mac setup required")
        print("  To receive scans, this Mac needs Remote Login and Homebrew rsync 3.")
        if not yes("Run Mac setup now?"):
            return None
        subprocess.run(["bash", str(HERE / "setup_mac.sh")], check=True)
        path = receiver()
        if not path:
            raise ValueError("Check Remote Login and the Homebrew rsync installation.")
    return path


def yes(prompt, *, default=False):
    hint = " [Y/n] " if default else " [y/N] "
    answer = input("  " + prompt + hint).strip().lower()
    return default if not answer else answer in ("y", "yes")


def folder(reg, identifier, label, supplied=None):
    name = scanner_name(identifier, label)
    raw = supplied or input(f"  Drag a destination folder for scans from {name} here   ").strip()
    if not supplied and not Path(raw).is_dir():
        parts = shlex.split(raw)
        if len(parts) == 1:
            raw = parts[0]
    if not raw:
        raise ValueError("No folder selected.")
    try:
        path = reg.check_destination(identifier, raw)
    except LegacyFolder as old:
        print(f"An earlier pairing used {old}. Import that pairing if it still works.")
        if not yes("Has the previous scanner stopped using this folder permanently?"):
            return None
        reg.retire_folder(str(old))
        path = reg.check_destination(identifier, raw)
    print("\n  " + path)
    return path if yes("Use this folder?", default=True) else None


def describe(reg, endpoints, *, detailed=False):
    devices = {device.id: device for device in endpoints if device.id}
    identifiers = list(reg.records) + [unit for unit in devices if unit not in reg.records]
    titles = []
    for index, unit in enumerate(identifiers, 1):
        record = reg.records.get(unit)
        device = devices.get(unit)
        collision = sum(other.endswith(unit[-6:]) for other in identifiers) > 1
        name = record["label"] if record else None
        title = scanner_name(unit, name, show_id=True, full_id=collision)
        titles.append(title)
        state = "Offline"
        if device:
            state = ("Connected" if record else
                     "Paired on scanner" if device.available is False else "Available")
            if detailed and device.version:
                state += "  " + device.version
        if record and record["pending"]:
            state += "  ·  Finish pairing"
        print(f"  {index:>2}   {title}    {state}")
        if record:
            if detailed:
                print("       " + record["destination"])
            if record.get("reserved_destination"):
                print("       Test the connection to confirm a folder change.")
    if any(not entry.id for entry in endpoints):
        print("\nAn older scanner is connected. Update it to 1.3 to manage it here.")
    if not identifiers:
        print("No 1.3 scanners found. Check Ethernet and wake the scanner.")
    return identifiers, devices, titles


def choose(reg, endpoints, args):
    log.info("discovery: %d wired device(s), %d saved", len(endpoints), len(reg.records))
    if args.id and args.action != "list":
        devices = {d.id: d for d in endpoints if d.id}
        identifiers = list(dict.fromkeys([*reg.records, *devices]))
    else:
        identifiers, devices, titles = describe(reg, endpoints, detailed=args.action == "list")
    if args.action == "list":
        return None, None
    if args.id:
        matches = [unit for unit in identifiers if unit.endswith(args.id.lower())]
        if len(matches) != 1 or len(args.id) not in (6, 16):
            raise ValueError("Use a unique scanner ID from the list.")
        unit = matches[0]
    elif len(identifiers) == 1 and (args.action != "manage" or not reg.records):
        unit = identifiers[0]
    else:
        print()
        answer = number("  Scanner number or ↑↓, [R]efresh, [Q]uit   ", rows=titles).strip().lower()
        if answer == "r":
            return "refresh", None
        if answer in ("", "q"):
            return None, None
        if not answer.isdecimal() or not 1 <= int(answer) <= len(identifiers):
            raise ValueError("Choose a scanner number from the list.")
        unit = identifiers[int(answer) - 1]
    return unit, devices.get(unit)


def menu(record, device):
    if not record:
        choices = {"p": "Pair"}
        if getattr(device, "available", None) is not True:
            choices["i"] = "Import a pairing from before 1.3"
    else:
        choices = {}
        if device:
            if record["pending"]:
                choices.update(c="Continue pairing", u="Cancel or unpair")
            else:
                choices.update(t="Test connection", d="Change destination", o="Open Remote Control",
                               u="Unpair")
        if not record["pending"]:
            choices["r"] = "Rename"
        choices["f"] = "Forget on this Mac"
    choices["b"] = "Back"
    for letter, name in choices.items():
        print(f"  [{letter.upper()}] {name}")
    answer = input("\n  Choose an action   ").strip().lower() or "b"
    if answer not in choices:
        raise ValueError("Choose one of the letters above.")
    return dict(p="pair", i="import", c="resume", t="test", d="destination", o="open",
                u="unpair", f="forget", r="rename", b="back")[answer]


def perform(reg, unit, device, args):
    record = reg.records.get(unit)
    label = record["label"] if record else "Unnamed Scanner"
    title = scanner_name(unit, label, show_id=True)
    heading(title)
    if record and args.action == "manage":
        print("  " + record["destination"] + "\n")
    action = menu(record, device) if args.action == "manage" else args.action
    log.info("%s %s", unit[-6:].upper(), action)
    if action == "back":
        return
    if action in ("pair", "import") and record:
        raise ValueError("This scanner is already in your list.")
    if action not in ("pair", "import") and not record:
        raise ValueError("Pair this scanner or import its existing pairing first.")
    if action == "forget":
        print("This removes the entry and transfer access on this Mac. The scanner keeps its settings.")
        if yes(f"Forget {title} and remove its keys on this Mac?"):
            reg.forget(unit)
            print("Removed from this Mac.")
        return
    if action == "rename":
        name = input("  New name   ").strip()
        if name:
            if not name.isprintable() or len(name) > 80:
                raise ValueError("Choose a scanner name up to 80 characters on one line.")
            if device:
                Connection(reg, device).rename(name)
                success("Renamed to " + name)
            else:
                reg.update(unit, label=name)
                success("Name saved on this Mac. Choose Test connection when the scanner is online.")
        return
    if not device:
        raise ValueError("This scanner is offline. Check its Ethernet connection.")
    link = Connection(reg, device)
    if action in ("import", "pair"):
        print("  Only pair a scanner you trust. Each device can run commands")
        print("  on the other, including outside the scan folder.\n")
    if action == "import":
        if not yes("Check the old pairing and add this scanner?"):
            return
        imported = link.import_existing(mac_login(), label)
        success("Pairing imported. Scans will arrive in", imported["destination"])
    elif action == "pair":
        path = setup()
        if not path:
            return
        label = input("  Scanner name (optional)   ").strip() or label
        if not label.isprintable() or len(label) > 80:
            raise ValueError("Choose a scanner name up to 80 characters on one line.")
        destination = folder(reg, unit, label, args.path)
        if not destination:
            return
        code_instructions(device, label)
        link.pair(mac_login(), destination, label, path, SERVER_KEY.read_text().removesuffix("\n"))
        paired(reg, unit)
    elif action == "unpair":
        if not yes(f"Unpair {title} on both devices? Your scans will stay in place."):
            return
        link.unpair()
        success("Pairing removed.")
    elif action == "resume":
        path = setup()
        if not path:
            return
        if record.get("preparing"):
            print("  If asked for a code, open Connections → Pair with Mac on the scanner again.\n")
        link.resume(path)
        paired(reg, unit)
    elif action == "destination":
        path = setup()
        if not path:
            return
        destination = folder(reg, unit, label, args.path)
        if not destination:
            return
        link.change_destination(destination, path)
        success("Scan folder updated", destination)
    elif action == "test":
        verified = link.test()
        success("Test file received and verified", verified["destination"])
    elif action == "open":
        link.open_monitor()
    return action


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("manage", "list", "pair", "import", "test", "destination",
                                          "rename", "unpair", "forget", "resume", "open"),
                        nargs="?", default="manage")
    parser.add_argument("--id", help="scanner ID or its last six digits")
    parser.add_argument("-p", "--path", help="existing scan folder")
    args = parser.parse_args()
    if sys.platform != "darwin":
        parser.error("Use this pairing app on a Mac.")
    start_log()
    log.info("started %s", args.action)
    with Registry() as reg:
        while True:
            heading("Filmkorn Scanner")
            try:
                endpoints = discover()
                unit, device = choose(reg, endpoints, args)
                if not unit:
                    return
                if unit == "refresh":
                    continue
                action = perform(reg, unit, device, args)
                if action:
                    log.info("%s %s complete", unit[-6:].upper(), action)
                if args.action != "manage":
                    return
                if action in ("pair", "import", "resume"):
                    unfinished = any(d.id and (d.id not in reg.records or reg.records[d.id]["pending"])
                                     for d in endpoints)
                    if not unfinished or not yes("Manage another scanner?"):
                        return
                if not reg.records and not yes("Return to the scanner list?"):
                    return
            except ERRORS as error:
                if args.action != "manage":
                    raise
                failure(error)
                if any(record["pending"] for record in reg.records.values()):
                    print("  Choose Continue pairing. For a new code, reopen Connections → Pair with Mac.\n")
                if not yes("Return to the scanner list?"):
                    return 1


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (EOFError, KeyboardInterrupt):
        log.info("cancelled")
        print("\n  Cancelled.")
        sys.exit(130)
    except ERRORS as error:
        failure(error)
        sys.exit(1)
