"""Use the Pi's serial number so copying an SD card never copies its ID."""

from pathlib import Path
import re


def scanner_id():
    try:
        serial = Path("/proc/device-tree/serial-number").read_text().strip("\x00\n ").lower()
    except OSError:
        serial = ""
    if not re.fullmatch(r"[0-9a-f]{16}", serial) or not int(serial, 16):
        raise ValueError("Could not read the Raspberry Pi serial number.")
    return serial


def short_id():
    return scanner_id()[-6:].upper()


if __name__ == "__main__":
    print(scanner_id())
