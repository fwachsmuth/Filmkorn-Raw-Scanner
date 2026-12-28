"""Verify the connected ATmega328P and protect its EEPROM across chip erase."""

import argparse
import fcntl
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time


CONTROLLER = Path(__file__).resolve().parents[1] / "scan-controller"
IMAGE = CONTROLLER / "build/arduino.avr.pro/scan-controller.ino.with_bootloader.hex"
BACKUPS = Path("/var/lib/filmkorn/controller")
UPDATE = Path("/var/lib/filmkorn/update")
SCANNER_UNIT = Path("/etc/systemd/system/filmkorn-scanner.service")
PROGRAMMER = ["/usr/local/bin/avrdude", "-C", str(CONTROLLER / "avrdude_gpio.conf"),
              "-p", "atmega328p", "-c", "raspberry_pi_gpio"]
MISMATCH = 3


def header_chip(devices=Path("/sys/bus/gpio/devices")):
    """Find the 40-pin header before AVRDUDE drives reset and SPI."""
    # The Pi 5's RP1 can be gpiochip0 or gpiochip4 depending on the kernel.
    drivers = {"brcm,bcm2711-gpio", "raspberrypi,rp1-gpio"}
    matches = []
    for chip in devices.glob("gpiochip[0-9]*"):
        try:
            compatible = (chip / "of_node/compatible").read_text().split("\0")
        except FileNotFoundError:
            continue
        if drivers.intersection(compatible):
            matches.append(chip.name)
    if len(matches) != 1:
        raise RuntimeError(f"Cannot identify the scanner GPIO header. Found {matches}")
    return matches[0]


def image_segments(path):
    """Read the addresses specified in the Arduino Intel HEX file. Gaps are unused."""
    segments = []
    end = False
    for line in path.read_text("ascii").splitlines():
        if end or not line.startswith(":"):
            raise ValueError("Invalid HEX record")
        record = bytes.fromhex(line[1:])
        if len(record) < 5 or len(record) != record[0] + 5 or sum(record) & 255:
            raise ValueError("Damaged HEX record")
        offset = int.from_bytes(record[1:3], "big")
        kind, data = record[3], record[4:-1]
        if kind == 0 and data and offset + len(data) <= 32768:
            segments.append((offset, data))
        elif kind == 1 and not data and not offset:
            end = True
        elif kind != 4 or data != b"\0\0" or offset:
            raise ValueError("Unexpected HEX address or record for ATmega328P")
    if not end or not segments or segments[0][0] or segments[-1][0] < 0x7800:
        raise ValueError("Expected scanner firmware with bootloader")
    return segments


def program(*operations):
    command = PROGRAMMER + ["-P", header_chip(), "-A"]
    for operation in operations:
        command.extend(["-U", operation])
    subprocess.run(command, check=True, timeout=120)


def read_device():
    sizes = dict(signature=3, lock=1, hfuse=1, flash=32768, eeprom=1024)
    with tempfile.TemporaryDirectory() as folder:
        paths = {name: Path(folder) / name for name in sizes}
        # -A keeps trailing erased bytes. Short or failed reads never authorize a write.
        program(*(f"{name}:r:{path}:r" for name, path in paths.items()))
        values = {name: path.read_bytes() for name, path in paths.items()}
    if any(len(values[k]) != n for k, n in sizes.items()):
        raise ValueError("Incomplete controller readback")
    if values["signature"] != bytes.fromhex("1e950f") or values["lock"][0] & 3 != 3:
        raise ValueError("Expected an unlocked ATmega328P")
    if values["hfuse"][0] not in (0xDA, 0xD2):
        raise ValueError("Unknown scanner high fuse")
    return values


def read_checked():
    for attempt in range(3):
        try:
            return read_device()
        except (OSError, subprocess.SubprocessError, ValueError):
            if attempt == 2:
                raise
            time.sleep(.5)


def preserve(eeprom, pending):
    BACKUPS.mkdir(mode=0o700, parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=BACKUPS, prefix="before-", suffix=".eep", delete=False) as copy:
        copy.write(eeprom)
        copy.flush()
        os.fsync(copy.fileno())
    # If programming is interrupted, the next attempt must check the same bytes.
    os.link(copy.name, pending)
    directory = os.open(BACKUPS, os.O_RDONLY)
    try:
        os.fsync(directory)
    finally:
        os.close(directory)
    print(f"Saved EEPROM to {copy.name}", flush=True)


def install(*, check=False, prepare=False):
    segments = image_segments(IMAGE)
    pending = BACKUPS / "pending.eep"
    device = read_checked()
    if pending.exists() and pending.read_bytes() != device["eeprom"]:
        raise ValueError(f"EEPROM changed during programming. Keep the recovery copy at {pending}")

    def matches(values):
        return all(values["flash"][start:start + len(data)] == data for start, data in segments)

    if not prepare and matches(device):
        pending.unlink(missing_ok=True)
        return 0
    if check:
        return MISMATCH
    if read_checked() != device:
        raise ValueError("Inconsistent controller reads")
    if not pending.exists():
        preserve(device["eeprom"], pending)
    protected = device["hfuse"][0] & ~0x08
    if protected != device["hfuse"][0]:
        program(f"hfuse:w:0x{protected:02x}:m")
        device["hfuse"] = bytes([protected])
        if read_checked() != device:
            raise ValueError("Cannot verify EESAVE before erase")
    if prepare:
        return 0  # A legacy updater performs its own flash immediately after preflight.
    program(f"flash:w:{IMAGE}:i")
    after = read_checked()
    if (not matches(after) or after["hfuse"] != device["hfuse"]
            or after["eeprom"] != device["eeprom"]):
        raise ValueError(f"Controller verification failed. Keep the recovery copy at {pending}")
    pending.unlink()
    return 0


def check_startup():
    # A 1.0–1.2 updater replaces scanner.py before it installs the notify
    # service. After a power cut its old unit must not flash the new checkout.
    if "Type=notify" not in SCANNER_UNIT.read_text().splitlines():
        raise RuntimeError("Scanner service installation is incomplete")
    if UPDATE.exists():
        try:
            with (UPDATE / "starting").open("rb") as permit:
                fcntl.flock(permit, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except BlockingIOError:
            return  # The installer is waiting for this scanner to report ready.
        except FileNotFoundError:
            pass
        raise RuntimeError(f"Interrupted update. Check {UPDATE} before restarting")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--power-on", action="store_true")
    parser.add_argument("--startup", action="store_true")
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--check", action="store_true")
    group.add_argument("--prepare", action="store_true")
    args = parser.parse_args()
    if args.startup:
        check_startup()
    if args.power_on:
        import RPi.GPIO as GPIO
        GPIO.setmode(GPIO.BCM)
        GPIO.setup(16, GPIO.OUT, initial=GPIO.HIGH)
        time.sleep(.5)
    return install(check=args.check, prepare=args.prepare)


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (OSError, RuntimeError, subprocess.SubprocessError, ValueError) as exc:
        sys.exit(f"Controller verification failed. {exc}")
