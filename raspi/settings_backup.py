"""Back up scanner settings in the controller EEPROM and restore missing files."""

import logging
import os
from pathlib import Path
import struct
import time
from typing import Optional

from controller_protocol import Command, crc8
from pairing import manage


# The controller reserves the first five bytes of its 1024-byte EEPROM.
# Offset 0 starts with the marker, then a little-endian payload length.
# Each record contains a file ID, a big-endian length and the file bytes.
MAGIC = 0xC7
BACKUP_SIZE = 1024 - 5
CHUNK_SIZE = 28
ATTEMPTS = 3
BUSY = 0xF0

_DIR = os.path.dirname(__file__)
AWB_FILE = os.path.join(_DIR, ".awb_mode")
TARGET_FILE = os.path.join(_DIR, ".scan_target_mode")
WIFI_NETWORKS_FILE = os.path.join(_DIR, ".wifi_networks")
LOCALE_FILE = os.path.join(_DIR, ".locale")
MOTOR_CALIB_FILE = os.path.join(_DIR, ".motor_calibration")
FILMEND_FILE = os.path.join(_DIR, ".filmend_mode")
BOARD_REV_FILE = os.path.join(_DIR, ".board_revision")

# File ID 0 belonged to the retired capture delay setting.
HOST_PATH = 1
USER_AND_HOST = 2
SCAN_DESTINATION = 3
WIFI_NETWORKS = 4
MOTOR_CALIB = 8
FILES = {
    HOST_PATH: os.path.join(_DIR, ".host_path"),
    USER_AND_HOST: os.path.join(_DIR, ".user_and_host"),
    SCAN_DESTINATION: os.path.join(_DIR, ".scan_destination"),
    WIFI_NETWORKS: WIFI_NETWORKS_FILE,
    5: AWB_FILE,
    6: TARGET_FILE,
    7: LOCALE_FILE,
    MOTOR_CALIB: MOTOR_CALIB_FILE,
    9: FILMEND_FILE,
    10: BOARD_REV_FILE,
}
PAIRING_IDS = (HOST_PATH, USER_AND_HOST, SCAN_DESTINATION)
PAIRING_FILES = tuple(FILES[key] for key in PAIRING_IDS)


def valid_motor_calib(data: bytes) -> bool:
    try:
        return 0 <= int(data) < 255
    except ValueError:
        return False


class SettingsBackup:
    """Keep the request tag and restore state across I²C bus recovery."""

    def __init__(self, address, files=FILES):
        self.address = address
        self.files = files
        self.restore_pending = True
        self._tag = 0xEF

    def clear(self, bus):
        """Remove even the tail of a longer, older backup during a factory reset."""
        if not self._wipe(bus):
            raise ValueError("Could not verify the EEPROM wipe")
        blank = bytes(BACKUP_SIZE)
        if not self._write_bytes(bus, 1, blank[1:]) or self._read_bytes(bus, 0, len(blank)) != blank:
            raise ValueError("Could not clear the controller backup")

    def sync(self, bus) -> Optional[bool]:
        """Return True for a full backup, False for a capacity limit, None on I/O failure."""
        if bus is None:
            return
        previous = None
        if self.restore_pending:
            # A board revision or menu change can trigger another backup after a failed startup read.
            previous = self.restore(bus)
            if previous is None:
                logging.error("Skipping EEPROM backup because restore failed")
                return
            self.restore_pending = False

        try:
            records = {}
            for file_id, file_path in self.files.items():
                try:
                    data = Path(file_path).read_bytes()
                except FileNotFoundError:
                    continue
                if file_id != MOTOR_CALIB or valid_motor_calib(data):
                    records[file_id] = data

            def size():
                return 3 + sum(3 + len(value) for value in records.values())

            # Keep legacy images byte-for-byte when everything fits. Hardware
            # settings take precedence over names and remembered destinations.
            if size() > BACKUP_SIZE and records.get(HOST_PATH) == records.get(SCAN_DESTINATION):
                records.pop(HOST_PATH, None)
            complete = True
            for group in ((WIFI_NETWORKS,), PAIRING_IDS):
                if size() <= BACKUP_SIZE:
                    break
                for key in group:
                    if records.pop(key, None) is not None:
                        logging.warning("No EEPROM space for network setting %d", key)
                        complete = False
            if size() > BACKUP_SIZE:
                logging.error("EEPROM backup exceeds %d bytes", BACKUP_SIZE)
                return False
            payload = b"".join(struct.pack(">BH", key, len(data)) + data for key, data in records.items())
            file_count = len(records)
            total = len(payload)
            image = bytes([MAGIC, total & 0xFF, total >> 8]) + payload
            if image == previous:
                logging.info("EEPROM backup matches all %d files", file_count)
                return complete

            # Until the length and all entries verify, restore must ignore this image.
            if not self._write_bytes(bus, 0, b"\x00"):
                return
            if not self._write_bytes(bus, 1, image[1:]):
                return
            # A misdirected write could have damaged an earlier verified chunk.
            if self._read_bytes(bus, 0, len(image)) != b"\0" + image[1:]:
                logging.error("EEPROM contents changed before publication")
                self._wipe(bus)
                return None
            if not self._write_bytes(bus, 0, image[:1]) or self._read_bytes(bus, 0, len(image)) != image:
                logging.error("Cannot verify published EEPROM contents")
                self._wipe(bus)
                return None
            logging.info("EEPROM backup verified (%d bytes, %d files)", len(image), file_count)
            return complete
        except Exception as exc:
            logging.error("EEPROM backup failed: %s", exc)

    def _read_image(self, bus) -> Optional[tuple[bytes, dict]]:
        """Read and validate the entire backup before restoring any files."""
        header = self._read_bytes(bus, 0, 3)
        if header is None:
            return None
        if header[0] in (0x00, 0xFF):
            logging.info("EEPROM backup is empty")
            return b"", {}
        if header[0] != MAGIC:
            logging.warning("Invalid EEPROM backup marker 0x%02x", header[0])
            return None
        total = header[1] | (header[2] << 8)
        if total > BACKUP_SIZE - 3:
            logging.warning("Invalid EEPROM payload length %d", total)
            return None

        payload = self._read_bytes(bus, 3, total)
        if payload is None:
            return None

        entries = {}
        pos = 0
        while pos < total:
            if pos + 3 > total:
                logging.warning("Truncated EEPROM entry at offset %d", pos)
                return None
            file_id = payload[pos]
            length = (payload[pos + 1] << 8) | payload[pos + 2]
            pos += 3
            if pos + length > total or file_id in entries:
                logging.warning("Invalid EEPROM entry at offset %d", pos - 3)
                return None
            entries[file_id] = payload[pos:pos + length]
            pos += length
        return header + payload, entries

    def restore(self, bus) -> Optional[bytes]:
        """Return the restored image, empty bytes for a blank or wiped chip, or None on failure."""
        if bus is None:
            return None
        try:
            result = self._read_image(bus)
            if result is None:
                logging.warning("Retrying the complete EEPROM read")
                time.sleep(0.150)
                result = self._read_image(bus)
                if result is None:
                    return None
            image, entries = result
            if SCAN_DESTINATION in entries:
                entries.setdefault(HOST_PATH, entries[SCAN_DESTINATION])
            restored = 0
            unpaired = any((manage.SSH / name).exists() for name in
                           ("filmkorn_unpaired", manage.QUARANTINE, "filmkorn_reset"))
            for file_id, file_path in self.files.items():
                if unpaired and file_id in PAIRING_IDS:
                    continue
                if file_id == MOTOR_CALIB:
                    # A previous release could store 255 on the card or in EEPROM.
                    if os.path.isfile(file_path):
                        with open(file_path, "rb") as f:
                            valid = valid_motor_calib(f.read())
                        if not valid:
                            os.remove(file_path)
                    if not valid_motor_calib(entries.get(file_id, b"")):
                        continue
                if file_id in entries and not os.path.isfile(file_path):
                    os.makedirs(os.path.dirname(file_path), exist_ok=True)
                    manage._write(Path(file_path), entries[file_id])
                    logging.info("EEPROM restore: wrote %s (%d bytes)",
                                 os.path.basename(file_path), len(entries[file_id]))
                    restored += 1

            if restored:
                logging.info("EEPROM restore: restored %d file(s) from EEPROM", restored)
            else:
                logging.info("EEPROM restore: nothing to restore")
            return image
        except Exception as exc:
            logging.error("EEPROM restore failed: %s", exc)
            return None

    def _wipe(self, bus) -> bool:
        """Clear the backup marker and check that the controller stored zero."""
        if not self._write_bytes(bus, 0, b"\x00"):
            return False
        logging.info("EEPROM backup: wiped")
        return True

    def _read_chunk(self, bus, offset: int, length: int) -> bytes:
        # Each new request gets a different marker, including retries at the same offset.
        self._tag = 0xE0 | ((self._tag + 1) & 0x0F)
        hi, lo, tag = offset >> 8, offset & 0xFF, self._tag
        bus.write_i2c_block_data(self.address, Command.EEPROM_READ_CHECKED.value, [hi, lo, length, tag])
        for _ in range(16):
            time.sleep(0.010)
            raw = bytes(bus.read_i2c_block_data(self.address, Command.EEPROM_REPLY.value, length + 4))
            if raw and raw[0] == BUSY:
                continue
            if len(raw) != length + 4 or raw[:3] != bytes([tag, hi, lo]):
                raise OSError("unexpected EEPROM reply")
            if crc8(raw[:-1]) != raw[-1]:
                raise OSError("EEPROM checksum mismatch")
            return raw[3:-1]
        raise OSError("EEPROM still busy")

    def _chunk(self, bus, offset: int, length: int, write: Optional[bytes] = None) -> Optional[bytes]:
        """Read one chunk, optionally writing it first and checking every byte."""
        wipe = offset == 0 and write == b"\x00"
        operation = "wipe" if wipe else "write" if write is not None else "read"
        for attempt in range(1, ATTEMPTS + 1):
            try:
                if write is not None:
                    if wipe:
                        bus.write_byte(self.address, Command.EEPROM_WIPE.value)
                    else:
                        payload = [offset >> 8, offset & 0xFF, *write]
                        bus.write_i2c_block_data(self.address, Command.EEPROM_WRITE_CHUNK.value,
                                                 payload + [crc8(payload)])
                    # The controller processes writes in loop() after acknowledging I2C.
                    time.sleep(0.005 * length + 0.020)

                raw = self._read_chunk(bus, offset, length)
                if write is not None and raw != write:
                    raise OSError("readback mismatch")
                # Confirm a blank or wiped chip before allowing a new backup.
                if offset == 0 and raw[0] in (0x00, 0xFF) and self._read_chunk(bus, 0, length) != raw:
                    raise OSError("inconsistent empty backup marker")
                return raw
            except OSError as exc:
                log = logging.error if attempt == ATTEMPTS else logging.warning
                log("EEPROM %s failed at offset %d (attempt %d/%d): %s",
                    operation, offset, attempt, ATTEMPTS, exc)
                if attempt < ATTEMPTS:
                    # A failed transfer may still have queued a write on the controller.
                    time.sleep(0.150 * attempt)
        return None

    def _write_bytes(self, bus, offset: int, data: bytes) -> bool:
        if bus is None or offset < 0 or offset + len(data) > BACKUP_SIZE:
            return False
        for i in range(0, len(data), CHUNK_SIZE):
            chunk = data[i:i + CHUNK_SIZE]
            if self._chunk(bus, offset + i, len(chunk), write=chunk) is None:
                return False
        return True

    def _read_bytes(self, bus, offset: int, length: int) -> Optional[bytes]:
        if bus is None or offset < 0 or length < 0 or offset + length > BACKUP_SIZE:
            return None
        result = bytearray()
        for i in range(0, length, CHUNK_SIZE):
            chunk = self._chunk(bus, offset + i, min(CHUNK_SIZE, length - i))
            if chunk is None:
                return None
            result.extend(chunk)
        return bytes(result)
