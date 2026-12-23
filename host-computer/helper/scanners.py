"""Terminal interface for the Filmkorn pairing app and its command-line tools."""

import argparse
import os
from pathlib import Path
import pwd
import shlex
import socket
import subprocess
import sys

from registry import LegacyFolder, Registry
from scanner_connection import Connection
from wired_scanner import discover

HERE = Path(__file__).resolve().parent
SERVER_KEY = Path("/etc/ssh/ssh_host_ed25519_key.pub")
ERRORS = (ValueError, OSError, subprocess.SubprocessError)


def mac_login():
    name = subprocess.check_output(["/usr/sbin/scutil", "--get", "LocalHostName"], text=True).strip()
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
        print("Receiving scans requires Remote Login and Homebrew rsync 3 on this Mac.")
        if not yes("Run Mac setup now?"):
            return None
        subprocess.run(["bash", str(HERE / "setup_mac.sh")], check=True)
        path = receiver()
        if not path:
            raise ValueError("Check Remote Login and the Homebrew rsync installation.")
    return path


def yes(prompt):
    return input(prompt + " [y/N] ").strip().lower() in ("y", "yes")


def folder(reg, identifier, supplied=None):
    raw = supplied or input("Drag the scan folder here and press Return. ").strip()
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
    print("Scan destination   " + path)
    return path if yes("Use this folder?") else None


def describe(reg, endpoints):
    devices = {device.id: device for device in endpoints if device.id}
    identifiers = list(reg.records) + [unit for unit in devices if unit not in reg.records]
    for index, unit in enumerate(identifiers, 1):
        record = reg.records.get(unit)
        device = devices.get(unit)
        code = unit[-6:].upper()
        if sum(other.endswith(unit[-6:]) for other in identifiers) > 1:
            code = unit.upper()
        name = record["label"] if record else "Filmkorn"
        state = "Offline"
        if device:
            state = ("Connected" if record else
                     "Paired on scanner" if device.available is False else "Available")
            if device.version:
                state += "  " + device.version
        if record and record["pending"]:
            state += "  ·  Finish pairing"
        print(f"  {index:>2}   {name}   {code}    {state}")
        if record:
            print("       " + record["destination"])
            if record.get("reserved_destination"):
                print("       Test the connection to confirm a folder change.")
    if any(not entry.id for entry in endpoints):
        print("\nAn older scanner is connected. Update it to 1.3 to manage it here.")
    if not identifiers:
        print("No 1.3 scanners found. Check Ethernet and wake the scanner.")
    return identifiers, devices


def choose(reg, endpoints, args):
    identifiers, devices = describe(reg, endpoints)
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
        answer = input("\nScanner number, [R]efresh or [Q]uit   ").strip().lower()
        if answer == "r":
            return "refresh", None
        if answer in ("", "q"):
            return None, None
        if not answer.isdecimal() or not 1 <= int(answer) <= len(identifiers):
            raise ValueError("Choose a scanner number from the list.")
        unit = identifiers[int(answer) - 1]
    return unit, devices.get(unit)


def menu(record, online):
    if not record:
        choices = {"p": "Pair", "i": "Import existing pairing"}
    else:
        choices = {}
        if online:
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
    answer = input("Choose an action   ").strip().lower() or "b"
    if answer not in choices:
        raise ValueError("Choose one of the letters above.")
    return dict(p="pair", i="import", c="resume", t="test", d="destination", o="open",
                u="unpair", f="forget", r="rename", b="back")[answer]


def perform(reg, unit, device, args):
    record = reg.records.get(unit)
    label = record["label"] if record else "Filmkorn"
    title = f"{label}  {unit[-6:].upper()}"
    print(f"\n{title}   ({unit})")
    action = menu(record, bool(device)) if args.action == "manage" else args.action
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
        name = input("New name   ").strip()
        if name:
            reg.update(unit, label=name)
        return
    if not device:
        raise ValueError("This scanner is offline. Check its Ethernet connection.")
    link = Connection(reg, device)
    if action in ("import", "pair", "resume"):
        print("Pair only devices you trust. Your Mac can run commands as pi on the scanner.")
        print("The scanner can run commands as you on this Mac, including outside the scan folder.")
    if action == "import":
        if yes("Verify the old SSH keys and add this scanner to your list?"):
            imported = link.import_existing(mac_login(), label)
            print("Kept your previous destination   " + imported["destination"])
    elif action == "pair":
        path = setup()
        if not path:
            return
        label = input("Scanner name (optional)   ").strip() or label
        destination = folder(reg, unit, args.path)
        if not destination:
            return
        print(f"\nOn scanner {unit[-6:].upper()}, open Settings → SSH / Pairing.")
        print("Check the ID and the start of the SHA256 fingerprint on its display.")
        print("Only type yes if both match. Then enter the six-digit password.")
        link.pair(mac_login(), destination, label, path, SERVER_KEY.read_text().removesuffix("\n"))
        print("Paired. The scanner will restart.")
    elif action == "unpair":
        if yes(f"Remove the pairing with {title} on both devices? Your scans will stay in place."):
            link.unpair()
            print("Pairing removed.")
    elif action == "resume":
        path = setup()
        if path:
            link.resume(path)
            print("Pairing complete.")
    elif action == "destination":
        path = setup()
        if path:
            destination = folder(reg, unit, args.path)
            if destination:
                link.change_destination(destination, path)
                print("Destination updated. The scanner will restart.")
    elif action == "test":
        verified = link.test()
        print("Test file transferred and verified in " + verified["destination"])
    elif action == "open":
        link.open_monitor()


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
    with Registry() as reg:
        while True:
            print("\nFilmkorn Scanner   ·   Looking on Ethernet…", flush=True)
            try:
                unit, device = choose(reg, discover(), args)
                if not unit:
                    return
                if unit == "refresh":
                    continue
                perform(reg, unit, device, args)
                if args.action != "manage":
                    return
                if not reg.records and not yes("Return to the scanner list?"):
                    return
            except ERRORS as error:
                if args.action != "manage":
                    raise
                print(f"\n{error}", file=sys.stderr)
                if any(record["pending"] for record in reg.records.values()):
                    print("Choose Continue pairing to retry. If the code expired, verify the scanner "
                          "and forget the incomplete entry before starting again.")
                if not yes("Return to the scanner list?"):
                    return 1


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (EOFError, KeyboardInterrupt):
        sys.exit("\nStopped. Reopen the app to check unfinished pairings.")
    except ERRORS as error:
        sys.exit(str(error))
