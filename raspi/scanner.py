#!/usr/bin/python3
"""Raspi-side Scan Control Glue communicating between Raspi, Arduino and the Raspi HQ Cam"""

from time import sleep
from typing import NamedTuple, Optional
import argparse
import enum
import errno
import fcntl
import io
import math
import subprocess
import sys
import signal
import time
import os
import os.path
from pathlib import Path
import shlex
import secrets
import struct
import tempfile
import atexit
import threading
from collections import deque
import json
import re
import RPi.GPIO as GPIO
import logging

import numpy as np
from PIL import Image, ImageDraw, ImageFont
from smbus2 import SMBus
from picamera2 import Picamera2, Preview
from libcamera import Transform, controls
from datetime import datetime
from raw_histogram import (CAMERA_BUFFERS, FULL_RESOLUTION, HALF_RESOLUTION, ExposureCalibration,
                           RawPreview, settled_exposure)
from usb_resources import sync_host_resources, sync_usb_resources
import monitor
from remote_panel import RemotePanel
import ethernet
import scanner_identity
import scan_transfer
from roll_receiver import usb_volume
import storage_guard
from pairing import manage
import dng_packing

display = monitor.Monitor()

repo_root = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
sys.path.append(os.path.join(repo_root, "host-computer", "dng-tool", "tools"))
import filmkorn_dng_normalize as dng

# basic configuration variables
RAW_DIRS_PATH = "/mnt/ramdisk/" # This is where the camera saves to. Has to end with a slash

SENSOR_BIT_DEPTH = 12
# Allow the film to settle before the first row starts exposing.
FILM_SETTLE_NS = 20_000_000

# --- Controller MCU (ATmega328P) Power Switch ---
UC_POWER_GPIO = 16  # GPIO16 (physical pin 36) enables µC power switch on the controller PCB
UC_POWER_BOOT_DELAY_S = 0.5  # allow the ATmega328P to boot before first I2C transaction

# lsyncd config switching
ethernet_sync_ready = False
LSYNCD_DIR = "/home/pi/Filmkorn-Raw-Scanner/raspi"
LSYNCD_ACTIVE_CONF = os.path.join(LSYNCD_DIR, "lsyncd.active.conf")
LSYNCD_CONF_NET = os.path.join(LSYNCD_DIR, "lsyncd-ethernet.conf")
LSYNCD_CONF_LOCAL = os.path.join(LSYNCD_DIR, "lsyncd-local-hd.conf")

DISK_SPACE_WAIT_THRESHOLD = 200_000_000  # 200 MB
DISK_SPACE_ABORT_THRESHOLD = 30_000_000  # 30 MB
FPS_AVG_WINDOW = 0  # 0 = all frames in scan, >0 = rolling window size
USB_POWER_CHECK_INTERVAL_S = 30.0
USB3_CHECK_INTERVAL_S = 5.0
MCU_HEX_HASH_CACHE_ENABLED = True  # Enable/disable .mcu_hex_hash caching to skip verification

SHUTTER_SPEED_RANGE = 300, 500_000  # 300µs to 0.5s. This defines the range of the exposure potentiometer
EXPOSURE_VAL_FACTOR = math.log(SHUTTER_SPEED_RANGE[1] / SHUTTER_SPEED_RANGE[0]) / 1024
EXPOSURE_LOCK_FILE = os.path.join(os.path.dirname(__file__), ".exposure_lock")

storage_location = None
_target_lock = threading.RLock()
current_screen = None
ready_screen_polling = False
camera_running = False
no_camera = False
overlay_cache = {}
preview_started = False
preview_size = (640, 480)
overlay_ready = False
pending_overlay = None
ready_to_scan = False
last_status_screen = None
shutting_down = False
default_scaler_crop = None
shutdown_timer = None
shutdown_requested_at = None
last_fps_label = None
last_shutter_value = None
_last_shoot_raw_end_time: Optional[float] = None
current_resolution_switch = None
last_resolution_label = None
last_sleep_toggle = 0.0
sleep_mode = False
last_sleep_button_state = 1
last_sleep_button_change = 0.0
sleep_button_armed = True
idle_since = None
_scan_idle_since = None  # monotonic timestamp of first consecutive IDLE during active scan
SCAN_IDLE_TIMEOUT = 3.0  # seconds of continuous IDLE during scan before re-sending READY
shutter_speed = None
preview_zoom = 0  # Lamp off
raw_preview = None
overlay_supported = True
overlay_retry_count = 0
overlay_retry_timer = None
last_usb_health_check = 0.0
usb_speed_warning_logged = False
usb_power_warning_logged = False
last_usb_power_check = 0.0
last_usb_speed_check = 0.0
power_warning_active = False
usb3_warning_active = False
dmesg_since = None

# OTA updates: only consider tags that start with this prefix (e.g. "v" for v0.9.2). Use "" to allow any semver tag.
OTA_TAG_PREFIX = "v"

update_mode = False
update_tags = []
update_selected = 0
update_scroll_offset = 0
update_current_tag = None
update_in_progress = False
update_timer = None
update_error = None
update_confirmation_mode = False
update_confirmation_selected = 0  # 0 = No, 1 = Yes
pairing_mode = False
pairing_exit_pending = False
logs_mode = False
logs_in_progress = False
unpair_in_progress = False
unpair_mode = False
unpair_confirmation_mode = False
unpair_confirmation_selected = 0  # 0 = No, 1 = Yes
awb_mode = False
awb_selected = 0
awb_scroll_offset = 0
AWB_ON, AWB_OFF = 0, 1
awb_stored_idx = AWB_ON
AWB_OPTIONS = ("awb.on", "awb.off")
AWB_FILE = os.path.join(os.path.dirname(__file__), ".awb_mode")
menu_mode = False
menu_selected = 0
menu_scroll_offset = 0
remote_panel = None
# Scan target selection
target_mode = False
target_selected = 0
# Language selection
locale_mode = False
locale_selected = 0
target_scroll_offset = 0
target_stored_idx = 2  # Default to GPIO5 (auto mode)
target_validation_error = False  # True when showing validation error screen
target_validation_failures = []  # List of failed tests: "ping", "ssh", "write"
last_target_unknown_command = None  # Track last unknown command to avoid log spam
pending_menu_entry = False  # Flag to enter menu mode after arduino is initialized
TARGET_OPTIONS = [
    ("USB-Drive", 1),      # storage_location = 1
    ("Host Computer", 0),  # storage_location = 0
    ("GPIO5", 2),          # storage_location = read from GPIO5
]
TARGET_FILE = os.path.join(os.path.dirname(__file__), ".scan_target_mode")
# WiFi setup mode
wifi_mode = False
wifi_selected = 0
wifi_scroll_offset = 0
wifi_portal_process = None  # Subprocess running the captive portal
WIFI_NETWORKS_FILE = os.path.join(os.path.dirname(__file__), ".wifi_networks")
BASE_MENU_ITEMS = [
    "menu.item.language",
    "menu.item.calibrate-motor",
    "menu.item.filmend-sensor",
    "menu.item.preview-wb",
    "menu.item.setup-wifi",
    "menu.item.start-pairing",
    "menu.item.scan-target",
    "menu.item.firmware-update",
    "menu.item.create-debug-log",
    "menu.item.factory-reset",
]
MENU_ITEMS = BASE_MENU_ITEMS

# --- Localization ---
LOCALE_OPTIONS = [
    ("en", "English"),
    ("de", "Deutsch"),
    ("es", "Español"),
    ("it", "Italiano"),
    ("fr", "Français"),
]
LOCALES_DIR = os.path.join(os.path.dirname(__file__), "locales")
LOCALE_FILE = os.path.join(os.path.dirname(__file__), ".locale")
MOTOR_CALIB_FILE = os.path.join(os.path.dirname(__file__), ".motor_calibration")
MOTOR_CALIB_DEFAULT = 100  # default motorMinDuty when no calibration is stored
# Film-end sensor mode
filmend_mode = False
filmend_selected = 0
filmend_stored_idx = 0  # Default to Normal
FILMEND_OPTIONS = [
    ("filmend.option.normal",   0),  # HIGH=film present, LOW=no film (default)
    ("filmend.option.inverted", 1),  # LOW=film present, HIGH=no film
    ("filmend.option.none",     2),  # skip all checks, film always present
]
FILMEND_FILE = os.path.join(os.path.dirname(__file__), ".filmend_mode")
FILMEND_DEFAULT_IDX = 0
BOARD_REV_FILE = os.path.join(os.path.dirname(__file__), ".board_revision")
current_locale = "en"
_translations: dict = {}

current_version_label = None
mcu_flash_in_progress = False
mcu_flash_checked = False
mcu_flash_error = None
MCU_FLASH_SCRIPT = os.path.join(repo_root, "scan-controller", "bootstrap", "flash-atmega328.sh")
MCU_HEX_PATH = os.path.join(
    repo_root,
    "scan-controller",
    "build",
    "arduino.avr.pro",
    "scan-controller.ino.with_bootloader.hex",
)
MCU_AVRDUDE = "/usr/local/bin/avrdude"
MCU_AVRDUDE_CONF = os.path.join(repo_root, "scan-controller", "avrdude_gpio.conf")
MCU_HEX_HASH_FILE = os.path.join(os.path.dirname(__file__), ".mcu_hex_hash")

# EEPROM dotfile backup layout (ATmega328P, 1024 bytes total)
# Addr 0-4: unused (reserved — formerly motorMinDuty/magic; kept empty for layout compatibility)
# Addr 5+: backup region: [magic:1][len_lsb:1][len_msb:1][TLV entries...]
#   TLV entry: [file_id:1][len_hi:1][len_lo:1][data:N]
# Wipe = set magic byte at addr 5 to 0x00
EEPROM_BACKUP_MAGIC = 0xC7
EEPROM_BACKUP_SIZE = 1024 - 5
EEPROM_CHUNK_SIZE = 28
EEPROM_ATTEMPTS = 3
EEPROM_BUSY = 0xF0
_eeprom_tag = 0xEF
_eeprom_restore_pending = True

# Backup ID 0 belonged to the retired capture delay setting.
EEPROM_FILE_HOST_PATH        = 1
EEPROM_FILE_USER_AND_HOST    = 2
EEPROM_FILE_SCAN_DESTINATION = 3
EEPROM_FILE_WIFI_NETWORKS    = 4
EEPROM_FILE_AWB_MODE         = 5
EEPROM_FILE_SCAN_TARGET_MODE = 6
EEPROM_FILE_LOCALE           = 7
EEPROM_FILE_MOTOR_CALIB      = 8
EEPROM_FILE_FILMEND_MODE     = 9
EEPROM_FILE_BOARD_REV        = 10

# Each entry: (file_id, absolute_path_or_relative_name)
# Relative names are resolved with os.path.join(os.path.dirname(__file__), name)
def _eeprom_dotfile_path(name_or_abs: str) -> str:
    """Return absolute path for a dotfile name or pass through if already absolute."""
    if os.path.isabs(name_or_abs):
        return name_or_abs
    return os.path.join(os.path.dirname(__file__), name_or_abs)

# Maps file_id → absolute path
EEPROM_BACKUP_FILES: "list[tuple[int, str]]" = [
    (EEPROM_FILE_HOST_PATH,        _eeprom_dotfile_path(".host_path")),
    (EEPROM_FILE_USER_AND_HOST,    _eeprom_dotfile_path(".user_and_host")),
    (EEPROM_FILE_SCAN_DESTINATION, _eeprom_dotfile_path(".scan_destination")),
    (EEPROM_FILE_WIFI_NETWORKS,    WIFI_NETWORKS_FILE),
    (EEPROM_FILE_AWB_MODE,         AWB_FILE),
    (EEPROM_FILE_SCAN_TARGET_MODE, TARGET_FILE),
    (EEPROM_FILE_LOCALE,           LOCALE_FILE),
    (EEPROM_FILE_MOTOR_CALIB,      MOTOR_CALIB_FILE),
    (EEPROM_FILE_FILMEND_MODE,     FILMEND_FILE),
    (EEPROM_FILE_BOARD_REV,        BOARD_REV_FILE),
]

# Pairing files are written externally (host-side SSH scripts); watch their mtimes
# in the main loop and trigger EEPROM backup when any of them changes.
EEPROM_PAIRING_FILES = [
    _eeprom_dotfile_path(".host_path"),
    _eeprom_dotfile_path(".user_and_host"),
    _eeprom_dotfile_path(".scan_destination"),
]
EEPROM_PAIRING_MTIME_INTERVAL = 60.0  # seconds between mtime checks
_eeprom_pairing_mtimes: "dict[str, float]" = {}
_eeprom_last_mtime_check: float = 0.0

STATUS_SCREENS = {
    "insert-film",
    "ready-to-scan",
    "ready-to-scan-local",
    "ready-to-scan-net",
    "no-drive-connected",
    "waiting-for-files-to-sync",
    "target-dir-does-not-exist",
    "no-host-computer-paired-yet",
    "updating-ino",
    "calibrating-motor",
    "motor-calibration-failed",
}
# Screens that must not be replaced by film-sensor state changes (insert-film / ready-to-scan).
# These represent conditions that must be resolved before scanning can proceed.
SCAN_BLOCKING_SCREENS = {
    "no-drive-connected",
    "no-host-computer-paired-yet",
    "no-camera-connected",
    "dng-error",
    "transport-error",
    "storage-error",
    "usb-check-failed",
    "roll-conflict",
    "controller-error",
}

SCREEN_DEFINITIONS = {
    "transport-error": {
        "icon_name": "warning.png",
        "title_key": "screen.transport-error.title",
        "description_key": "screen.transport-error.description",
    },
    "controller-error": {
        "icon_name": "warning.png",
        "title_key": "screen.controller-error.title",
    },
    "roll-conflict": {
        "icon_name": "warning.png",
        "title_key": "screen.roll-conflict.title",
        "description_key": "screen.roll-conflict.description",
    },
    "storage-error": {
        "icon_name": "warning.png",
        "title_key": "screen.storage-error.title",
    },
    "dng-error": {
        "icon_name": "warning.png",
        "title_key": "screen.dng-error.title",
    },
    "insert-film": {
        "icon_name": "film.png",
        "title_key": "screen.insert-film.title",
    },
    "no-drive-connected": {
        "icon_name": "warning.png",
        "title_key": "screen.no-drive-connected.title",
    },
    "usb-check-failed": {
        "icon_name": "warning.png",
        "title_key": "screen.usb-check-failed.title",
    },
    "checking-filesystem": {
        "icon_name": "hourglass.png",
        "title_key": "screen.checking-filesystem.title",
    },
    "generating-debug-log": {
        "icon_name": "bug.png",
        "title_key": "screen.generating-debug-log.title",
    },
    "updating-ino": {
        "icon_name": "lightning.png",
        "title_key": "screen.updating-ino.title",
    },
    "waiting-for-files-to-sync": {
        "icon_name": "hourglass.png",
        "title_key": "screen.waiting-for-files-to-sync.title",
    },
    "ready-to-scan": {
        "title_key": "screen.ready-to-scan.title",
    },
    "ready-to-scan-local": {
        "title_key": "screen.ready-to-scan.title",
    },
    "ready-to-scan-net": {
        "title_key": "screen.ready-to-scan-net.title",
    },
    "no-host-computer-paired-yet": {
        "icon_name": "warning.png",
        "title_key": "screen.no-host-computer-paired-yet.title",
        "description_key": "screen.no-host-computer-paired-yet.description",
    },
    "too-much-power": {
        "icon_name": "warning.png",
        "title_key": "screen.too-much-power.title",
        "description_key": "screen.too-much-power.description",
    },
    "no-usb3-drive": {
        "icon_name": "snail.png",
        "title_key": "screen.no-usb3-drive.title",
        "description_key": "screen.no-usb3-drive.description",
    },
    "target-dir-does-not-exist": {
        "icon_name": "warning.png",
        "title_key": "screen.target-dir-does-not-exist.title",
        "description_key": "screen.target-dir-does-not-exist.description",
    },
    "unpaired-from-client": {
        "icon_name": "construction.png",
        "title_key": "screen.unpaired-from-client.title",
        "description_key": "screen.unpaired-from-client.description",
    },
    "motor-calibration-failed": {
        "icon_name": "warning.png",
        "title_key": "screen.motor-calibration-failed.title",
        "description_key": "screen.motor-calibration-failed.description",
    },
    "calibrating-motor": {
        "icon_name": "hourglass.png",
        "title_key": "screen.calibrating-motor.title",
    },
}

class Command(enum.Enum):
    # Arduino to Raspi. Note we are polling the Arduino though, since we are master.
    # This is 
    IDLE = 0
    PING = 1

    Z1_1 = 2
    Z3_1 = 3
    Z10_1 = 4
    SHOOT_RAW = 5
    LAMP_OFF = 6
    LAMP_ON = 7
    START_SCAN = 8
    STOP_SCAN = 9
    SET_EXP = 10
    SHOW_INSERT_FILM = 11
    SHOW_READY_TO_SCAN = 12
    SET_INITVALUES = 13
    UPDATE_ENTER = 14
    UPDATE_PREV = 15
    UPDATE_NEXT = 16
    UPDATE_CONFIRM = 17
    UPDATE_CANCEL = 18
    PAIRING_ENTER = 19
    PAIRING_EXIT = 20
    PAIRING_CANCEL = 21
    LOGS_ENTER = 22
    LOGS_EXIT = 23
    UNPAIR_ENTER = 24
    UNPAIR_PREV = 25
    UNPAIR_NEXT = 26
    UNPAIR_CONFIRM = 27
    UNPAIR_CANCEL = 28
    AWB_ENTER = 30
    AWB_PREV = 31
    AWB_NEXT = 32
    AWB_CONFIRM = 33
    AWB_CANCEL = 34
    TARGET_ENTER = 35
    TARGET_PREV = 36
    TARGET_NEXT = 37
    TARGET_CONFIRM = 38
    TARGET_CANCEL = 39
    MENU_ENTER = 40
    MENU_EXIT = 41
    MENU_PREV = 42
    MENU_NEXT = 43
    MENU_SELECT = 44
    WIFI_ENTER = 45
    WIFI_PREV = 46
    WIFI_NEXT = 47
    WIFI_CONFIRM = 48
    WIFI_CANCEL = 49
    LEGACY_LATENCY_ENTER = 50

    # EEPROM dotfile backup (bidirectional)
    EEPROM_WRITE_CHUNK = 55   # Pi → Arduino: [offset_hi, offset_lo, data...]
    EEPROM_WIPE = 57          # Pi → Arduino: wipe backup magic byte
    EEPROM_READ_CHECKED = 80  # [offset_hi, offset_lo, length, tag]
    EEPROM_REPLY = 81         # [tag, offset_hi, offset_lo, data..., CRC-8] or BUSY

    # Motor calibration (bidirectional)
    CALIB_MOTOR_START  = 61   # Arduino → Pi: calibration starting (Pi shows status screen, exits menu)
    MOTOR_CALIB_RESULT = 60   # Arduino → Pi: [motorMinDuty] — calibration result to save as dotfile

    WIFI_EXIT = 134

    # Raspi to Arduino. These are handled by i2cReceive() on the Controller side.
    TELL_INITVALUES = 129 # asks for film load state and exposure pot value (both only get send when they change)
    ACK_STOP = 130
    AWB_EXIT = 131
    TARGET_EXIT = 132
    TARGET_REENTER = 133  # Re-enter target mode (used when returning from validation error)
    SCAN_REJECTED = 135   # Decline a pending START and restore the preview lamp.
    LEGACY_LATENCY_EXIT = 136

    LOCALE_ENTER   = 62   # Arduino → Pi: enter language selection submenu
    LOCALE_PREV    = 63   # Arduino → Pi
    LOCALE_NEXT    = 64   # Arduino → Pi
    LOCALE_CONFIRM = 65   # Arduino → Pi
    LOCALE_CANCEL  = 66   # Arduino → Pi
    LOCALE_EXIT    = 137  # Pi → Arduino: exit locale submenu

    # Film-end sensor mode (bidirectional)
    FILMEND_ENTER    = 67   # Arduino → Pi: enter film-end sensor submenu
    FILMEND_PREV     = 68   # Arduino → Pi
    FILMEND_NEXT     = 69   # Arduino → Pi
    FILMEND_CONFIRM  = 70   # Arduino → Pi
    FILMEND_CANCEL   = 71   # Arduino → Pi
    FILMEND_EXIT     = 138  # Pi → Arduino: exit film-end sensor submenu

    # Board revision (bidirectional)
    BOARD_REV      = 73   # Arduino → Pi: [letter] — board revision letter (ASCII)
    TELL_BOARD_REV = 139  # Pi → Arduino: request board revision
    REMOTE_BUTTON = 140
    NEEDS_SETUP = 82
    READY_FRAME = 141
    TRANSPORT_STATUS = 142
    CONFIGURE = 143
    ARM = 144
    ABORT_SCAN = 145
    TOGGLE_EXPOSURE = 74  # Arduino → Pi: long LIGHT with current pot reading
    REMOTE_ENTER = 75
    REMOTE_PREV = 76
    REMOTE_NEXT = 77
    REMOTE_CONFIRM = 78
    REMOTE_CANCEL = 79

def process_is_running(contents: str) -> bool:
    try:
        pid = int(contents)
    except ValueError:
        return False

    if pid <= 0:
        return False # invalid

    try:
        os.kill(pid, 0) # signal 0 doesn't do anything
    except OSError as err:
        if err.errno == errno.ESRCH: # no such process
            return False
        if err.errno == errno.EPERM: # no permission, but process exists
            return True

        raise

    return True

class FlatCapture:
    """One trial. Only the controller loop can change camera controls."""

    def __init__(self, shutter=10_000, meter=None):
        self.meter = meter or ExposureCalibration(SHUTTER_SPEED_RANGE, _raw_size())
        self.preview = RawPreview(shutter)
        self.next_shutter = None
        self.dng = None
        self.failed = False

    def observe(self, request, reading):
        exposure, peak, clipped, shadows = reading
        try:
            trial = self.meter.next_shutter(self.preview.shutter, exposure, peak, clipped)
            if trial is not None:
                self.next_shutter = trial
            elif shadows:
                raise ValueError("Clipped shadows in the empty gate")
            else:
                # Encode the verified request itself, before the camera reuses it.
                self.dng = _encode_scan_dng(request)
        except Exception:
            logging.exception("Could not capture the empty gate")
            self.failed = True


class State:
    def __init__(self):
        self.raws_path: Optional[str] = None
        self.raw_count = 0
        self.continue_dir = False
        self.scanning = False
        self.scan_lock = None
        self.draining = False
        self.pending_count = 0
        self.flush = None
        self.recovering = False
        self.token = None
        self.needs_setup = False
        self.manual_pot = None
        self.disk_wait = None
        self.last_progress = None
        self.target_failed = False
        self.frame_sequence = None
        self.remote_step_until = 0
        self.stop_requested = False
        self.calibration = None
        self.locked_pot = None
        self.pot_movement = 0
        self.exposure_notice_until = 0
        # Only the film sensor can confirm an empty gate. A missing drive
        # also clears ready_to_scan, even with film in the scanner.
        self.reset_gate()
        self.fps_history = deque(maxlen=FPS_AVG_WINDOW) if FPS_AVG_WINDOW > 0 else None
        self.fps_sum = 0.0
        self.fps_count = 0
        self.warmup_needed = False
        self.scan_exposure = None

    def reset_gate(self):
        self.gate_empty = False
        self.flat_failed = False
        self.flat_capture = None
        self.flat_dng = None

    def set_raws_path(self):
        queue = Path(RAW_DIRS_PATH)
        self.raws_path = None
        try:
            target = scan_transfer.Destination(storage_location == 1)
            if self.continue_dir:
                folder = target.resume(queue, _resolution_suffix(), self.raw_count)
            else:
                name = datetime.now().strftime("%Y-%m-%d at %H_%M_%S") + _resolution_suffix()
                folder = target.reserve(queue, name)
                remove_empty_dirs(keep=folder)
        except (OSError, ValueError, scan_transfer.Conflict) as exc:
            logging.error("Cannot open the scan folder: %s", exc)
            self.stop_scan()
            show_screen("roll-conflict" if isinstance(exc, scan_transfer.Conflict) else "storage-error")
            return
        self.raws_path = os.path.join(folder, "{:08d}.dng")
        logging.info("Set raws path to %s", self.raws_path)

    def start_scan(self, arg_bytes):
        sequence = int.from_bytes(arg_bytes[:2], "little")
        status = _read_transport_status()
        if not status:
            self.stop_scan()
            self.needs_setup = True
            show_screen("transport-error")
            return
        if not status.starting or status.sequence != sequence:
            # STOP can supersede START between the poll and the status read.
            return
        if self.scanning:
            if status.token == self.token and sequence == self.frame_sequence:
                say_ready()
            else:
                logging.error("Controller started another roll during capture")
                self.stop_scan()
                _end_transport(Command.SCAN_REJECTED, status.token)
                show_screen("transport-error")
            return
        if _menu_active():
            # START proves the controller has left settings. Require a fresh press.
            if _end_transport(Command.SCAN_REJECTED, status.token):
                _recover_stale_menu()
            return
        if shutting_down or power_warning_active or not _target_lock.acquire(blocking=False):
            _end_transport(Command.SCAN_REJECTED, status.token)
            return
        self.token = status.token
        try:
            self._start_checked(status)
        except Exception:
            logging.exception("Could not start capture")
            if self.scanning:
                self.stop_scan()
            else:
                _end_transport(Command.SCAN_REJECTED, status.token)
                self._release_scan_lock()
            show_screen("dng-error")
        finally:
            _target_lock.release()

    def _prepare_roll_camera(self):
        # START and a pending shot after restart can precede the idle GPIO
        # poll. Resolve the switch before choosing a roll or using a flat.
        if no_camera:
            logging.warning("start_scan: blocked - no camera connected")
            return False
        try:
            selected = GPIO.input(17)
            time.sleep(.02)
            if selected != GPIO.input(17):
                logging.warning("Resolution switch changed during START")
                return False
            _select_resolution(selected)
            _check_raw_config(camera.camera_configuration(), _raw_size())
        except Exception:
            logging.exception("Cannot verify the camera mode")
            show_screen("dng-error")
            return False
        self.scan_exposure = None
        return True

    def _start_checked(self, status):
        sequence = status.sequence
        if not status.armed or not status.lit or status.fault or status.pot > 1023:
            _end_transport(Command.SCAN_REJECTED, status.token)
            show_screen("transport-error")
            return
        if not self._prepare_roll_camera():
            _end_transport(Command.SCAN_REJECTED, self.token)
            return
        if self.locked_pot is None:
            _exposure_sample([status.pot & 255, status.pot >> 8, 1], idle=True)
        if shutter_speed is None:
            logging.warning("Waiting for the exposure setting before scanning")
            _end_transport(Command.SCAN_REJECTED, self.token)
            tell_arduino(Command.TELL_INITVALUES)
            return
        if not self._claim_storage(Command.SCAN_REJECTED):
            return
        if not self.continue_dir:
            self.raw_count = 1  # Reserve frame zero even when there is no reference.
        self.gate_empty = False
        self.flat_capture = None
        self.scanning = True
        self.last_progress = time.monotonic()
        self.frame_sequence = sequence
        self.pot_movement = 0
        if self.fps_history is not None:
            self.fps_history.clear()
        self.fps_sum = 0.0
        self.fps_count = 0
        global last_fps_label, _last_shoot_raw_end_time
        last_fps_label = None
        _last_shoot_raw_end_time = None
        global sleep_mode
        sleep_mode = False
        self.warmup_needed = True
        set_lamp_on()
        lamp_ready = time.monotonic() + 1.0
        self.set_raws_path()
        if not self.scanning:
            return
        logging.info("Started scanning")
        # Reserve the folder during the existing lamp warmup.
        remaining = lamp_ready - time.monotonic()
        if remaining > 0:
            sleep(remaining)
        say_ready()

    def _claim_storage(self, reject):
        if _roll_conflict():
            _end_transport(reject, self.token)
            show_screen("roll-conflict")
            return False
        if not self.continue_dir and _transfer_busy():
            _end_transport(reject, self.token)
            show_screen("waiting-for-files-to-sync")
            return False
        if not self.continue_dir and storage_location != _selected_route():
            logging.warning("The scan target changed. Wait for the new target.")
            _end_transport(reject, self.token)
            return False
        if self.target_failed:
            _end_transport(reject, self.token)
            show_screen("storage-error")
            return False
        if storage_location == 1 and not _usb_checked():
            show_screen("no-drive-connected")
            logging.warning("start_scan: blocked - no USB drive connected")
            _end_transport(reject, self.token)
            return False
        if storage_location == 0 and not _is_paired():
            logging.warning("start_scan: blocked - no host computer paired")
            _end_transport(reject, self.token)
            return False

        if storage_location == 0 and (not _is_ethernet_up() or not ethernet_sync_ready):
            logging.warning("start_scan: Ethernet sync is unavailable")
            _end_transport(reject, self.token)
            _show_ethernet_warning()
            return False

        if not self._hold_scan_lock():
            _end_transport(reject, self.token)
            return False
        # A sync that started before this continuation cannot cover its new frames.
        self.flush = None
        self.pending_count = 0
        self.draining = False
        return True

    def _hold_scan_lock(self):
        if self.scan_lock is not None:
            return True
        try:
            self.scan_lock = open(manage.LOCK, "a", opener=lambda path, flags:
                                  os.open(path, flags | os.O_NOFOLLOW, 0o600))
            fcntl.flock(self.scan_lock, fcntl.LOCK_SH | fcntl.LOCK_NB)
            return True
        except OSError as exc:
            self._release_scan_lock()
            logging.warning("Could not lock the transfer queue: %s", exc)
            return False

    def _release_scan_lock(self):
        if self.scan_lock is not None:
            self.scan_lock.close()
            self.scan_lock = None

    def stop_scan(self, arg_bytes=None):
        global _scan_idle_since
        fault = False
        if arg_bytes is not None:
            status = _read_transport_status()
            if not status:
                # The STOP poll was valid. Release the local roll even if status
                # is unreadable, then reconcile the controller before another START.
                self.needs_setup = True
                self.stop_scan()
                show_screen("transport-error")
                return
            if not status.stopping or status.sequence != int.from_bytes(arg_bytes[:2], "little"):
                return
            fault = status.fault or (self.scanning and status.token != self.token)
            fault = not _end_transport(Command.ACK_STOP, status.token) or fault
            if not self.scanning and not self.continue_dir:
                if fault:
                    show_screen("transport-error")
                return
        elif self.scanning:
            fault = not _end_transport(Command.ABORT_SCAN, self.token)
        self.token = None
        self.disk_wait = None
        self.last_progress = None
        self.reset_gate()
        with _target_lock:
            self.draining = self.draining or (self.scanning and self.continue_dir) or _ramdisk_has_files() or bool(
                self.raws_path and (Path(self.raws_path).parent / scan_transfer.MARKER).exists())
            self.continue_dir = False
            self.scanning = False
            if not self.draining:
                self._release_scan_lock()
        self.frame_sequence = None
        self.stop_requested = False
        _scan_idle_since = None
        logging.info("Scanning stopped")
        try:
            set_lamp_off()
        except Exception:
            logging.exception("Failed to restore preview after STOP")
        if fault:
            show_screen("transport-error")
            return
        if self.draining:
            show_screen("waiting-for-files-to-sync")

_icon_cache = {}


def _load_locale_setting() -> str:
    """Return the persisted locale code, falling back to 'en'."""
    if os.path.exists(LOCALE_FILE):
        try:
            with open(LOCALE_FILE, "r") as f:
                code = f.read().strip()
                if code in dict(LOCALE_OPTIONS):
                    return code
        except IOError:
            pass
    return "en"


def _save_locale_setting(code: str):
    try:
        with open(LOCALE_FILE, "w") as f:
            f.write(code)
        logging.info("locale: saved %s", code)
        _eeprom_backup_all()
    except IOError as e:
        logging.error("locale: failed to save: %s", e)


def _valid_motor_calib(data: bytes) -> bool:
    try:
        return 0 <= int(data) < 255
    except ValueError:
        return False


def _load_motor_calib() -> int:
    """Return the persisted motorMinDuty value, falling back to MOTOR_CALIB_DEFAULT."""
    if os.path.exists(MOTOR_CALIB_FILE):
        try:
            with open(MOTOR_CALIB_FILE, "rb") as f:
                data = f.read()
                if _valid_motor_calib(data):
                    return int(data)
        except (IOError, ValueError):
            pass
    return MOTOR_CALIB_DEFAULT


def _motor_calib_result(reply):
    value = reply[1]
    if reply[2] != (value ^ 255) or _crc8(reply[:3]) != reply[3]:
        logging.warning("Damaged motor calibration result")
    elif value == 255:
        _save_motor_calib(value)
        return
    else:
        status = _read_transport_status()
        if status and status.armed and status.duty == value:
            _save_motor_calib(value)
            return
        logging.warning("Could not verify calibrated motor duty %d", value)
    # The controller may already be using the new minimum. Restore the saved one.
    state.needs_setup = True
    show_screen("motor-calibration-failed")


def _save_motor_calib(value: int):
    if not 0 <= value < 255:
        logging.warning("Motor calibration failed, keeping previous setting")
        show_screen("motor-calibration-failed")
        return
    try:
        with open(MOTOR_CALIB_FILE, "w") as f:
            f.write(str(value))
        logging.info("motor calib: saved motorMinDuty=%d", value)
        _eeprom_backup_all()
        show_ready_to_scan()
    except IOError as e:
        logging.error("motor calib: failed to save: %s", e)
        show_screen("motor-calibration-failed")


def _load_filmend_setting() -> int:
    """Load the stored film-end sensor mode index. Returns 0 (Normal) as default."""
    if os.path.exists(FILMEND_FILE):
        try:
            with open(FILMEND_FILE, "r") as f:
                idx = int(f.read().strip())
                if 0 <= idx < len(FILMEND_OPTIONS):
                    return idx
        except (ValueError, IOError):
            pass
    return FILMEND_DEFAULT_IDX


def _save_filmend_setting(idx: int):
    try:
        with open(FILMEND_FILE, "w") as f:
            f.write(str(idx))
        logging.info("filmend: saved setting %d (%s)", idx, FILMEND_OPTIONS[idx][0])
        _eeprom_backup_all()
    except IOError as e:
        logging.error("filmend: failed to save: %s", e)


def _load_board_rev() -> Optional[str]:
    """Return the stored board revision letter, or None if not yet known."""
    if os.path.exists(BOARD_REV_FILE):
        try:
            with open(BOARD_REV_FILE, "r") as f:
                letter = f.read().strip()
                if len(letter) == 1 and letter.isalpha():
                    return letter.upper()
        except IOError:
            pass
    return None


def _save_board_rev(letter: str):
    try:
        with open(BOARD_REV_FILE, "w") as f:
            f.write(letter.upper())
        logging.info("board_rev: saved revision '%s'", letter.upper())
        _eeprom_backup_all()
    except IOError as e:
        logging.error("board_rev: failed to save: %s", e)


def _get_target_switch_label() -> str:
    """Return the display label for the auto-detect target option.
    Rev D boards expose this via GPIO5; Rev E+ boards have a dedicated 'Target' switch."""
    rev = _load_board_rev()
    if rev is not None and rev >= "E":
        return "Target Switch"
    return "GPIO5"


def _load_locale(code: str = "en"):
    """Load the JSON locale file for *code*, falling back to English for missing keys."""
    global _translations, current_locale
    current_locale = code
    base: dict = {}
    # Always load English as the fallback layer
    en_path = os.path.join(LOCALES_DIR, "en.json")
    try:
        with open(en_path, "r", encoding="utf-8") as f:
            base = json.load(f)
    except Exception as e:
        logging.error("locale: failed to load en.json: %s", e)
    if code != "en":
        locale_path = os.path.join(LOCALES_DIR, f"{code}.json")
        try:
            with open(locale_path, "r", encoding="utf-8") as f:
                overrides = json.load(f)
            base.update(overrides)
        except Exception as e:
            logging.error("locale: failed to load %s.json: %s", code, e)
    _translations = base
    logging.info("locale: loaded '%s' (%d keys)", code, len(_translations))


def _(key: str, **kwargs) -> str:
    """Return the localised string for *key*, formatting with *kwargs* if provided.

    Falls back to the key itself when no translation exists so that untranslated
    strings are at least readable during development.
    """
    text = _translations.get(key, key)
    return text.format(**kwargs) if kwargs else text


def build_status_screen(title, icon_name=None, description=None):
    """Build a status screen overlay with logo, optional icon, title, and optional description.

    Args:
        title: Main text, may contain newlines for multi-line titles.
        icon_name: Filename of an icon in controller-screens/icons/ (e.g. "warning.png").
        description: Smaller text shown below the title.

    Returns:
        A numpy RGBA array (H, W, 4) suitable for use as a camera overlay,
        or None if preview_size is not set.
    """
    if preview_size is None:
        return None

    base = Image.new("RGBA", preview_size, (0, 0, 0, 255))
    draw = ImageDraw.Draw(base)

    has_description = description is not None and description.strip()
    title_size = 36 if has_description else 48

    try:
        title_font = ImageFont.truetype("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf", title_size)
    except OSError:
        title_font = ImageFont.load_default()
    try:
        desc_font = ImageFont.truetype("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf", 22)
    except OSError:
        desc_font = ImageFont.load_default()

    logo_height = _get_logo_height()
    w, h = preview_size

    icon_img = None
    if icon_name:
        icon_img = _icon_cache.get(icon_name)
        if icon_img is None:
            icon_path = os.path.join("controller-screens", "icons", icon_name)
            if os.path.exists(icon_path):
                try:
                    icon_img = Image.open(icon_path).convert("RGBA")
                    _icon_cache[icon_name] = icon_img
                except Exception:
                    pass

    def _text_block_height(text, font):
        lines = text.split("\n")
        total = 0
        for line in lines:
            if hasattr(draw, "textbbox"):
                bbox = draw.textbbox((0, 0), line or " ", font=font)
                total += bbox[3] - bbox[1]
            else:
                total += draw.textsize(line or " ", font=font)[1]
        total += 6 * max(0, len(lines) - 1)
        return total

    icon_h = icon_img.size[1] if icon_img else 0
    icon_gap = 35 if icon_img else 0
    title_gap = 20
    desc_gap = 25

    title_h = _text_block_height(title, title_font)
    desc_h = _text_block_height(description, desc_font) if has_description else 0

    content_h = icon_h + (icon_gap > 0) * icon_gap + title_h + (desc_h > 0) * (desc_gap + desc_h)
    available = h - logo_height - 10
    start_y = logo_height + 10 + max(0, (available - content_h) // 2)

    y = start_y

    if icon_img:
        icon_x = (w - icon_img.size[0]) // 2
        base.paste(icon_img, (icon_x, y), icon_img)
        y += icon_h + title_gap

    title_lines = title.split("\n")
    for line in title_lines:
        if hasattr(draw, "textbbox"):
            bbox = draw.textbbox((0, 0), line, font=title_font)
            tw, th = bbox[2] - bbox[0], bbox[3] - bbox[1]
        else:
            tw, th = draw.textsize(line, font=title_font)
        tx = (w - tw) // 2
        draw.text((tx, y), line, font=title_font, fill=(255, 255, 255, 255))
        y += th + 6

    if has_description:
        y += desc_gap - 6
        desc_lines = description.split("\n")
        for line in desc_lines:
            if hasattr(draw, "textbbox"):
                bbox = draw.textbbox((0, 0), line or " ", font=desc_font)
                tw, th = bbox[2] - bbox[0], bbox[3] - bbox[1]
            else:
                tw, th = draw.textsize(line or " ", font=desc_font)
            tx = (w - tw) // 2
            draw.text((tx, y), line, font=desc_font, fill=(200, 200, 200, 255))
            y += th + 6

    base = _stamp_logo(base)

    rgba = np.array(base, dtype=np.uint8)
    rgba[..., 3] = 255
    return rgba


def show_screen(message):
    global current_screen, pending_overlay, last_status_screen, idle_since
    if no_camera:
        return
    if update_mode or pairing_mode or menu_mode:
        return
    if power_warning_active and not sleep_mode and message != "too-much-power":
        return
    if usb3_warning_active and not sleep_mode and message not in {"no-usb3-drive", "too-much-power"}:
        return

    if message == "no-drive-connected" and Path("/run/filmkorn-usb.failed").exists():
        message = "usb-check-failed"
    if state.draining and message in {"insert-film", "ready-to-scan", "ready-to-scan-local",
                                      "ready-to-scan-net", "no-drive-connected"}:
        last_status_screen = message
        message = "waiting-for-files-to-sync"
    overlay = overlay_cache.get(message)

    if overlay is None:
        screen_def = SCREEN_DEFINITIONS.get(message)
        if screen_def:
            build_kwargs = {"icon_name": screen_def.get("icon_name")}
            build_kwargs["title"] = _(screen_def["title_key"])
            if "description_key" in screen_def:
                build_kwargs["description"] = _(screen_def["description_key"])
            overlay = build_status_screen(**build_kwargs)
        else:
            logging.warning("No screen definition for '%s'", message)
            overlay = build_status_screen(title=message.replace("-", " ").title())
        if overlay is not None:
            overlay_cache[message] = overlay

    current_screen = message
    if message in {"insert-film", "ready-to-scan", "ready-to-scan-local", "ready-to-scan-net", "no-usb3-drive", "no-drive-connected"}:
        idle_since = time.monotonic()
    else:
        idle_since = None
    if message in STATUS_SCREENS and message != "waiting-for-files-to-sync":
        last_status_screen = message
    # Keep base overlay as fallback for screens where _render_scan_overlay() exits early.
    # Don't apply the base first — let _render_scan_overlay() produce the complete overlay
    # (including shutter badge) as the first thing the camera sees.
    pending_overlay = overlay
    _render_scan_overlay()
    # _render_scan_overlay() may return early for some screens (e.g. waiting-for-files-to-sync
    # when not scanning), leaving pending_overlay as the base screen. Apply it now in that case.
    _apply_overlay_if_ready()
    if message in {"no-drive-connected", "usb-check-failed"} and not ready_screen_polling:
        threading.Thread(target=_ready_screen_poll_loop, daemon=True).start()

def _build_update_overlay(lines, footer_left=None, footer_right=None, button_labels=None, scroll_offset=0):
    if preview_size is None:
        return None
    base = Image.new("RGBA", preview_size, (0, 0, 0, 255))
    draw = ImageDraw.Draw(base)
    try:
        text_font = ImageFont.truetype("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf", 28)
    except OSError:
        text_font = ImageFont.load_default()

    def _measure_mixed(text: str):
        width = 0
        height = 0
        for ch in text:
            if hasattr(draw, "textbbox"):
                bbox = draw.textbbox((0, 0), ch, font=text_font)
                w, h = bbox[2] - bbox[0], bbox[3] - bbox[1]
            else:
                w, h = draw.textsize(ch, font=text_font)
            width += w
            height = max(height, h)
        return width, height

    def _draw_mixed(text: str, x: int, y: int):
        for ch in text:
            draw.text((x, y), ch, font=text_font, fill=(255, 255, 255, 255))
            if hasattr(draw, "textbbox"):
                bbox = draw.textbbox((0, 0), ch, font=text_font)
                x += bbox[2] - bbox[0]
            else:
                x += draw.textsize(ch, font=text_font)[0]

    # Get logo height to avoid overlapping
    logo_height = _get_logo_height()
    logo_margin = 10  # Small margin below logo

    # Calculate button label area height if labels are provided
    button_area_height = 0
    if button_labels:
        try:
            label_font = ImageFont.truetype("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf", 24)
        except OSError:
            label_font = ImageFont.load_default()
        if hasattr(draw, "textbbox"):
            bbox = draw.textbbox((0, 0), "Test", font=label_font)
            button_area_height = (bbox[3] - bbox[1]) + 20  # Add padding
        else:
            button_area_height = draw.textsize("Test", font=label_font)[1] + 20
    
    metrics = []
    for line in lines:
        line_w, line_h = _measure_mixed(line)
        metrics.append((line, line_w, line_h))
    spacing = 10
    total_height = sum(h for _, _, h in metrics) + spacing * (len(metrics) - 1)
    
    # Calculate available height: screen - logo - button labels - footer space
    footer_space = 40 if (footer_left or footer_right) else 0
    available_height = preview_size[1] - logo_height - logo_margin - button_area_height - footer_space
    
    # Calculate how many lines fit on screen
    if not metrics:
        visible_metrics = []
    else:
        # Estimate lines that fit (using average line height)
        avg_line_height = total_height / len(metrics) if metrics else 0
        if avg_line_height > 0:
            max_visible_lines = int(available_height / (avg_line_height + spacing))
        else:
            max_visible_lines = len(metrics)
        
        # Clamp scroll_offset
        max_scroll = max(0, len(metrics) - max_visible_lines)
        scroll_offset = max(0, min(scroll_offset, max_scroll))
        
        # Determine which lines to render
        visible_metrics = metrics[scroll_offset:]
    
    # Start y position below logo
    start_y = logo_height + logo_margin
    y = start_y
    for line, w, h in visible_metrics:
        # Only draw if it fits in available space
        if y + h <= preview_size[1] - button_area_height - footer_space:
            x = max(0, (preview_size[0] - w) // 2)
            _draw_mixed(line, x, y)
            y += h + spacing
        else:
            break  # Stop if we've run out of space
    
    if footer_left or footer_right:
        margin = 16
        footer_h = 0
        if footer_left:
            _, h = _measure_mixed(footer_left)
            footer_h = max(footer_h, h)
        if footer_right:
            _, h = _measure_mixed(footer_right)
            footer_h = max(footer_h, h)
        footer_y = max(0, preview_size[1] - footer_h - margin)
        if footer_left:
            footer_left_x = int(preview_size[0] * 9 / 16)
            _draw_mixed(footer_left, footer_left_x, footer_y)
        if footer_right:
            footer_right_w, _ = _measure_mixed(footer_right)
            footer_right_x = max(0, preview_size[0] - footer_right_w)
            _draw_mixed(footer_right, footer_right_x, footer_y)
    
    # Draw button labels at the bottom
    if button_labels:
        try:
            label_font = ImageFont.truetype("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf", 24)
        except OSError:
            label_font = ImageFont.load_default()
        # Make slots 15% smaller and center them
        slot_width = (preview_size[0] / 6) * 0.85
        total_width = slot_width * 6
        start_x = (preview_size[0] - total_width) / 2
        label_y = preview_size[1] - button_area_height + 10
        for slot in range(1, 7):  # Slots 1-6
            if slot in button_labels:
                label_text = button_labels[slot]
                # Center the label in its slot
                if hasattr(draw, "textbbox"):
                    bbox = draw.textbbox((0, 0), label_text, font=label_font)
                    label_w = bbox[2] - bbox[0]
                else:
                    label_w = draw.textsize(label_text, font=label_font)[0]
                label_x = start_x + (slot - 1) * slot_width + (slot_width - label_w) / 2
                draw.text((label_x, label_y), label_text, font=label_font, fill=(255, 255, 255, 255))
    
    # Stamp logo before converting to numpy
    base = _stamp_logo(base)
    
    rgba = np.array(base, dtype=np.uint8)
    rgba[..., 3] = 255
    return rgba

def _build_menu_overlay(lines, button_labels=None, scroll_offset=0, highlighted_line=None):
    """Build a left-aligned menu overlay with optional button labels at the bottom.
    
    button_labels: dict with keys 2-6 (slot numbers) mapping to label text.
                   For example: {2: "Back", 3: "Up", 5: "Down", 6: "OK"}
    scroll_offset: Number of lines to skip from the top (for scrolling)
    """
    if preview_size is None:
        return None
    base = Image.new("RGBA", preview_size, (0, 0, 0, 255))
    draw = ImageDraw.Draw(base)
    try:
        symbol_font = ImageFont.truetype("/usr/share/fonts/truetype/noto/NotoSansSymbols2-Regular.ttf", 28)
    except OSError:
        symbol_font = ImageFont.load_default()
    try:
        text_font = ImageFont.truetype("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf", 28)
    except OSError:
        text_font = ImageFont.load_default()
    try:
        label_font = ImageFont.truetype("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf", 24)
    except OSError:
        label_font = ImageFont.load_default()
    symbol_chars = {"\u23ea", "\u23e9", "\u23fa", "\u23f9"}

    def _measure_mixed(text: str):
        width = 0
        height = 0
        for ch in text:
            font = symbol_font if ch in symbol_chars else text_font
            if hasattr(draw, "textbbox"):
                bbox = draw.textbbox((0, 0), ch, font=font)
                w, h = bbox[2] - bbox[0], bbox[3] - bbox[1]
            else:
                w, h = draw.textsize(ch, font=font)
            width += w
            height = max(height, h)
        return width, height

    def _draw_mixed(text: str, x: int, y: int, fill=(255, 255, 255, 255)):
        for ch in text:
            font = symbol_font if ch in symbol_chars else text_font
            draw.text((x, y), ch, font=font, fill=fill)
            if hasattr(draw, "textbbox"):
                bbox = draw.textbbox((0, 0), ch, font=font)
                x += bbox[2] - bbox[0]
            else:
                x += draw.textsize(ch, font=font)[0]

    # Get logo height to avoid overlapping
    logo_height = _get_logo_height()
    logo_margin = 10  # Small margin below logo
    
    # Calculate button label area height if labels are provided
    button_area_height = 0
    if button_labels:
        # Measure label height
        if hasattr(draw, "textbbox"):
            bbox = draw.textbbox((0, 0), "Test", font=label_font)
            button_area_height = (bbox[3] - bbox[1]) + 20  # Add padding
        else:
            button_area_height = draw.textsize("Test", font=label_font)[1] + 20

    # Calculate metrics for all lines
    metrics = []
    for line in lines:
        line_w, line_h = _measure_mixed(line)
        metrics.append((line, line_w, line_h))
    
    spacing = 20
    total_height = sum(h for _, _, h in metrics) + spacing * (len(metrics) - 1)

    # Calculate available height: screen - logo - button labels
    available_height = preview_size[1] - logo_height - logo_margin - button_area_height

    # Start y position below logo
    start_y = logo_height + logo_margin

    # Calculate how many lines fit on screen
    if not metrics:
        visible_metrics = []
        visible_lines = 0
    else:
        # Estimate lines that fit (using average line height)
        avg_line_height = total_height / len(metrics) if metrics else 0
        if avg_line_height > 0:
            max_visible_lines = int(available_height / (avg_line_height + spacing))
        else:
            max_visible_lines = len(metrics)

        # Clamp scroll_offset
        max_scroll = max(0, len(metrics) - max_visible_lines)
        scroll_offset = max(0, min(scroll_offset, max_scroll))

        # Determine which lines to render
        visible_metrics = metrics[scroll_offset:]
        visible_lines = len(visible_metrics)

    # Vertical padding around each row (top and bottom of highlight rect)
    row_pad_top = 8
    row_pad_bottom = 14  # Extra for descenders

    # Draw visible lines starting below logo
    y = start_y
    left_margin = 20  # Left margin for menu alignment
    for render_idx, metric in enumerate(visible_metrics):
        line, h = metric[0], metric[2]
        # Only draw if it fits in available space
        if y + h <= preview_size[1] - button_area_height:
            abs_line_idx = scroll_offset + render_idx
            if highlighted_line is not None and abs_line_idx == highlighted_line:
                draw.rectangle((0, y - row_pad_top, preview_size[0], y + h + row_pad_bottom), fill=(140, 140, 140, 255))
                _draw_mixed(line, left_margin, y, fill=(0, 0, 0, 255))
            else:
                _draw_mixed(line, left_margin, y)
            y += h + spacing
        else:
            break  # Stop if we've run out of space
    
    # Draw button labels at the bottom
    if button_labels:
        # Make slots 15% smaller and center them
        slot_width = (preview_size[0] / 6) * 0.85
        total_width = slot_width * 6
        start_x = (preview_size[0] - total_width) / 2
        label_y = preview_size[1] - button_area_height + 10
        for slot in range(1, 7):  # Slots 1-6
            if slot in button_labels:
                label_text = button_labels[slot]
                # Center the label in its slot
                if hasattr(draw, "textbbox"):
                    bbox = draw.textbbox((0, 0), label_text, font=label_font)
                    label_w = bbox[2] - bbox[0]
                else:
                    label_w = draw.textsize(label_text, font=label_font)[0]
                label_x = start_x + (slot - 1) * slot_width + (slot_width - label_w) / 2
                draw.text((label_x, label_y), label_text, font=label_font, fill=(255, 255, 255, 255))
    
    # Stamp logo before converting to numpy
    base = _stamp_logo(base)
    
    rgba = np.array(base, dtype=np.uint8)
    rgba[..., 3] = 255
    return rgba

def show_update_screen(lines, footer_left=None, footer_right=None, button_labels=None):
    global current_screen, pending_overlay, idle_since, overlay_ready
    overlay_key = "update:" + "|".join(lines) + f"|{footer_left}|{footer_right}|{button_labels}"
    overlay = None if pairing_mode else overlay_cache.get(overlay_key)
    if overlay is None:
        overlay = _build_update_overlay(lines, footer_left=footer_left, footer_right=footer_right, button_labels=button_labels)
        if not pairing_mode:
            overlay_cache[overlay_key] = overlay
    current_screen = "update"
    idle_since = None
    pending_overlay = overlay
    if not preview_started:
        logging.info("Update screen: starting preview for overlay")
        try:
            camera_start()
        except Exception as exc:
            logging.error("Update screen: failed to start preview: %s", exc)
    overlay_ready = True
    _apply_overlay_if_ready()
    if pending_overlay is not None:
        threading.Timer(0.2, _apply_overlay_if_ready).start()

def _git(*args):
    logging.info("update: git %s", " ".join(args))
    return subprocess.run(
        ["git", *args],
        cwd=repo_root,
        capture_output=True,
        text=True,
        check=False,
    )

def _get_version_label() -> Optional[str]:
    result = _git("describe", "--tags", "--exact-match")
    if result.returncode == 0:
        return result.stdout.strip() or None
    sha_result = _git("rev-parse", "--short", "HEAD")
    if sha_result.returncode != 0:
        logging.info("version: git rev-parse failed: %s", sha_result.stderr.strip())
        return None
    return sha_result.stdout.strip() or None

def _fetch_tags() -> bool:
    # Mirror update.sh: convert SSH remote to HTTPS so fetch works without SSH keys
    # (SSH keys are stripped from distributed images for security)
    url_result = _git("config", "--get", "remote.origin.url")
    if url_result.returncode == 0:
        remote_url = url_result.stdout.strip()
        if remote_url.startswith("git@github.com:") and not _has_dev_keys():
            https_url = "https://github.com/" + remote_url[len("git@github.com:"):]
            logging.info("update: switching origin to HTTPS (%s)", https_url)
            _git("remote", "set-url", "origin", https_url)
    result = _git("fetch", "--tags", "--prune", "--force")
    if result.returncode != 0:
        logging.error(
            "update: git fetch failed (code=%s) stderr=%s",
            result.returncode,
            result.stderr.strip(),
        )
        return False
    remote_tags = set()
    remote_result = _git("ls-remote", "--tags", "origin")
    if remote_result.returncode == 0:
        for line in remote_result.stdout.splitlines():
            parts = line.split()
            if len(parts) < 2:
                continue
            ref = parts[1]
            if ref.endswith("^{}"):
                ref = ref[:-3]
            if ref.startswith("refs/tags/"):
                remote_tags.add(ref[len("refs/tags/"):])
        local_result = _git("tag", "--list")
        if local_result.returncode == 0:
            local_tags = {line.strip() for line in local_result.stdout.splitlines() if line.strip()}
            stale_tags = sorted(local_tags - remote_tags)
            for tag in stale_tags:
                logging.info("update: deleting stale local tag %s", tag)
                _git("tag", "-d", tag)
    else:
        logging.info("update: ls-remote --tags failed: %s", remote_result.stderr.strip())
    if result.stdout.strip():
        logging.info("update: git fetch stdout=%s", result.stdout.strip())
    return True

def _has_dev_keys() -> bool:
    """Return True if ~/.ssh/id_filmkorn-scanner-dev_ed25519* keys are present."""
    ssh_dir = os.path.expanduser("~/.ssh")
    try:
        return any(
            f.startswith("id_filmkorn-scanner-dev_ed25519")
            for f in os.listdir(ssh_dir)
        )
    except OSError:
        return False


def _list_tags() -> list:
    result = _git("tag", "--list", "--sort=v:refname")
    if result.returncode != 0:
        logging.error(
            "update: git tag failed (code=%s) stderr=%s",
            result.returncode,
            result.stderr.strip(),
        )
        return []
    tags = [line.strip() for line in result.stdout.splitlines() if line.strip()]
    if OTA_TAG_PREFIX:
        if _has_dev_keys():
            # Dev keys present: also include bare X.Y.Z tags (no prefix)
            bare_semver = re.compile(r"^\d+\.\d+\.\d+(?:-[A-Za-z0-9._-]+)?$")
            tags = [t for t in tags if t.startswith(OTA_TAG_PREFIX) or bare_semver.match(t)]
            logging.info("update: dev keys found, including un-prefixed tags")
        else:
            tags = [t for t in tags if t.startswith(OTA_TAG_PREFIX)]
    tag_pattern = re.compile(r"^v?\d+\.\d+\.\d+(?:-[A-Za-z0-9._-]+)?$")
    filtered = [tag for tag in tags if tag_pattern.match(tag)]
    logging.info("update: found %d tags, %d installable", len(tags), len(filtered))
    if filtered:
        logging.info("update: installable tags: %s", ", ".join(filtered))
    return filtered

def _get_current_tag() -> Optional[str]:
    result = _git("describe", "--tags", "--exact-match")
    if result.returncode != 0:
        logging.info("update: no exact tag for current commit")
        return None
    logging.info("update: current tag is %s", result.stdout.strip())
    return result.stdout.strip() or None

def _show_update_selection():
    global current_screen, pending_overlay, overlay_ready, update_confirmation_mode, update_confirmation_selected, update_scroll_offset, preview_started
    if update_confirmation_mode:
        lines = [_("update.confirm-title"), "", ""]
        lines.append(_("update.no"))
        lines.append(_("update.yes"))
        lines.append("")
        button_labels = {2: _("btn.back"), 3: _("btn.up"), 5: _("btn.down"), 6: _("btn.ok")}
        overlay = _build_menu_overlay(lines, button_labels=button_labels, scroll_offset=0,
                                      highlighted_line=3 + update_confirmation_selected)
        current_screen = "update_confirm"
        pending_overlay = overlay
        if not preview_started:
            try:
                camera_start()
            except Exception as exc:
                logging.error("Update confirm screen: failed to start preview: %s", exc)
        overlay_ready = True
        _apply_overlay_if_ready()
        if pending_overlay is not None:
            threading.Timer(0.2, _apply_overlay_if_ready).start()
        return
    
    if update_error:
        logging.error("update: error=%s", update_error)
        show_update_screen([_("update.error"), update_error, _("update.check-connection")])
        return
    if not update_tags:
        logging.info("update: no installable tags")
        show_update_screen([_("update.no-update"), _("update.no-tags")])
        return

    lines = [_("update.title"), "", ""]
    for tag in update_tags:
        lines.append(tag)
    lines.append("")
    if update_current_tag:
        lines.append(_("update.current", tag=update_current_tag))

    # Calculate scroll offset to keep selected item visible
    selected_line_idx = 3 + update_selected  # 3 = title + 2 empty lines
    logo_height = _get_logo_height()
    button_area_height = 60
    available_height = preview_size[1] - logo_height - 10 - button_area_height if preview_size else 400
    estimated_line_height = 40
    max_visible_lines = max(1, int(available_height / estimated_line_height))

    # Adjust scroll to keep selected item visible
    if selected_line_idx < update_scroll_offset:
        update_scroll_offset = max(0, selected_line_idx)
    elif selected_line_idx >= update_scroll_offset + max_visible_lines:
        update_scroll_offset = max(0, selected_line_idx - max_visible_lines + 1)

    button_labels = {2: _("btn.back"), 3: _("btn.up"), 5: _("btn.down"), 6: _("btn.ok")}
    overlay = _build_menu_overlay(lines, button_labels=button_labels, scroll_offset=update_scroll_offset,
                                  highlighted_line=selected_line_idx)
    current_screen = "update"
    pending_overlay = overlay
    if not preview_started:
        try:
            camera_start()
        except Exception as exc:
            logging.error("Update screen: failed to start preview: %s", exc)
    overlay_ready = True
    _apply_overlay_if_ready()
    if pending_overlay is not None:
        threading.Timer(0.2, _apply_overlay_if_ready).start()

def _enter_update_mode():
    global update_mode, update_tags, update_selected, update_current_tag, update_error, update_confirmation_mode
    logging.info("update: entering update mode")
    update_mode = True
    update_error = None
    update_confirmation_mode = False
    
    # Show menu immediately with cached tags (if any) for instant feedback
    try:
        update_tags = _list_tags()  # Get cached tags first
        update_current_tag = _get_current_tag()
        if update_tags:
            update_selected = len(update_tags) - 1
        else:
            update_selected = 0
        _show_update_selection()  # Show menu immediately
    except Exception as exc:
        logging.exception("update: failed to show cached tags: %s", exc)
        update_tags = []
        update_selected = 0
        update_current_tag = None
        _show_update_selection()
    
    # Then fetch tags in background and update menu when done
    def _fetch_and_update():
        global update_tags, update_selected, update_current_tag, update_error
        try:
            if not _fetch_tags():
                update_error = "Fetch failed"
                update_tags = []
                update_selected = 0
                update_current_tag = None
            else:
                update_tags = _list_tags()
                update_current_tag = _get_current_tag()
                if update_tags:
                    update_selected = len(update_tags) - 1
                else:
                    update_selected = 0
        except Exception as exc:
            logging.exception("update: fetch failed: %s", exc)
            update_error = "Unexpected error"
            update_tags = []
            update_selected = 0
            update_current_tag = None
        if update_mode and not update_timer and not update_in_progress:
            _show_update_selection()
    
    # Start fetch in background thread
    threading.Thread(target=_fetch_and_update, daemon=True).start()

def _update_prev(_args=None):
    global update_selected, update_confirmation_mode, update_confirmation_selected
    if not update_mode:
        _show_update_selection()
        return
    if update_confirmation_mode:
        # Navigate confirmation menu
        update_confirmation_selected = (update_confirmation_selected - 1) % 2
        logging.info("update: confirmation selected %s", "No" if update_confirmation_selected == 0 else "Yes")
        _show_update_selection()
        return
    if not update_tags:
        _show_update_selection()
        return
    update_selected = (update_selected - 1) % len(update_tags)
    logging.info("update: selected tag %s", update_tags[update_selected])
    _show_update_selection()

def _update_next(_args=None):
    global update_selected, update_confirmation_mode, update_confirmation_selected
    if not update_mode:
        _show_update_selection()
        return
    if update_confirmation_mode:
        # Navigate confirmation menu
        update_confirmation_selected = (update_confirmation_selected + 1) % 2
        logging.info("update: confirmation selected %s", "No" if update_confirmation_selected == 0 else "Yes")
        _show_update_selection()
        return
    if not update_tags:
        _show_update_selection()
        return
    update_selected = (update_selected + 1) % len(update_tags)
    logging.info("update: selected tag %s", update_tags[update_selected])
    _show_update_selection()

def _update_ready():
    try:
        if state.scanning or state.draining or logs_in_progress:
            raise ValueError("Scanner busy")
        storage_guard.require_tmpfs()
        with manage.idle():
            return True
    except ValueError as exc:
        logging.warning("update: %s", exc)
        show_update_screen([_("update.busy"), _("update.retry")])
    except (OSError, subprocess.SubprocessError) as exc:
        logging.error("update: cannot check RAM disk: %s", exc)
        show_update_screen([_("update.failed"), _("update.storage-error")])
    return False


def _start_update(tag: str):
    global update_in_progress
    if not _update_ready():
        return
    update_in_progress = True
    logging.info("update: starting update to %s", tag)
    show_update_screen([_("update.updating", tag=tag), _("update.please-wait")])
    update_script = os.path.join(os.path.dirname(__file__), "ota-updating", "update.sh")
    try:
        subprocess.run(
            ["sudo", "systemctl", "reset-failed", "filmkorn-update.service"],
            check=False,
        )
        # On success the updater stops this service. If it refuses the update,
        # the timer thread can return control to the menu.
        result = subprocess.run(
            ["sudo", "systemd-run", "--unit=filmkorn-update", "--collect",
             "--wait", "--no-ask-password", "/bin/bash", update_script, tag],
            cwd=repo_root,
        )
        if result.returncode:
            update_in_progress = False
            if result.returncode == 75:
                show_update_screen([_("update.busy"), _("update.retry")])
            else:
                show_update_screen([_("update.failed"), _("update.could-not-start")])
    except OSError as exc:
        update_in_progress = False
        logging.exception("update: failed to launch update script: %s", exc)
        show_update_screen([_("update.failed"), _("update.could-not-start")])


def _confirm_update_after_delay(tag: str):
    global update_timer
    if not _update_ready():
        return
    show_update_screen([_("update.warning1"), _("update.warning2")])

    def _start():
        global update_timer
        if update_timer is not timer or not update_mode or shutting_down:
            return
        update_timer = None
        clear_overlay()
        _start_update(tag)

    timer = threading.Timer(5.0, _start)
    update_timer = timer
    timer.start()


def _update_confirm(_args=None):
    global update_confirmation_mode, update_confirmation_selected
    if not update_mode or update_timer or update_in_progress:
        return
    if update_confirmation_mode:
        # In confirmation menu - handle Yes/No selection
        if update_confirmation_selected == 1:  # Yes selected
            selected = update_tags[update_selected]
            logging.info("update: confirmed tag %s", selected)
            update_confirmation_mode = False
            _confirm_update_after_delay(selected)
        else:  # No selected - go back to tag selection
            logging.info("update: confirmation cancelled")
            update_confirmation_mode = False
            _show_update_selection()
        return
    if not update_tags:
        _show_update_selection()
        return
    # Show confirmation menu
    selected = update_tags[update_selected]
    logging.info("update: show confirmation for tag %s", selected)
    update_confirmation_mode = True
    update_confirmation_selected = 0  # Default to "No"
    _show_update_selection()

def _update_cancel(_args=None):
    global update_mode, menu_mode, update_confirmation_mode, update_timer
    if not update_mode or update_in_progress:
        return
    if update_timer:
        update_timer.cancel()
        update_timer = None
    if update_confirmation_mode:
        # Cancel confirmation - go back to tag selection
        logging.info("update: confirmation cancelled")
        update_confirmation_mode = False
        _show_update_selection()
        return
    logging.info("update: canceled by user")
    update_mode = False
    update_confirmation_mode = False
    # Clear update screen first
    clear_overlay()
    # If we came from menu, show menu (will be cleared if MENU_EXIT follows)
    # If Arduino exits menu completely (STOP pressed), it will send CMD_MENU_EXIT
    # next, which will call _exit_menu_mode() to clear menu_mode and hide menu
    if menu_mode:
        _show_menu_screen()
    else:
        show_ready_to_scan()

# --- AWB Menu ---

def _load_awb_setting() -> int:
    # EEPROM slot 5 holds the file verbatim. All three old presets (0–2)
    # enabled white balance. Reserve 3 for Off and leave old files intact.
    try:
        with open(AWB_FILE, "rb") as f:
            return AWB_OFF if f.read().strip() == b"3" else AWB_ON
    except OSError:
        return AWB_ON

def _save_awb_setting(idx: int) -> bool:
    try:
        with open(AWB_FILE, "wb") as f:
            f.write(b"3" if idx == AWB_OFF else b"2")
    except OSError as e:
        logging.error("awb: failed to save setting: %s", e)
        return False
    _eeprom_backup_all()
    return True

def _show_awb_selection():
    global awb_selected, awb_scroll_offset, current_screen, pending_overlay, overlay_ready, preview_started, awb_stored_idx
    # Show options in vertical list (like settings menu)
    lines = [_("awb.title"), "", ""]
    for opt in AWB_OPTIONS:
        lines.append(_(opt))
    lines.append("")
    stored_label = _(AWB_OPTIONS[awb_stored_idx])
    lines.append(_("awb.current", label=stored_label))

    selected_line_idx = 3 + awb_selected  # 3 = title + 2 empty lines
    logo_height = _get_logo_height()
    button_area_height = 60
    available_height = preview_size[1] - logo_height - 10 - button_area_height if preview_size else 400
    estimated_line_height = 40
    max_visible_lines = max(1, int(available_height / estimated_line_height))

    if selected_line_idx < awb_scroll_offset:
        awb_scroll_offset = max(0, selected_line_idx)
    elif selected_line_idx >= awb_scroll_offset + max_visible_lines:
        awb_scroll_offset = max(0, selected_line_idx - max_visible_lines + 1)

    button_labels = {2: _("btn.back"), 3: _("btn.up"), 5: _("btn.down"), 6: _("btn.ok")}
    overlay = _build_menu_overlay(lines, button_labels=button_labels, scroll_offset=awb_scroll_offset,
                                  highlighted_line=selected_line_idx)
    current_screen = "awb"
    pending_overlay = overlay
    if not preview_started:
        try:
            camera_start()
        except Exception as exc:
            logging.error("AWB screen: failed to start preview: %s", exc)
    overlay_ready = True
    _apply_overlay_if_ready()
    if pending_overlay is not None:
        threading.Timer(0.2, _apply_overlay_if_ready).start()

def _enter_awb_mode():
    global awb_mode, awb_selected, awb_stored_idx
    logging.info("awb: entering AWB menu")
    awb_mode = True
    # Load and cache the stored setting once when entering menu
    awb_stored_idx = _load_awb_setting()
    awb_selected = awb_stored_idx
    _show_awb_selection()

def _awb_prev(_args=None):
    global awb_selected
    if not awb_mode:
        return
    awb_selected = (awb_selected - 1) % len(AWB_OPTIONS)
    logging.info("awb: selected %s", AWB_OPTIONS[awb_selected])
    _show_awb_selection()

def _awb_next(_args=None):
    global awb_selected
    if not awb_mode:
        return
    awb_selected = (awb_selected + 1) % len(AWB_OPTIONS)
    logging.info("awb: selected %s", AWB_OPTIONS[awb_selected])
    _show_awb_selection()

def _awb_confirm(_args=None):
    global awb_mode, awb_stored_idx, menu_mode
    if not awb_mode:
        return
    if awb_selected != awb_stored_idx and _save_awb_setting(awb_selected):
        awb_stored_idx = awb_selected
        if preview_zoom > 1 and not no_camera:
            camera.set_controls(_focus_controls())
    awb_mode = False
    try:
        tell_arduino(Command.AWB_EXIT)
    except Exception as exc:
        logging.warning("awb: failed to notify controller to exit AWB mode: %s", exc)
    # If we came from menu, go back to menu; otherwise show ready screen
    if menu_mode:
        _show_menu_screen()
    else:
        show_ready_to_scan()

def _awb_cancel(_args=None):
    global awb_mode, menu_mode
    if not awb_mode:
        return
    logging.info("awb: canceled by user")
    awb_mode = False
    try:
        tell_arduino(Command.AWB_EXIT)
    except Exception as exc:
        logging.warning("awb: failed to notify controller to exit AWB mode: %s", exc)
    # If we came from menu, go back to menu; otherwise show ready screen
    if menu_mode:
        _show_menu_screen()
    else:
        show_ready_to_scan()

# --- End AWB Menu ---

# --- Scan Target Menu ---

def _load_target_setting() -> int:
    """Load the stored scan target mode index from file. Returns 2 (GPIO5) as default."""
    if os.path.exists(TARGET_FILE):
        try:
            with open(TARGET_FILE, "r") as f:
                idx = int(f.read().strip())
                if 0 <= idx < len(TARGET_OPTIONS):
                    return idx
        except (ValueError, IOError):
            pass
    return 2  # Default to GPIO5 (auto mode)

def _save_target_setting(idx: int):
    try:
        with open(TARGET_FILE, "w") as f:
            f.write(str(idx))
        logging.info("target: saved setting %d (%s)", idx, TARGET_OPTIONS[idx][0])
        _eeprom_backup_all()
    except IOError as e:
        logging.error("target: failed to save setting: %s", e)

def _show_target_selection():
    global target_selected, target_scroll_offset, current_screen, pending_overlay, overlay_ready, preview_started, target_stored_idx
    lines = [_("target.title"), "", ""]
    for i, opt in enumerate(TARGET_OPTIONS):
        lines.append(_get_target_switch_label() if i == 2 else opt[0])
    lines.append("")
    stored_label = _get_target_switch_label() if target_stored_idx == 2 else TARGET_OPTIONS[target_stored_idx][0]
    lines.append(_("target.current", label=stored_label))

    selected_line_idx = 3 + target_selected  # 3 = title + 2 empty lines
    logo_height = _get_logo_height()
    button_area_height = 60
    available_height = preview_size[1] - logo_height - 10 - button_area_height if preview_size else 400
    estimated_line_height = 40
    max_visible_lines = max(1, int(available_height / estimated_line_height))

    if selected_line_idx < target_scroll_offset:
        target_scroll_offset = max(0, selected_line_idx)
    elif selected_line_idx >= target_scroll_offset + max_visible_lines:
        target_scroll_offset = max(0, selected_line_idx - max_visible_lines + 1)

    button_labels = {2: _("btn.back"), 3: _("btn.up"), 5: _("btn.down"), 6: _("btn.ok")}
    overlay = _build_menu_overlay(lines, button_labels=button_labels, scroll_offset=target_scroll_offset,
                                  highlighted_line=selected_line_idx)
    current_screen = "target"
    pending_overlay = overlay
    if not preview_started:
        logging.info("Target selection: starting preview for overlay")
        try:
            camera_start()
        except Exception as exc:
            logging.error("Target selection: failed to start preview: %s", exc)
    overlay_ready = True
    _apply_overlay_if_ready()
    if pending_overlay is not None:
        threading.Timer(0.2, _apply_overlay_if_ready).start()

def _enter_target_mode():
    global target_mode, target_selected, target_stored_idx
    logging.info("target: entering target selection menu")
    target_mode = True
    # Load and cache the stored setting once when entering menu
    target_stored_idx = _load_target_setting()
    target_selected = target_stored_idx
    _show_target_selection()

def _target_prev(_args=None):
    global target_selected, target_validation_error, target_mode
    if not target_mode:
        logging.warning("target: _target_prev called but target_mode is False")
        return
    # Ignore navigation when in validation error mode
    if target_validation_error:
        logging.debug("target: ignoring prev navigation in validation error mode")
        return
    target_selected = (target_selected - 1) % len(TARGET_OPTIONS)
    logging.info("target: selected %s (prev)", TARGET_OPTIONS[target_selected][0])
    _show_target_selection()

def _target_next(_args=None):
    global target_selected, target_validation_error, target_mode
    if not target_mode:
        logging.warning("target: _target_next called but target_mode is False")
        return
    # Ignore navigation when in validation error mode
    if target_validation_error:
        logging.debug("target: ignoring next navigation in validation error mode")
        return
    target_selected = (target_selected + 1) % len(TARGET_OPTIONS)
    logging.info("target: selected %s (next)", TARGET_OPTIONS[target_selected][0])
    _show_target_selection()

def _validate_host_target() -> list:
    """Validate Host Computer target connectivity.
    Returns list of failed tests: empty if all pass, otherwise ["ping"], ["ssh"], ["write"], or combinations.
    """
    failures = []
    user_and_host = _read_user_and_host()
    scan_destination = _read_scan_destination()
    
    if not user_and_host or not scan_destination:
        logging.warning("target: missing host or scan destination")
        failures.append("config")
        return failures
    
    host = user_and_host.split("@", 1)[-1] if user_and_host else None
    if not host:
        failures.append("config")
        return failures
    
    try:
        address = ethernet.resolve(host)
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        logging.warning("target: Ethernet lookup failed for %s: %s", host, error)
        return ["ping"]
    logging.info("target: validating ping to %s via eth0", host)
    ping_result = subprocess.run(
        ["ping", "-c", "1", "-W", "2", "-I", "eth0", address],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    if ping_result.returncode != 0:
        logging.warning("target: ping failed to %s via eth0 (connect scanner via ethernet cable to same network as host)", host)
        failures.append("ping")
        return failures  # No point testing further if ping fails
    logging.info("target: ping to %s via eth0 OK", host)
    
    logging.info("target: validating write to %s:%s", user_and_host, scan_destination)
    result = _probe_remote_path(user_and_host, scan_destination)
    if result.returncode:
        logging.warning("target: ssh/write test failed: %s", result.stderr.strip())
        return ["ssh" if result.returncode == 255 else "write"]
    return []

def _show_target_validation_error():
    """Show error screen with specific failed tests."""
    global current_screen, pending_overlay, overlay_ready, preview_started, target_validation_failures
    
    lines = [_("target.error.title"), ""]

    if "config" in target_validation_failures:
        lines.append(_("target.error.no-config"))
        lines.append(_("target.error.run-pairing"))
    else:
        if "ping" in target_validation_failures:
            lines.append(_("target.error.ping"))
            lines.append(_("target.error.ping-hint"))
        if "ssh" in target_validation_failures:
            lines.append(_("target.error.ssh"))
            lines.append(_("target.error.ssh-hint"))
        if "write" in target_validation_failures:
            lines.append(_("target.error.write"))
            lines.append(_("target.error.write-hint"))

    button_labels = {2: _("btn.back")}
    overlay = _build_menu_overlay(lines, button_labels=button_labels)
    current_screen = "target_validation_error"
    pending_overlay = overlay
    if not preview_started:
        try:
            camera_start()
        except Exception as exc:
            logging.error("Target validation error: failed to start preview: %s", exc)
    overlay_ready = True
    _apply_overlay_if_ready()
    if pending_overlay is not None:
        threading.Timer(0.2, _apply_overlay_if_ready).start()

def _target_confirm(_args=None):
    global target_mode, target_stored_idx, target_selected, menu_mode, target_validation_error, target_validation_failures
    if not target_mode:
        return
    
    # If we're in validation error mode, just go back to target selection
    if target_validation_error:
        target_validation_error = False
        target_validation_failures = []
        # Ensure target_mode is still True (should be, but make it explicit)
        target_mode = True
        logging.info("target: returning to target selection from validation error (via confirm)")
        # Don't send any command to Arduino - it should still be in target mode
        # The Arduino's targetMode flag should still be true
        _show_target_selection()
        return
    
    if state.scanning or _transfer_busy():
        show_update_screen([_("screen.waiting-for-files-to-sync.title")])
        return
    logging.info("target: confirmed %s", TARGET_OPTIONS[target_selected][0])
    
    # Store previous selection in case validation fails
    previous_selected = target_stored_idx
    
    # If selecting "Host Computer", validate first
    target_value = TARGET_OPTIONS[target_selected][1]
    if target_value == 0:  # Host Computer
        logging.info("target: validating Host Computer connectivity...")
        show_update_screen([_("target.checking"), _("target.please-wait")])
        failures = _validate_host_target()
        if failures:
            logging.warning("target: validation failed: %s", failures)
            # Restore previous selection
            target_selected = previous_selected
            target_validation_error = True
            target_validation_failures = failures
            _show_target_validation_error()
            return  # Don't change target, stay in target_mode
    
    # Validation passed (or not needed), proceed with target change
    _save_target_setting(target_selected)
    target_stored_idx = target_selected  # Update cached stored index
    target_mode = False
    target_validation_error = False
    target_validation_failures = []
    try:
        tell_arduino(Command.TARGET_EXIT)
    except Exception as exc:
        logging.warning("target: failed to notify controller to exit target mode: %s", exc)
    
    switch_lsyncd_config(GPIO.input(5) if target_value == 2 else target_value)

    # If we came from menu, go back to menu; otherwise show ready screen
    # Note: show_ready_to_scan() will use the updated storage_location to show the correct screen
    if menu_mode:
        _show_menu_screen()
    else:
        # Explicitly show the correct ready screen based on storage_location
        if storage_location == 1:
            show_screen("ready-to-scan-local")
        elif storage_location == 0:
            show_screen("ready-to-scan-net")
        else:
            show_ready_to_scan()

def _target_cancel(_args=None):
    global target_mode, menu_mode, target_validation_error, target_validation_failures
    if not target_mode:
        return
    
    # If we're in validation error mode, go back to target selection
    if target_validation_error:
        target_validation_error = False
        target_validation_failures = []
        # Ensure target_mode is still True (should be, but make it explicit)
        target_mode = True
        logging.info("target: returning to target selection from validation error")
        # Don't send TARGET_EXIT to Arduino - it should still be in target mode
        # The Arduino's targetMode flag should still be true from when we entered
        _show_target_selection()
        return
    
    logging.info("target: canceled by user")
    target_mode = False
    target_validation_error = False
    target_validation_failures = []
    try:
        tell_arduino(Command.TARGET_EXIT)
    except Exception as exc:
        logging.warning("target: failed to notify controller to exit target mode: %s", exc)
    # If we came from menu, go back to menu; otherwise show ready screen
    if menu_mode:
        _show_menu_screen()
    else:
        show_ready_to_scan()

# --- End Scan Target Menu ---

# --- WiFi Setup Menu ---

def _load_wifi_networks() -> list:
    """Load the stored WiFi networks from file. Returns list of dicts with 'ssid' and 'timestamp'."""
    if os.path.exists(WIFI_NETWORKS_FILE):
        try:
            import json
            with open(WIFI_NETWORKS_FILE, "r") as f:
                data = json.load(f)
                return data.get("networks", [])[:5]  # Limit to 5
        except (ValueError, IOError) as e:
            logging.error("wifi: failed to load networks: %s", e)
    return []

def _save_wifi_network(ssid: str):
    """Save a WiFi network to the networks file, keeping only the last 5."""
    import json
    import time
    networks = _load_wifi_networks()
    # Remove existing entry for this SSID if present
    networks = [n for n in networks if n.get("ssid") != ssid]
    # Add new entry at the beginning
    networks.insert(0, {"ssid": ssid, "timestamp": int(time.time())})
    # Keep only the last 5
    networks = networks[:5]
    try:
        with open(WIFI_NETWORKS_FILE, "w") as f:
            json.dump({"networks": networks}, f)
        logging.info("wifi: saved network %s", ssid)
        _eeprom_backup_all()
    except IOError as e:
        logging.error("wifi: failed to save network: %s", e)

def _show_wifi_menu():
    """Display the WiFi setup menu with configured networks."""
    global wifi_selected, wifi_scroll_offset, current_screen, pending_overlay, overlay_ready, preview_started
    
    networks = _load_wifi_networks()
    lines = [_("wifi.title"), "", ""]

    menu_options = [_("wifi.start-setup")]
    for net in networks:
        menu_options.append(f"  {net.get('ssid', 'Unknown')}")

    for option in menu_options:
        lines.append(option)

    lines.append("")
    if networks:
        lines.append(_("wifi.configured"))
    else:
        lines.append(_("wifi.no-networks"))

    # Calculate scroll offset to keep selected item visible
    selected_line_idx = 3 + wifi_selected
    logo_height = _get_logo_height()
    button_area_height = 60
    available_height = preview_size[1] - logo_height - 10 - button_area_height if preview_size else 400
    estimated_line_height = 40
    max_visible_lines = max(1, int(available_height / estimated_line_height))

    if selected_line_idx < wifi_scroll_offset:
        wifi_scroll_offset = max(0, selected_line_idx)
    elif selected_line_idx >= wifi_scroll_offset + max_visible_lines:
        wifi_scroll_offset = max(0, selected_line_idx - max_visible_lines + 1)

    button_labels = {2: _("btn.back"), 3: _("btn.up"), 5: _("btn.down"), 6: _("btn.ok")}
    overlay = _build_menu_overlay(lines, button_labels=button_labels, scroll_offset=wifi_scroll_offset,
                                  highlighted_line=selected_line_idx)
    current_screen = "wifi"
    pending_overlay = overlay
    logging.info("wifi: showing menu with %d options, selected=%d, preview_started=%s", 
                 len(menu_options), wifi_selected, preview_started)
    if not preview_started:
        logging.info("WiFi menu: starting preview for overlay")
        try:
            camera_start()
        except Exception as exc:
            logging.error("WiFi menu: failed to start preview: %s", exc)
    overlay_ready = True
    _apply_overlay_if_ready()
    if pending_overlay is not None:
        threading.Timer(0.2, _apply_overlay_if_ready).start()

def _enter_wifi_mode():
    """Enter the WiFi setup menu."""
    global wifi_mode, wifi_selected, wifi_scroll_offset
    logging.info("wifi: entering WiFi setup menu")
    wifi_mode = True
    wifi_selected = 0
    wifi_scroll_offset = 0
    _show_wifi_menu()

def _wifi_prev(_args=None):
    """Navigate up in the WiFi menu."""
    global wifi_selected
    if not wifi_mode:
        return
    networks = _load_wifi_networks()
    menu_count = 1 + len(networks)  # "Start Setup" + configured networks
    wifi_selected = (wifi_selected - 1 + menu_count) % menu_count
    logging.info("wifi: selected item %d", wifi_selected)
    _show_wifi_menu()

def _wifi_next(_args=None):
    """Navigate down in the WiFi menu."""
    global wifi_selected
    if not wifi_mode:
        return
    networks = _load_wifi_networks()
    menu_count = 1 + len(networks)
    wifi_selected = (wifi_selected + 1) % menu_count
    logging.info("wifi: selected item %d", wifi_selected)
    _show_wifi_menu()

def _wifi_confirm(_args=None):
    """Confirm selection in the WiFi menu."""
    global wifi_mode, wifi_portal_process, menu_mode
    logging.info("wifi: _wifi_confirm called, wifi_mode=%s, wifi_selected=%d", wifi_mode, wifi_selected)
    if not wifi_mode:
        logging.warning("wifi: _wifi_confirm called but wifi_mode is False")
        return
    
    if wifi_selected == 0:
        # Start captive portal setup
        logging.info("wifi: starting captive portal setup")
        _start_wifi_portal()
    else:
        # Selected a configured network - reconnect using existing NM profile
        networks = _load_wifi_networks()
        logging.info("wifi: selected item %d, networks count=%d", wifi_selected, len(networks))
        if wifi_selected - 1 < len(networks):
            ssid = networks[wifi_selected - 1].get("ssid", "Unknown")
            logging.info("wifi: reconnecting to configured network: %s", ssid)
            _reconnect_wifi(ssid)
        else:
            logging.warning("wifi: wifi_selected %d out of range (networks: %d)", wifi_selected, len(networks))

def _wifi_cancel(_args=None):
    """Cancel and exit the WiFi menu."""
    global wifi_mode, wifi_portal_process, menu_mode
    if not wifi_mode:
        return
    
    logging.info("wifi: canceled by user")
    
    # Stop portal if running
    if wifi_portal_process is not None:
        logging.info("wifi: stopping captive portal")
        try:
            wifi_portal_process.terminate()
            wifi_portal_process.wait(timeout=5)
        except Exception as e:
            logging.warning("wifi: failed to stop portal cleanly: %s", e)
            try:
                wifi_portal_process.kill()
            except:
                pass
        wifi_portal_process = None
    
    wifi_mode = False
    
    # If we came from menu, go back to menu; otherwise show ready screen
    if menu_mode:
        _show_menu_screen()
    else:
        show_ready_to_scan()

def _reconnect_wifi(ssid: str):
    """Reconnect to a configured WiFi network using the existing NM profile."""
    global current_screen, pending_overlay, overlay_ready, wifi_mode, preview_started
    
    logging.info("wifi: attempting to reconnect to %s", ssid)
    
    lines = [
        _("wifi.heading"),
        "",
        "",
        _("wifi.connecting-to"),
        f"  {ssid}",
        "",
        _("wifi.please-wait"),
    ]
    button_labels = {}  # No buttons during connection
    overlay = _build_menu_overlay(lines, button_labels=button_labels)
    current_screen = "wifi-connecting"
    pending_overlay = overlay
    overlay_ready = True
    _apply_overlay_if_ready()
    
    success = False
    try:
        # Run as pi user with system bus (same as portal)
        result = subprocess.run(
            ["sudo", "-u", "pi", "nmcli", "connection", "up", "id", ssid],
            capture_output=True,
            text=True,
            timeout=30,
        )
        if result.returncode == 0:
            logging.info("wifi: successfully reconnected to %s", ssid)
            success = True
        else:
            err = (result.stderr or result.stdout or "").strip()
            logging.warning("wifi: reconnect to %s failed (exit %d): %s", ssid, result.returncode, err)
    except subprocess.TimeoutExpired:
        logging.warning("wifi: reconnect to %s timed out", ssid)
    except Exception as e:
        logging.warning("wifi: reconnect failed: %s", e)
    
    if success:
        lines = [
            _("wifi.heading"),
            "",
            "",
            _("wifi.connected-to"),
            f"  {ssid}",
            "",
            "",
        ]
        overlay = _build_menu_overlay(lines, button_labels={})
        pending_overlay = overlay
        overlay_ready = True
        _apply_overlay_if_ready()
        time.sleep(2)

        wifi_mode = False
        try:
            tell_arduino(Command.WIFI_EXIT)
        except Exception as exc:
            logging.warning("wifi: failed to notify controller to exit WiFi mode: %s", exc)
        if menu_mode:
            _show_menu_screen()
        else:
            show_ready_to_scan()
    else:
        lines = [
            _("wifi.heading"),
            "",
            "",
            _("wifi.connect-failed"),
            "",
            _("wifi.could-not-connect"),
            f"  {ssid}",
        ]
        button_labels = {6: _("btn.ok")}
        overlay = _build_menu_overlay(lines, button_labels=button_labels)
        pending_overlay = overlay
        overlay_ready = True
        _apply_overlay_if_ready()
        time.sleep(3)
        
        # Return to WiFi menu
        _show_wifi_menu()


def _start_wifi_portal():
    """Start the WiFi captive portal subprocess."""
    global wifi_portal_process, current_screen, pending_overlay, overlay_ready
    
    portal_script = os.path.join(os.path.dirname(__file__), "wifi_portal", "portal.py")
    
    if not os.path.exists(portal_script):
        logging.error("wifi: portal script not found at %s", portal_script)
        lines = [_("wifi.error-title"), "", "", _("wifi.portal-not-installed"), "", _("wifi.update-firmware")]
        button_labels = {2: _("btn.back")}
        overlay = _build_menu_overlay(lines, button_labels=button_labels)
        current_screen = "wifi-error"
        pending_overlay = overlay
        overlay_ready = True
        _apply_overlay_if_ready()
        return

    lines = [
        _("wifi.title"),
        "",
        "",
        _("wifi.portal-starting"),
        "",
        _("wifi.portal-connect"),
        _("wifi.portal-network-name"),
        "",
        _("wifi.portal-open-website"),
        _("wifi.portal-configure"),
    ]
    button_labels = {2: _("btn.cancel")}
    overlay = _build_menu_overlay(lines, button_labels=button_labels)
    current_screen = "wifi-portal"
    pending_overlay = overlay
    overlay_ready = True
    _apply_overlay_if_ready()
    
    # Start portal as subprocess
    try:
        wifi_portal_process = subprocess.Popen(
            ["sudo", "python3", portal_script],
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True
        )
        logging.info("wifi: captive portal started with PID %d", wifi_portal_process.pid)
        
        # Start a thread to monitor the portal process
        threading.Thread(target=_monitor_wifi_portal, daemon=True).start()
    except Exception as e:
        logging.error("wifi: failed to start captive portal: %s", e)
        wifi_portal_process = None

def _monitor_wifi_portal():
    """Monitor the WiFi portal subprocess for completion."""
    global wifi_portal_process, wifi_mode
    
    if wifi_portal_process is None:
        return
    
    portal_exit_code = -1
    try:
        # Read output and wait for completion
        output, _ = wifi_portal_process.communicate(timeout=300)  # 5 minute timeout
        portal_exit_code = wifi_portal_process.returncode
        
        logging.info("wifi: portal exited with code %d", portal_exit_code)
        if output:
            for line in output.strip().split('\n'):
                logging.info("wifi portal: %s", line)
        
        if portal_exit_code == 0:
            logging.info("wifi: portal completed successfully")
    except subprocess.TimeoutExpired:
        logging.warning("wifi: portal timed out")
        wifi_portal_process.kill()
    except Exception as e:
        logging.error("wifi: error monitoring portal: %s", e)
    finally:
        wifi_portal_process = None
        
        # Return to menu if still in wifi mode
        logging.info("wifi: portal monitor cleanup, wifi_mode=%s, portal_exit_code=%d, menu_mode=%s", 
                     wifi_mode, portal_exit_code, menu_mode)
        if wifi_mode:
            if portal_exit_code == 0:
                # Success - exit WiFi menu and return to main menu
                logging.info("wifi: portal succeeded, exiting WiFi mode")
                wifi_mode = False
                try:
                    tell_arduino(Command.WIFI_EXIT)
                except Exception as exc:
                    logging.warning("wifi: failed to notify controller to exit WiFi mode: %s", exc)
                if menu_mode:
                    _show_menu_screen()
                else:
                    show_ready_to_scan()
            else:
                # Failed/cancelled - return to WiFi submenu so user can try again
                logging.info("wifi: portal cancelled/failed, returning to WiFi menu")
                _show_wifi_menu()
        else:
            logging.warning("wifi: portal monitor - wifi_mode was False")

# --- End WiFi Setup Menu ---

def _run_otp_scheduler() -> bool:
    candidates = [
        "/usr/local/sbin/filmkorn-otp-schedule.sh",
        os.path.join(repo_root, "raspi", "scanner-helpers", "filmkorn-otp-schedule.sh"),
    ]
    for path in candidates:
        if os.path.exists(path):
            schedule = subprocess.run(
                ["sudo", path],
                check=False,
                capture_output=True,
                text=True,
            )
            if schedule.returncode == 0:
                logging.info("pairing: expiry scheduled via %s", path)
                return True
            logging.error(
                "pairing: failed to schedule OTP expiry via %s: %s",
                path,
                schedule.stderr.strip(),
            )
            return False
    logging.error("pairing: OTP scheduler script not found")
    return False

def _enable_pairing_password(code: str, expires_at: int) -> bool:
    config_lines = "PasswordAuthentication yes\nKbdInteractiveAuthentication yes\n"
    try:
        result = subprocess.run(
            [
                "sudo",
                "/bin/sh",
                "-c",
                "mkdir -p /etc/ssh/sshd_config.d && "
                "printf '%s' \"$1\" | tee /etc/ssh/sshd_config.d/filmkorn-password.conf >/dev/null",
                "_",
                config_lines,
            ],
            check=False,
            capture_output=True,
            text=True,
        )
        if result.returncode != 0:
            logging.error("pairing: failed to enable password auth: %s", result.stderr.strip())
            return False
        logging.info("pairing: password authentication enabled")
        expiry_result = subprocess.run(
            [
                "sudo",
                "/bin/sh",
                "-c",
                "mkdir -p /var/lib/filmkorn && printf '%s\\n' \"$1\" | tee /var/lib/filmkorn/otp_expires_at >/dev/null",
                "_",
                str(expires_at),
            ],
            check=False,
            capture_output=True,
            text=True,
        )
        if expiry_result.returncode != 0:
            logging.error("pairing: failed to write OTP expiry: %s", expiry_result.stderr.strip())
            return False
        logging.info("pairing: expiry timestamp written")
        passwd_result = subprocess.run(
            ["sudo", "/bin/sh", "-c", "echo \"pi:$1\" | chpasswd", "_", code],
            check=False,
            capture_output=True,
            text=True,
        )
        if passwd_result.returncode != 0:
            logging.error("pairing: failed to set pi password: %s", passwd_result.stderr.strip())
            return False
        logging.info("pairing: pi password set")
        if not _run_otp_scheduler():
            return False
        restart = subprocess.run(
            ["sudo", "/bin/sh", "-c", "systemctl reload ssh || systemctl restart ssh"],
            check=False,
            capture_output=True,
            text=True,
        )
        if restart.returncode != 0:
            logging.error("pairing: failed to reload ssh: %s", restart.stderr.strip())
            return False
        logging.info("pairing: ssh reloaded")
        return True
    except Exception as exc:
        logging.exception("pairing: enable password auth failed: %s", exc)
        return False

def _exit_pairing_mode_screen():
    global pairing_mode, pairing_exit_pending
    if not pairing_mode:
        return
    logging.info("pairing: auto-leaving pairing screen")
    pairing_mode = False
    if state.scanning:
        logging.info("pairing: forcing scan state to stopped")
        state.stop_scan()
    pairing_exit_pending = True
    if not sleep_mode:
        show_ready_to_scan()
    _reset_sleep_button_state()

def _cancel_pairing_mode():
    global pairing_mode, menu_mode
    if not pairing_mode:
        return
    logging.info("pairing: canceled by controller")
    pairing_mode = False
    global pairing_exit_pending
    pairing_exit_pending = True
    if state.scanning:
        logging.info("pairing: forcing scan state to stopped")
        state.stop_scan()
    # If we came from menu, go back to menu; otherwise show ready screen
    if menu_mode:
        _show_menu_screen()
    else:
        show_ready_to_scan()
    _reset_sleep_button_state()

def _enter_pairing_mode():
    global pairing_mode
    logging.info("pairing: entering pairing mode")
    logging.info(
        "pairing: enter state sleep_mode=%s current_screen=%s update_mode=%s",
        sleep_mode,
        current_screen,
        update_mode,
    )
    pairing_mode = True
    try:
        unit = scanner_identity.short_id()
        fingerprint = subprocess.check_output(
            ["ssh-keygen", "-lf", "/etc/ssh/ssh_host_ed25519_key.pub", "-E", "sha256"],
            text=True, timeout=3).split()[1]
    except (OSError, ValueError, IndexError, subprocess.SubprocessError):
        logging.exception("Cannot identify the scanner for pairing")
        show_update_screen([_("pairing.failed"), _("pairing.ssh-error")], button_labels={2: _("btn.back")})
        return
    code = f"{secrets.randbelow(1000000):06d}"
    expires_at = int(time.time()) + 120
    if not _enable_pairing_password(code, expires_at):
        show_update_screen([_("pairing.failed"), _("pairing.ssh-error")], button_labels={2: _("btn.back")})
        return
    logging.info("pairing: otp code generated")
    show_update_screen([f"Filmkorn {unit}", _("pairing.code-title"), code,
                        _("pairing.code-hint"), fingerprint[:17] + "…"],
                       button_labels={2: _("btn.back")})
    threading.Timer(120.0, _exit_pairing_mode_screen).start()

def _export_logs() -> str:
    export_script = os.path.join(os.path.dirname(__file__), "scanner-helpers", "export-logs.sh")
    if not os.path.exists(export_script):
        raise FileNotFoundError(export_script)
    # Log exports also write to the queue. Exclude them during maintenance.
    fd = os.open(manage.LOCK, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "r+") as lock:
        fcntl.flock(lock, fcntl.LOCK_SH | fcntl.LOCK_NB)
        result = subprocess.run(["sudo", export_script], capture_output=True, text=True)
    logging.info("logs: export stdout: %s", result.stdout.strip())
    if result.stderr.strip():
        logging.warning("logs: export stderr: %s", result.stderr.strip())
    if result.returncode != 0:
        raise RuntimeError(f"export failed code={result.returncode}")
    return result.stdout.strip()

def _enter_logs_mode():
    global logs_mode, logs_in_progress, last_status_screen
    if logs_mode or logs_in_progress:
        return
    logging.info("logs: entering log export mode")
    logs_mode = True
    logs_in_progress = True
    show_screen("generating-debug-log")
    try:
        output_path = _export_logs()
        logging.info("logs: export saved %s", output_path)
    except Exception as exc:
        logging.exception("logs: export failed: %s", exc)
    finally:
        logs_in_progress = False
        logs_mode = False
        try:
            tell_arduino(Command.LOGS_EXIT)
        except Exception as exc:
            logging.warning("logs: failed to notify controller to exit logs mode: %s", exc)
        # If we came from menu, go back to menu; otherwise show ready screen
        if menu_mode:
            _show_menu_screen()
        elif last_status_screen:
            show_screen(last_status_screen)
        else:
            show_ready_to_scan()

def _enter_unpair_mode():
    global unpair_mode, unpair_confirmation_mode, unpair_confirmation_selected
    logging.info("unpair: entering unpair confirmation mode")
    unpair_mode = True
    unpair_confirmation_mode = True
    unpair_confirmation_selected = 0  # Default to "No"
    _show_unpair_confirmation()

def _show_unpair_confirmation():
    global current_screen, pending_overlay, overlay_ready, preview_started
    lines = [_("unpair.title"), "", ""]
    lines.append(_("update.no"))
    lines.append(_("update.yes"))
    lines.append("")
    lines.append(_("unpair.detail"))
    button_labels = {2: _("btn.back"), 3: _("btn.up"), 5: _("btn.down"), 6: _("btn.ok")}
    overlay = _build_menu_overlay(lines, button_labels=button_labels,
                                  highlighted_line=3 + unpair_confirmation_selected)
    current_screen = "unpair_confirm"
    pending_overlay = overlay
    if not preview_started:
        try:
            camera_start()
        except Exception as exc:
            logging.error("Unpair confirm screen: failed to start preview: %s", exc)
    overlay_ready = True
    _apply_overlay_if_ready()
    if pending_overlay is not None:
        threading.Timer(0.2, _apply_overlay_if_ready).start()

def _unpair_prev(_args=None):
    global unpair_confirmation_selected
    if not unpair_mode:
        return
    unpair_confirmation_selected = (unpair_confirmation_selected - 1) % 2
    logging.info("unpair: selected %s", "No" if unpair_confirmation_selected == 0 else "Yes")
    _show_unpair_confirmation()

def _unpair_next(_args=None):
    global unpair_confirmation_selected
    if not unpair_mode:
        return
    unpair_confirmation_selected = (unpair_confirmation_selected + 1) % 2
    logging.info("unpair: selected %s", "No" if unpair_confirmation_selected == 0 else "Yes")
    _show_unpair_confirmation()

def _unpair_confirm(_args=None):
    global unpair_mode, unpair_confirmation_mode, unpair_in_progress
    if not unpair_mode:
        return
    if unpair_confirmation_selected == 0:
        # User selected "No" - go back to menu
        logging.info("unpair: user selected No, returning to menu")
        _unpair_cancel()
        return
    # User selected "Yes" - proceed with unpair
    logging.info("unpair: user confirmed, proceeding with factory reset")
    unpair_mode = False
    unpair_confirmation_mode = False
    unpair_in_progress = True
    try:
        with manage.idle():
            if not _eeprom_wipe():
                raise ValueError("Could not verify the EEPROM wipe")
            monitor.change_control(display, False, factory_reset=True)
            manage.factory_reset()
    except (OSError, ValueError, subprocess.SubprocessError):
        logging.exception("Factory reset stopped")
        unpair_in_progress = False
        _unpair_cancel()
        return

    if state.locked_pot is not None:
        _return_to_manual([state.locked_pot & 255, state.locked_pot >> 8])
    # Delete all preference dotfiles
    preference_files = [
        EXPOSURE_LOCK_FILE,
        AWB_FILE,           # .awb_mode
        TARGET_FILE,        # .scan_target_mode
        MCU_HEX_HASH_FILE,  # .mcu_hex_hash
        WIFI_NETWORKS_FILE, # .wifi_networks
        MOTOR_CALIB_FILE,   # .motor_calibration
        FILMEND_FILE,       # .filmend_mode
        BOARD_REV_FILE,     # .board_revision
        ".user_and_host",
        ".scan_destination",
        ".host_path",
    ]
    for pref_file in preference_files:
        file_path = pref_file if os.path.isabs(pref_file) else os.path.join(os.path.dirname(__file__), pref_file)
        if os.path.exists(file_path):
            try:
                os.remove(file_path)
                logging.info("unpair: deleted preference file: %s", file_path)
            except Exception as exc:
                logging.warning("unpair: failed to delete %s: %s", file_path, exc)

    show_screen("unpaired-from-client")
    time.sleep(5)
    # Go back to menu or ready screen
    if menu_mode:
        _show_menu_screen()
    elif last_status_screen:
        show_screen(last_status_screen)
    else:
        show_ready_to_scan()
    unpair_in_progress = False

def _unpair_cancel(_args=None):
    global unpair_mode, unpair_confirmation_mode
    logging.info("unpair: canceled by user")
    unpair_mode = False
    unpair_confirmation_mode = False
    clear_overlay()
    # Return to menu if we came from there
    # Note: Arduino should have already changed state to MENU_MAIN when it sent CMD_UNPAIR_CANCEL
    # But if we're canceling from Python (e.g., user selected "No"), tell Arduino to go back
    if menu_mode:
        try:
            tell_arduino(Command.MENU_EXIT)  # This will be handled as menu back, not full exit
        except Exception as exc:
            logging.warning("unpair: failed to notify controller: %s", exc)
        _show_menu_screen()
    else:
        show_ready_to_scan()

def _show_menu_screen():
    global current_screen, pending_overlay, idle_since, overlay_ready, menu_selected, menu_scroll_offset, awb_stored_idx, target_stored_idx, filmend_stored_idx
    # Ensure settings are loaded (in case they changed)
    awb_stored_idx = _load_awb_setting()
    target_stored_idx = _load_target_setting()
    filmend_stored_idx = _load_filmend_setting()
    lines = [_("menu.title"), "", ""]  # Extra empty line after title
    for item_key in MENU_ITEMS:
        if item_key is None:
            display_item = "—"
        elif item_key == "menu.item.preview-wb":
            display_item = _(item_key, label=_(AWB_OPTIONS[awb_stored_idx]))
        elif item_key == "menu.item.scan-target":
            target_label = _get_target_switch_label() if target_stored_idx == 2 else TARGET_OPTIONS[target_stored_idx][0]
            display_item = _("menu.item.scan-target", target=target_label)
        elif item_key == "menu.item.language":
            locale_name = _("locale.name")
            display_item = _("menu.item.language", name=locale_name)
        elif item_key == "menu.item.filmend-sensor":
            filmend_label = _(FILMEND_OPTIONS[filmend_stored_idx][0])
            display_item = _("menu.item.filmend-sensor", mode=filmend_label)
        else:
            display_item = _(item_key)
        lines.append(display_item)
    lines.append("")  # Empty line after menu items

    # Calculate scroll offset to keep selected item visible
    selected_line_idx = 3 + menu_selected  # 3 = title + 2 empty lines
    logo_height = _get_logo_height()
    button_area_height = 60  # Approximate
    available_height = preview_size[1] - logo_height - 10 - button_area_height if preview_size else 400
    estimated_line_height = 40  # Approximate line height
    max_visible_lines = max(1, int(available_height / estimated_line_height))

    # Adjust scroll to keep selected item visible
    if selected_line_idx < menu_scroll_offset:
        menu_scroll_offset = max(0, selected_line_idx)
    elif selected_line_idx >= menu_scroll_offset + max_visible_lines:
        menu_scroll_offset = max(0, selected_line_idx - max_visible_lines + 1)

    # Button labels: Slot 2=Back, 3=Up, 5=Down, 6=OK
    button_labels = {2: _("btn.back"), 3: _("btn.up"), 5: _("btn.down"), 6: _("btn.ok")}
    overlay = _build_menu_overlay(lines, button_labels=button_labels, scroll_offset=menu_scroll_offset,
                                  highlighted_line=selected_line_idx)
    current_screen = "menu"
    idle_since = None
    pending_overlay = overlay
    if not preview_started:
        logging.info("Menu screen: starting preview for overlay")
        try:
            camera_start()
        except Exception as exc:
            logging.error("Menu screen: failed to start preview: %s", exc)
    overlay_ready = True
    _apply_overlay_if_ready()
    if pending_overlay is not None:
        threading.Timer(0.2, _apply_overlay_if_ready).start()

def _enter_menu_mode(item_count):
    global menu_mode, menu_selected, MENU_ITEMS, remote_panel
    # Older controllers still select the third slot. Keep subsequent actions aligned
    # until the firmware updates. The oldest controllers omit Remote and report zero.
    MENU_ITEMS = BASE_MENU_ITEMS.copy()
    if item_count in (0, 12):
        MENU_ITEMS.insert(2, None)
    if item_count:
        MENU_ITEMS.append("menu.item.remote")
    remote_panel = None
    logging.info("menu: entering menu mode")
    menu_mode = True
    menu_selected = 0
    _show_menu_screen()

def _menu_active():
    return (menu_mode or update_mode or pairing_mode or awb_mode or locale_mode or filmend_mode
            or target_mode or wifi_mode or unpair_mode or logs_mode)


def _recover_stale_menu():
    global menu_mode, remote_panel, update_mode, update_confirmation_mode, awb_mode, update_timer
    global target_mode, locale_mode, filmend_mode, unpair_mode, unpair_confirmation_mode, logs_mode
    global pairing_mode, pairing_exit_pending
    # Keep active jobs and mandatory destination selection on screen.
    if update_in_progress or unpair_in_progress or logs_in_progress:
        return
    if target_mode and target_validation_error:
        tell_arduino(Command.TARGET_REENTER)
        return
    if update_timer:
        update_timer.cancel()
        update_timer = None
    logging.warning("Rejected scan after missed menu exit")
    menu_mode = False
    remote_panel = None
    update_mode = update_confirmation_mode = False
    unpair_mode = unpair_confirmation_mode = False
    awb_mode = locale_mode = filmend_mode = target_mode = logs_mode = False
    # A deferred PAIRING_EXIT would put the controller back in the main menu.
    pairing_exit_pending = False
    if pairing_mode:
        pairing_mode = False
        _reset_sleep_button_state()
    if wifi_mode:
        _wifi_cancel()
    else:
        show_ready_to_scan()


def _exit_menu_mode():
    global menu_mode, remote_panel
    remote_panel = None
    logging.info("menu: exiting menu mode")
    menu_mode = False
    try:
        tell_arduino(Command.MENU_EXIT)
    except Exception as exc:
        logging.warning("menu: failed to notify controller to exit menu mode: %s", exc)
    # Always show the current ready screen based on storage_location, not the cached last_status_screen
    # This ensures the screen is correct after target changes
    show_ready_to_scan()

def _menu_prev():
    global menu_selected
    if not menu_mode:
        return
    menu_selected = (menu_selected - 1 + len(MENU_ITEMS)) % len(MENU_ITEMS)
    logging.info("menu: selected item %d: %s", menu_selected, MENU_ITEMS[menu_selected])
    _show_menu_screen()

def _menu_next():
    global menu_selected
    if not menu_mode:
        return
    menu_selected = (menu_selected + 1) % len(MENU_ITEMS)
    logging.info("menu: selected item %d: %s", menu_selected, MENU_ITEMS[menu_selected])
    _show_menu_screen()

# --- Language Selection Submenu ---

def _show_locale_selection():
    global current_screen, pending_overlay, overlay_ready
    lines = [_("locale.title"), "", ""]
    for opt in LOCALE_OPTIONS:
        lines.append(opt[1])
    lines.append("")
    active_name = dict(LOCALE_OPTIONS).get(current_locale, current_locale)
    lines.append(_("locale.current", name=active_name))

    button_labels = {2: _("btn.back"), 3: _("btn.up"), 5: _("btn.down"), 6: _("btn.ok")}
    overlay = _build_menu_overlay(lines, button_labels=button_labels, highlighted_line=3 + locale_selected)
    current_screen = "locale"
    pending_overlay = overlay
    overlay_ready = True
    _apply_overlay_if_ready()
    if pending_overlay is not None:
        threading.Timer(0.2, _apply_overlay_if_ready).start()

def _enter_locale_mode():
    global locale_mode, locale_selected
    logging.info("locale: entering language selection submenu")
    locale_mode = True
    codes = [c for c, _ in LOCALE_OPTIONS]
    locale_selected = codes.index(current_locale) if current_locale in codes else 0
    _show_locale_selection()

def _locale_prev(_args=None):
    global locale_selected
    if not locale_mode:
        return
    locale_selected = (locale_selected - 1) % len(LOCALE_OPTIONS)
    _show_locale_selection()

def _locale_next(_args=None):
    global locale_selected
    if not locale_mode:
        return
    locale_selected = (locale_selected + 1) % len(LOCALE_OPTIONS)
    _show_locale_selection()

def _locale_confirm(_args=None):
    global locale_mode
    if not locale_mode:
        return
    new_code = LOCALE_OPTIONS[locale_selected][0]
    logging.info("locale: confirmed %s", new_code)
    _save_locale_setting(new_code)
    _load_locale(new_code)
    overlay_cache.clear()
    locale_mode = False
    try:
        tell_arduino(Command.LOCALE_EXIT)
    except Exception as exc:
        logging.warning("locale: failed to notify Arduino: %s", exc)
    _show_menu_screen()

def _locale_cancel(_args=None):
    global locale_mode
    if not locale_mode:
        return
    logging.info("locale: canceled")
    locale_mode = False
    try:
        tell_arduino(Command.LOCALE_EXIT)
    except Exception as exc:
        logging.warning("locale: failed to notify Arduino: %s", exc)
    _show_menu_screen()

# --- End Language Selection Submenu ---

# --- Film-end Sensor Submenu ---

def _show_filmend_selection():
    global current_screen, pending_overlay, overlay_ready
    lines = [_("filmend.title"), "", ""]
    for opt in FILMEND_OPTIONS:
        lines.append(_(opt[0]))
    lines.append("")
    stored_label = _(FILMEND_OPTIONS[filmend_stored_idx][0])
    lines.append(_("filmend.current", label=stored_label))

    button_labels = {2: _("btn.back"), 3: _("btn.up"), 5: _("btn.down"), 6: _("btn.ok")}
    overlay = _build_menu_overlay(lines, button_labels=button_labels, highlighted_line=3 + filmend_selected)
    current_screen = "filmend"
    pending_overlay = overlay
    overlay_ready = True
    _apply_overlay_if_ready()
    if pending_overlay is not None:
        threading.Timer(0.2, _apply_overlay_if_ready).start()

def _enter_filmend_mode():
    global filmend_mode, filmend_selected, filmend_stored_idx
    logging.info("filmend: entering film-end sensor submenu")
    filmend_mode = True
    filmend_stored_idx = _load_filmend_setting()
    filmend_selected = filmend_stored_idx
    _show_filmend_selection()

def _filmend_prev(_args=None):
    global filmend_selected
    if not filmend_mode:
        return
    filmend_selected = (filmend_selected - 1) % len(FILMEND_OPTIONS)
    _show_filmend_selection()

def _filmend_next(_args=None):
    global filmend_selected
    if not filmend_mode:
        return
    filmend_selected = (filmend_selected + 1) % len(FILMEND_OPTIONS)
    _show_filmend_selection()

def _filmend_confirm(_args=None):
    global filmend_mode, filmend_stored_idx
    if not filmend_mode:
        return
    logging.info("filmend: confirmed %s", FILMEND_OPTIONS[filmend_selected][0])
    _save_filmend_setting(filmend_selected)
    if filmend_selected != filmend_stored_idx:
        state.reset_gate()
    filmend_stored_idx = filmend_selected
    filmend_mode = False
    _configure_controller()
    try:
        tell_arduino(Command.FILMEND_EXIT)
    except Exception as exc:
        logging.warning("filmend: failed to notify Arduino: %s", exc)
    _show_menu_screen()

def _filmend_cancel(_args=None):
    global filmend_mode
    if not filmend_mode:
        return
    logging.info("filmend: canceled")
    filmend_mode = False
    try:
        tell_arduino(Command.FILMEND_EXIT)
    except Exception as exc:
        logging.warning("filmend: failed to notify Arduino: %s", exc)
    _show_menu_screen()

# --- End Film-end Sensor Submenu ---


def _menu_select():
    global menu_selected
    if not menu_mode:
        return
    selected_item = MENU_ITEMS[menu_selected]
    logging.info("menu: selected item %d: %s", menu_selected, selected_item)
    # Language submenu entry is handled via Command.LOCALE_ENTER from Arduino.
    # All other submenu transitions are also driven by Arduino commands.

def _remote_menu(command):
    global remote_panel, current_screen, pending_overlay
    if not menu_mode or state.scanning:
        return
    if command == Command.REMOTE_CANCEL:
        remote_panel = None
        _show_menu_screen()
        return
    if command == Command.REMOTE_ENTER:
        current_screen = "remote"
        pending_overlay = None
        display.screen(mode=monitor.PRIVATE_SCREEN)
        display.controls.reset()
        remote_panel = RemotePanel(display)
    elif remote_panel is None:
        return
    elif command == Command.REMOTE_CONFIRM:
        remote_panel.confirm()
    else:
        remote_panel.move(1 if command == Command.REMOTE_NEXT else -1)
    # Keep private pixels out of pending_overlay, the HTTP mirror and its cache.
    camera.set_overlay(remote_panel.render(_))


def _set_overlay(overlay):
    if remote_panel is not None:
        return
    if state.draining and preview_size:
        image = Image.fromarray(overlay.copy(), "RGBA") if overlay is not None else Image.new("RGBA", preview_size)
        route = "USB" if storage_location == 1 else "Ethernet"
        label = f"{route} · {state.pending_count or '…'}"
        try:
            pending = scan_transfer.ERROR.read_text().splitlines()
            if pending:
                label += f" · {Path(pending[0]).name} · " + _("screen.storage-error.title")
        except OSError:
            pass
        _draw_text_badge(image, label, "top-right")
        overlay = np.asarray(image)
    camera.set_overlay(overlay)
    display.controls.local_only = (
        current_screen in ("update", "update_confirm", "unpair_confirm") or
        (current_screen == "menu" and MENU_ITEMS[menu_selected] in (
            "menu.item.calibrate-motor", "menu.item.start-pairing",
            "menu.item.firmware-update", "menu.item.factory-reset", "menu.item.remote"))
    )
    if pairing_mode:
        display.screen(mode="Pair on the scanner")
    elif current_screen:
        display.screen(overlay, "Menu" if menu_mode else "Status", menu_page=current_screen if menu_mode else None)
    else:
        display.screen(overlay, "Scanning" if state.scanning else "Preview")


def _apply_overlay_if_ready():
    global pending_overlay, overlay_supported, overlay_retry_count, overlay_retry_timer
    if no_camera:
        return
    if (
        pending_overlay is None
        or not overlay_ready
        or not overlay_supported
        or shutting_down
        or not preview_started
    ):
        return
    try:
        _set_overlay(pending_overlay)
    except RuntimeError as exc:
        if "Overlays not supported" in str(exc):
            overlay_retry_count += 1
            if overlay_retry_count >= 10:
                overlay_supported = False
                pending_overlay = None
            else:
                if overlay_retry_timer is None or not overlay_retry_timer.is_alive():
                    overlay_retry_timer = threading.Timer(0.5, _apply_overlay_if_ready)
                    overlay_retry_timer.daemon = True
                    overlay_retry_timer.start()
            return
        else:
            raise
    pending_overlay = None
    overlay_retry_count = 0

def clear_overlay():
    global pending_overlay, current_screen
    if no_camera:
        return
    pending_overlay = None
    current_screen = None
    if overlay_ready:
        _set_overlay(None)


def _is_ethernet_up() -> bool:
    """Check if eth0 has link and is UP."""
    try:
        result = subprocess.run(
            ["ip", "link", "show", "eth0"],
            capture_output=True, text=True, timeout=2
        )
        return "state UP" in result.stdout
    except Exception as e:
        logging.warning("ethernet: failed to check eth0 status: %s", e)
        return False


def _wifi_radio_on():
    """Enable Wi-Fi at startup."""
    try:
        subprocess.run(
            ["nmcli", "radio", "wifi", "on"],
            capture_output=True, text=True, timeout=5, check=False
        )
        logging.info("wifi: radio turned on")
    except Exception as e:
        logging.warning("wifi: failed to turn radio on: %s", e)


def _show_ethernet_warning():
    """Show a warning that ethernet is not connected (required for host scanning)."""
    global current_screen, pending_overlay, overlay_ready
    logging.warning("ethernet: eth0 is not connected, cannot scan to host")
    
    lines = [
        _("ethernet.title"),
        "",
        "",
        _("ethernet.line1"),
        _("ethernet.line2"),
        "",
        _("ethernet.line3"),
        _("ethernet.line4"),
        "",
        _("ethernet.line5"),
        _("ethernet.line6"),
    ]
    button_labels = {2: _("btn.back")}
    overlay = _build_menu_overlay(lines, button_labels=button_labels)
    current_screen = "ethernet-warning"
    pending_overlay = overlay
    overlay_ready = True
    _apply_overlay_if_ready()


_LOGO_SCALE = 0.8  # Display the logo at 80% of its original size

def _get_logo_height() -> int:
    """Get the scaled height of the logo if it exists, otherwise return 0."""
    logo_path = "controller-screens/logo.png"
    if not os.path.exists(logo_path):
        return 0
    try:
        logo = Image.open(logo_path)
        return round(logo.size[1] * _LOGO_SCALE)
    except Exception:
        return 0

def _stamp_logo(base_img: Image.Image) -> Image.Image:
    """Stamp a logo onto the base image if logo.png exists in controller-screens/.

    The logo is scaled to _LOGO_SCALE and placed at the top center.
    If the logo doesn't exist, the image is returned unchanged.
    """
    logo_path = "controller-screens/logo.png"
    if not os.path.exists(logo_path):
        return base_img

    try:
        logo = Image.open(logo_path).convert("RGBA")
        new_w = round(logo.size[0] * _LOGO_SCALE)
        new_h = round(logo.size[1] * _LOGO_SCALE)
        logo = logo.resize((new_w, new_h), Image.LANCZOS)
        x = (base_img.size[0] - new_w) // 2  # Center horizontally
        y = 0  # At the very top
        base_img.paste(logo, (x, y), logo)
    except Exception as e:
        logging.warning(f"Failed to stamp logo: {e}")

    return base_img

def _draw_padlock(draw, x, y):
    # Draw the icon directly so it also works on scanners without emoji fonts.
    draw.arc((x + 2, y, x + 11, y + 10), 180, 360, fill="white", width=2)
    for dx in (2, 10):
        draw.rectangle((x + dx, y + 5, x + dx + 1, y + 7), fill="white")
    draw.rounded_rectangle((x, y + 7, x + 13, y + 16), radius=2, fill="#ffce49")
    draw.ellipse((x + 5, y + 9, x + 8, y + 12), fill="#302410")
    draw.rectangle((x + 6, y + 12, x + 7, y + 14), fill="#302410")


def _draw_lightbulb(draw, x, y):
    # The scanner font has no lightbulb glyph.
    draw.ellipse((x + 1, y, x + 13, y + 12), fill="#ffce49")
    draw.rectangle((x + 4, y + 10, x + 10, y + 12), fill="#ffce49")
    draw.line([(x + 4, y + 6), (x + 7, y + 9), (x + 10, y + 6)], fill="#805410")
    draw.line((x + 7, y + 9, x + 7, y + 12), fill="#805410")
    draw.rectangle((x + 4, y + 14, x + 10, y + 15), fill="white")
    draw.line((x + 5, y + 17, x + 9, y + 17), fill="white")


def _draw_flat_badge(image, y):
    draw = ImageDraw.Draw(image)
    try:
        font = ImageFont.truetype("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf", 16)
    except OSError:
        font = ImageFont.load_default()
    green = "#76eb90"
    draw.rounded_rectangle((12, y, 104, y + 27), radius=5, fill=(0, 0, 0, 175))
    draw.text((33, y + 13), "FFC", font=font, anchor="lm", fill=green)
    draw.line([(70, y + 13), (75, y + 18), (85, y + 8)], fill=green, width=3)


def _draw_text_badge(base_img, text: str, position: str, y_offset: int = 0, *, locked=False):
    draw = ImageDraw.Draw(base_img)
    font = None
    try:
        font = ImageFont.truetype("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf", 20)
    except OSError:
        font = ImageFont.load_default()
    if hasattr(draw, "textbbox"):
        bbox = draw.textbbox((0, 0), text, font=font)
        text_w, text_h = bbox[2] - bbox[0], bbox[3] - bbox[1]
    else:
        text_w, text_h = draw.textsize(text, font=font)
    pad = 0
    margin = 12
    if locked:
        text_w += 20
    if position == "bottom-right":
        x = max(0, preview_size[0] - text_w - margin)
    elif position == "bottom-center":
        x = max(0, (preview_size[0] - text_w) // 2)
    elif position == "top-right":
        x = max(0, preview_size[0] - text_w - margin)
    elif position == "top-left":
        x = margin
    else:
        x = margin
    if position == "top-left" or position == "top-right":
        y = y_offset  # Start at actual top, no margin
    else:
        y = max(0, preview_size[1] - text_h - margin)
    draw.rectangle(
        (x - pad, y - pad, x + text_w + pad, y + text_h + pad),
        fill=(0, 0, 0, 160),
    )
    draw.text((x, y), text, font=font, fill=(160, 160, 160, 255))
    if locked:
        _draw_padlock(draw, x + text_w - 14, y + 3)

def _render_scan_overlay():
    global pending_overlay
    if update_mode or pairing_mode:
        return
    show_shutter = not state.scanning and current_screen in {
        "insert-film",
        "no-drive-connected",
        "ready-to-scan",
        "ready-to-scan-local",
        "ready-to-scan-net",
    }
    if current_screen == "waiting-for-files-to-sync" and not state.scanning:
        return
    if preview_size is None:
        return
    if current_screen:
        base_overlay = overlay_cache.get(current_screen)
    else:
        base_overlay = None
    if base_overlay is not None:
        base_img = Image.fromarray(base_overlay.copy(), "RGBA")
    else:
        base_img = Image.new("RGBA", preview_size, (0, 0, 0, 0))
    if last_fps_label is not None and state.scanning:
        _draw_text_badge(base_img, last_fps_label, "bottom-left")
    # Draw resolution label and shutter speed in top-left, stacked vertically
    top_left_y_offset = 0
    if (
        current_screen in STATUS_SCREENS
        and current_screen != "target-dir-does-not-exist"
        and last_resolution_label
    ):
        # Calculate actual badge height for proper spacing
        try:
            font = ImageFont.truetype("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf", 20)
        except OSError:
            font = ImageFont.load_default()
        draw = ImageDraw.Draw(base_img)
        if hasattr(draw, "textbbox"):
            bbox = draw.textbbox((0, 0), last_resolution_label, font=font)
            text_h = bbox[3] - bbox[1]
        else:
            text_h = draw.textsize(last_resolution_label, font=font)[1]
        badge_height = text_h  # No padding, just text height
        _draw_text_badge(base_img, last_resolution_label, "top-left", top_left_y_offset)
        # Offset for next badge: text height + 1/4 character height spacing
        spacing = int(text_h * 0.25)  # 1/4 of character height
        top_left_y_offset = badge_height + spacing
    if last_shutter_value is not None and show_shutter:
        _draw_text_badge(base_img, _format_shutter_speed(last_shutter_value), "top-left",
                         top_left_y_offset, locked=state.locked_pot is not None)
        if state.flat_dng is not None and not state.scanning:
            _draw_flat_badge(base_img, top_left_y_offset + 25)
    if current_screen in STATUS_SCREENS and current_version_label:
        _draw_text_badge(base_img, current_version_label, "top-right")
    
    # Stamp logo before converting to numpy (hide during scanning)
    if not state.scanning:
        base_img = _stamp_logo(base_img)
    
    pending_overlay = np.array(base_img, dtype=np.uint8)
    _apply_overlay_if_ready()

def update_fps_overlay(avg_fps: float):
    global last_fps_label
    label = f"{avg_fps:.1f} fps"
    if (label == last_fps_label and display.mode == "Scanning"
            and display.overlay is not None and pending_overlay is None):
        return
    last_fps_label = label
    _render_scan_overlay()


def _format_shutter_speed(speed_us: int) -> str:
    if speed_us <= 0:
        return "0"
    denom = max(1, int(round(1_000_000 / speed_us)))
    standard = [
        30, 25, 20, 15, 13, 10, 8, 6, 5, 4, 3, 2,
        1,
        2, 3, 4, 5, 6, 8, 10, 13, 15, 20, 25, 30,
        40, 50, 60, 80, 100, 125, 160, 200, 250,
        320, 400, 500, 640, 800, 1000, 1250, 1600,
        2000, 2500, 3200, 4000, 5000, 6400, 8000,
    ]
    nearest = min(standard, key=lambda s: abs(s - denom))
    return f"1/{nearest}s"

def update_shutter_overlay(speed_us: int):
    global last_shutter_value
    last_shutter_value = speed_us
    if current_screen or state.scanning:
        _render_scan_overlay()

def cleanup_terminal():
    print("Restoring terminal settings...")
    subprocess.run(['stty', 'sane'])

def clear_tty1():
    try:
        with open("/dev/tty1", "w") as tty:
            tty.write("\033[2J\033[H")
            tty.flush()
    except Exception:
        pass

def _show_tty_warning(text: str):
    """Print a warning message to tty1 (used when camera is unavailable)."""
    try:
        with open("/dev/tty1", "w") as tty:
            tty.write("\033[2J\033[H")
            tty.write(f"\n\n  *** {text} ***\n")
            tty.flush()
        logging.info("Displayed tty1 warning: %s", text)
    except Exception as exc:
        logging.error("Failed to write tty1 warning: %s", exc)


def _enter_sleep_mode():
    global sleep_mode, preview_started, camera_running, pairing_mode, current_screen, pairing_exit_pending
    global preview_zoom, raw_preview, shutter_speed
    global remote_panel, menu_mode
    if state.scanning or logs_in_progress or _transfer_busy():
        logging.info("Sleep deferred until file transfer finishes")
        return
    if remote_panel is not None:
        remote_panel = None
        current_screen = None
        menu_mode = False
    shutter_speed = None
    state.manual_pot = None
    state.needs_setup = True
    state.reset_gate()
    state.calibration = None
    state.locked_pot = None
    state.pot_movement = 0
    state.exposure_notice_until = 0
    preview_zoom = 0
    raw_preview = None
    logging.info("Entering sleep mode")
    if pairing_mode:
        logging.info("pairing: exiting pairing screen due to sleep")
        pairing_mode = False
        current_screen = None
        pairing_exit_pending = True
    try:
        GPIO.output(UC_POWER_GPIO, GPIO.LOW)
    except Exception:
        pass
    if not no_camera and camera is not None:
        try:
            camera.stop_preview()
        except Exception:
            pass
        if camera_running:
            try:
                camera.stop()
            except Exception:
                pass
        camera_running = False
    preview_started = False
    sleep_mode = True
    display.controls.ready = False
    display.controls.reset()
    display.screen(mode="Going to sleep…")
    subprocess.run(
        ["sudo", "systemctl", "start", "filmkorn-sleep.service"],
        check=False,
    )
    display.screen(mode="Asleep")

def _exit_sleep_mode():
    global overlay_ready, overlay_supported, overlay_retry_count, overlay_retry_timer, sleep_mode, pairing_mode
    global power_warning_active, usb3_warning_active, usb_speed_warning_logged, usb_power_warning_logged
    global last_usb_power_check, last_usb_speed_check, idle_since
    logging.info("Waking up")
    display.screen(mode="Waking up…")
    display.controls.reset()
    idle_since = None
    if pairing_mode:
        logging.info("pairing: clearing pairing mode on wake")
        pairing_mode = False
    subprocess.run(
        ["sudo", "systemctl", "start", "filmkorn-wake.service"],
        check=False,
    )
    try:
        with open("/sys/class/graphics/fb0/blank", "w") as blank:
            blank.write("0")
    except Exception:
        pass
    subprocess.run(["/usr/bin/vcgencmd", "display_power", "1"], check=False)
    try:
        GPIO.output(UC_POWER_GPIO, GPIO.HIGH)
    except Exception:
        pass
    if not no_camera and camera is not None:
        if preview_started:
            try:
                camera.stop_preview()
            except Exception:
                pass
        camera_start()
        _apply_camera_controls()
        _apply_zoom()
        overlay_supported = True
        overlay_ready = True
    elif no_camera:
        display.screen(mode="No camera connected")
        _show_tty_warning("No Camera Connected")
    overlay_retry_count = 0
    overlay_retry_timer = None
    # Restore appropriate screen after wake
    if menu_mode:
        # If we were in the menu, restore the menu screen
        threading.Timer(0.5, _show_menu_screen).start()
    elif update_mode:
        threading.Timer(0.5, _show_update_selection).start()
    elif awb_mode:
        threading.Timer(0.5, _show_awb_selection).start()
    elif target_mode:
        threading.Timer(0.5, _show_target_selection).start()
    elif unpair_mode:
        threading.Timer(0.5, _show_unpair_confirmation).start()
    else:
        screen_to_show = current_screen
        if screen_to_show in {"too-much-power", "no-usb3-drive"}:
            screen_to_show = last_status_screen
        if screen_to_show or last_status_screen:
            screen_to_show = screen_to_show or last_status_screen
            threading.Timer(0.5, show_screen, args=(screen_to_show,)).start()
        else:
            threading.Timer(0.5, show_ready_to_scan).start()
    sleep_mode = False
    power_warning_active = False
    usb3_warning_active = False
    usb_speed_warning_logged = False
    usb_power_warning_logged = False
    last_usb_power_check = 0.0
    last_usb_speed_check = 0.0

def _poll_sleep_button(now: float) -> bool:
    global last_sleep_button_state, last_sleep_button_change, last_sleep_toggle
    global sleep_button_armed
    button_state = GPIO.input(26)
    if button_state != last_sleep_button_state:
        last_sleep_button_state = button_state
        last_sleep_button_change = now
    if last_sleep_button_state == 1:
        sleep_button_armed = True
        if (sleep_mode and not shutting_down and not mcu_flash_in_progress
                and display.controls.take_wake(display.context)):
            last_sleep_toggle = now
            logging.info("Wake requested from the remote")
            _exit_sleep_mode()
            return True
    if (
        sleep_button_armed
        and last_sleep_button_state == 0
        and (now - last_sleep_button_change) >= 0.05
        and (now - last_sleep_toggle) >= 1.0
    ):
        sleep_button_armed = False
        last_sleep_toggle = now
        if sleep_mode:
            logging.info("Sleep button pressed; waking up")
            _exit_sleep_mode()
        else:
            logging.info("Sleep button pressed; entering sleep mode")
            _enter_sleep_mode()
        return True
    return button_state == 0

def _reset_sleep_button_state():
    global last_sleep_button_state, last_sleep_button_change, sleep_button_armed
    try:
        last_sleep_button_state = GPIO.input(26)
    except Exception:
        last_sleep_button_state = 1
    last_sleep_button_change = time.monotonic()
    sleep_button_armed = (last_sleep_button_state == 1)

def _exposure_controls():
    if shutter_speed is None or (preview_zoom > 1 and not state.scanning):
        return {
            "AeEnable": True, "ExposureTime": 0, "AnalogueGain": 0.0,
            "FrameDurationLimits": (100, 83_333),
        }
    # The preview configuration otherwise limits long exposures to about 1/12 s.
    return {
        "AeEnable": False, "ExposureTime": shutter_speed, "AnalogueGain": 1.0,
        "FrameDurationLimits": (100, 1_000_000),
    }


def _focus_controls():
    # Only the magnified focus view uses the ISP image. Always return to
    # automatic gain estimation before drawing the RAW preview or scanning.
    focusing = preview_zoom > 1 and not state.scanning
    manual = focusing and awb_stored_idx == AWB_OFF
    metering = controls.AeMeteringModeEnum
    return {
        "AeMeteringMode": metering.Spot if focusing else metering.CentreWeighted,
        "ExposureValue": -1.0 if focusing else 0.0,
        "AwbEnable": not manual,
        "ColourGains": (1.0, 1.0) if manual else (0.0, 0.0),
        "Saturation": 0.0 if focusing else 1.0,
    }


def _apply_camera_controls():
    camera.set_controls({
        **_exposure_controls(),
        **_focus_controls(),
        "AwbMode": controls.AwbModeEnum.Auto,
        "Brightness": 0.0,
        "Sharpness": 1.0,
        "Contrast": 1.0,
    })

def _raw_size():
    return FULL_RESOLUTION if current_resolution_switch == 0 else HALF_RESOLUTION


def _select_resolution(selected):
    global current_resolution_switch, last_resolution_label
    if selected != current_resolution_switch:
        logging.info("GPIO 17 changed (0=Full-res, 1=Half-res): %s", selected)
        current_resolution_switch = selected
        last_resolution_label = "4K Raw" if selected == 0 else "2K Raw"
        _reconfigure_camera(_raw_size())


def _check_raw_config(config, expected):
    sensor = config.get("sensor") or {}
    raw = config.get("raw") or {}
    stride = raw.get("stride", 0)
    # After the scanner transform, the Technical RGB profile expects GRBG.
    if (sensor.get("output_size") != expected or sensor.get("bit_depth") != SENSOR_BIT_DEPTH
            or raw.get("size") != expected or raw.get("format") != "SGRBG12"
            or stride < 2 * expected[0] or stride % 4
            or raw.get("framesize", stride * expected[1]) < stride * expected[1]):
        raise ValueError(f"Expected {expected} unpacked GRBG12, got sensor={sensor}, raw={raw}")


def _create_camera_config(raw_size):
    for mode in camera.sensor_modes:
        if (mode.get("size") == raw_size and mode.get("bit_depth") == SENSOR_BIT_DEPTH
                and mode.get("unpacked")):
            raw_format = mode["unpacked"]
            break
    else:
        raise ValueError(f"No unpacked 12-bit sensor mode for {raw_size}")
    return camera.create_preview_configuration(
        main={"size": (preview_size), "format": "XBGR8888"},
        sensor={"output_size": raw_size, "bit_depth": SENSOR_BIT_DEPTH},
        raw={"size": raw_size, "format": raw_format},  # uncompressed for best quality
        transform=Transform(rotation=180, hflip=True, vflip=False),
        buffer_count=CAMERA_BUFFERS,
    )

def _reconfigure_camera(raw_size, *, temporary=False):
    global overlay_ready, preview_started, camera_running, preview_size, default_scaler_crop, overlay_supported, overlay_retry_count
    state.flat_capture = None
    state.flat_failed = False
    if not temporary:
        state.flat_dng = None
    if state.calibration:
        _end_calibration()
    overlay_snapshot = pending_overlay
    overlay_ready = False
    overlay_supported = True
    overlay_retry_count = 0
    try:
        if preview_started:
            camera.stop_preview()
        if camera_running:
            camera.stop()
    except Exception:
        pass
    preview_started = False
    camera_running = False
    camera.configure(_create_camera_config(raw_size))
    _check_raw_config(camera.camera_configuration(), raw_size)
    preview_size = camera.camera_configuration().get("main", {}).get("size", preview_size)
    _apply_camera_controls()
    default_scaler_crop = None
    camera_start()
    _apply_zoom()
    overlay_ready = True
    overlay_supported = True
    if overlay_snapshot is not None:
        _set_overlay(overlay_snapshot)
    if current_screen:
        show_screen(current_screen)
    elif preview_zoom > 1:
        _show_zoom_badge()
    elif preview_zoom == 1:
        _show_preview_shutter()


def _film_sensor(empty):
    _cancel_flat()
    if filmend_stored_idx == 2:  # Sensor disabled
        state.reset_gate()
        return
    if empty and not state.gate_empty:
        _discard_flat()
    state.gate_empty = empty


def showInsertFilm(arg_bytes=None):
    global ready_to_scan, last_status_screen
    _film_sensor(True)
    ready_to_scan = False
    if current_screen in SCAN_BLOCKING_SCREENS:
        last_status_screen = "insert-film"
        return
    # Leave the live preview visible while the lamp is on.
    if current_screen is not None:
        logging.info("Showing Screen: Please insert film")
        show_screen("insert-film")
    else:
        last_status_screen = "insert-film"

def showReadyToScan(arg_bytes=None):
    global ready_to_scan, last_status_screen
    _film_sensor(False)
    ready_to_scan = True
    if current_screen in SCAN_BLOCKING_SCREENS:
        return
    # Leave the live preview visible while the lamp is on.
    if current_screen is not None:
        logging.info("Showing Screen: Ready to Scan")
        show_ready_to_scan()
    else:
        if storage_location == 1 and not os.path.ismount("/mnt/usb"):
            last_status_screen = "no-drive-connected"
        elif storage_location == 1:
            last_status_screen = "ready-to-scan-local"
        elif storage_location == 0:
            last_status_screen = "ready-to-scan-net"
        else:
            last_status_screen = "ready-to-scan"

def _ready_screen_poll_loop():
    global ready_screen_polling
    ready_screen_polling = True
    try:
        while (ready_to_scan or current_screen in {"no-drive-connected", "usb-check-failed"}) and not shutting_down:
            if sleep_mode or state.scanning or _transfer_busy():
                sleep(1)
                continue
            if storage_location == 1 and not _usb_checked():
                _ensure_usb_mount()
                if not _usb_checked() and not shutting_down:
                    show_screen("no-drive-connected")
            # Check GPIO 5 for target switch state change (only if in GPIO5 mode)
            target_setting = _load_target_setting()
            if target_setting == 2:  # GPIO5 mode
                new_storage_location = GPIO.input(5)
                if new_storage_location != storage_location:
                    switch_lsyncd_config(new_storage_location)
                    sleep(1)
                    continue
            if (
                storage_location == 1
                and current_screen in {"no-drive-connected", "usb-check-failed"}
                and _usb_checked()
            ):
                switch_lsyncd_config(storage_location)
                if not shutting_down:
                    show_ready_to_scan()
            sleep(1)
    finally:
        ready_screen_polling = False

def _roll_conflict():
    return os.path.exists(os.path.join(RAW_DIRS_PATH, scan_transfer.CONFLICT))


def _check_roll_conflict():
    if _roll_conflict():
        if state.scanning:
            state.stop_scan()
        if not _menu_active() and current_screen != "roll-conflict":
            show_screen("roll-conflict")
        return True
    if not state.scanning and current_screen == "roll-conflict" and not _transfer_busy():
        show_ready_to_scan()
    return False


def _selected_route():
    value = TARGET_OPTIONS[_load_target_setting()][1]
    return GPIO.input(5) if value == 2 else value


def _pending_files():
    def failed(exc):
        raise exc

    for folder, _, files in os.walk(RAW_DIRS_PATH, onerror=failed):
        for name in files:
            if name != scan_transfer.MARKER or not scan_transfer.ROLL.fullmatch(os.path.basename(folder)):
                yield name


def _ramdisk_has_files():
    try:
        return next(_pending_files(), None) is not None
    except OSError:
        return True


def _transfer_busy():
    return state.draining or _ramdisk_has_files()


class _TransferSync(threading.Thread):
    successful = False

    def run(self):
        try:
            os.sync()
        except OSError:
            logging.exception("Final sync failed. Keeping the scan lock until the next attempt.")
        else:
            self.successful = True


def _poll_transfer():
    if state.scanning or sleep_mode or shutting_down:
        return
    count = 0
    conflict = False
    try:
        for name in _pending_files():
            if name == scan_transfer.CONFLICT:
                conflict = True
            else:
                count += 1
    except OSError:
        show_screen("storage-error")
        return
    if count or conflict:
        state.draining = True
        state._hold_scan_lock()
        state.pending_count = count
        state.flush = None
        if not _menu_active():
            show_screen(current_screen if current_screen in SCAN_BLOCKING_SCREENS else "waiting-for-files-to-sync")
        return
    if not state.draining:
        return
    state.pending_count = 0
    if state.flush is None:
        # Keep polling the controller while the kernel finishes writing.
        if current_screen == "waiting-for-files-to-sync" or current_screen in SCAN_BLOCKING_SCREENS:
            show_screen(current_screen)
        state.flush = _TransferSync(daemon=True)
        state.flush.start()
        return
    if state.flush.is_alive():
        return
    if not state.flush.successful:
        state.flush = None
        show_screen("storage-error")
        return
    with _target_lock:
        state.flush = None
        state.draining = False
        state._release_scan_lock()
        route = _selected_route()
        if not state.continue_dir and (state.recovering or route != storage_location):
            state.recovering = False
            state.target_failed = True
            threading.Thread(target=switch_lsyncd_config, args=(route,), daemon=True).start()
        elif not _menu_active() and current_screen in SCAN_BLOCKING_SCREENS:
            show_screen(current_screen)
        elif not _menu_active() and current_screen == "waiting-for-files-to-sync":
            if last_status_screen == "insert-film":
                show_screen("insert-film")
            else:
                show_ready_to_scan()


def show_ready_to_scan():
    global ready_to_scan
    # Don't show ready screen if we're in menu mode
    if menu_mode:
        return
    if storage_location == 1 and not _usb_checked():
        ready_to_scan = False
        show_screen("no-drive-connected")
        if not ready_screen_polling:
            threading.Thread(target=_ready_screen_poll_loop, daemon=True).start()
        return
    ready_to_scan = True
    if storage_location == 1:
        _ensure_usb_mount()
        screen = "ready-to-scan-local"
    elif storage_location == 0:
        screen = "ready-to-scan-net"
    else:
        screen = "ready-to-scan"
    show_screen(screen)
    if last_shutter_value is not None:
        update_shutter_overlay(last_shutter_value)
    if ready_to_scan and not ready_screen_polling:
        threading.Thread(target=_ready_screen_poll_loop, daemon=True).start()

def camera_start():
    global camera_running, preview_started, default_scaler_crop
    if no_camera or camera_running:
        return
    if not preview_started:
        camera.start_preview(Preview.DRM, x=80, y=0, width=640, height=480)
        camera.start()
        if default_scaler_crop is None:
            try:
                default_scaler_crop = camera.capture_metadata().get("ScalerCrop")
            except Exception:
                default_scaler_crop = None
        preview_started = True
        camera_running = True
        return
    camera.start()
    camera_running = True

def camera_stop():
    return

def _cancel_flat():
    if state.flat_capture is not None:
        state.flat_capture = None
        _apply_exposure()


def _discard_flat():
    _cancel_flat()
    if state.flat_dng is None:
        return
    state.flat_dng = None
    if preview_zoom == 1 and current_screen is None and not state.calibration:
        _show_preview_shutter()


def _poll_flat():
    if (not state.gate_empty or preview_zoom != 1 or current_screen or state.scanning
            or state.continue_dir or sleep_mode or state.calibration or raw_preview is None
            or state.flat_dng is not None or state.flat_failed):
        _cancel_flat()
        return
    capture = state.flat_capture
    # Snapshot completion before the status read. The callback may finish
    # encoding while we wait for I2C. A lost reply consumes the controller's
    # interruption latch, so retries cannot certify this measurement.
    completed = capture.dng if capture else None
    status = _read_transport_status(attempts=1)
    if not (status and status.armed and status.lit and status.empty_gate
            and status.mode == FILMEND_OPTIONS[filmend_stored_idx][1]
            and not status.scanning and not status.stopping):
        _cancel_flat()
        return
    if capture is None:
        trial = FlatCapture()
    elif capture.failed or time.monotonic() >= capture.meter.deadline:
        state.flat_failed = True  # Wait for a new attempt rather than cycling the shutter.
        _cancel_flat()
        return
    elif completed is not None:
        state.flat_dng = completed
        _cancel_flat()
        logging.info("Empty gate ready at %d µs, film exposure %d µs", capture.preview.shutter, shutter_speed)
        _show_preview_shutter(confirm=bool(state.exposure_notice_until))
        return
    elif capture.next_shutter is not None:
        trial = FlatCapture(capture.next_shutter, capture.meter)
    else:
        return
    camera.set_controls({**_exposure_controls(), "ExposureTime": trial.preview.shutter})
    trial.preview.after_ns = time.monotonic_ns() + (1_000_000_000 if capture is None else 0)
    state.flat_capture = trial


def _monitor_frame(request):
    if not state.scanning and not sleep_mode and not current_screen and request.config.get("use_case") != "still":
        display.capture(request)


def _preview_frame(request):
    global raw_preview
    preview = raw_preview
    if preview is None or current_screen or sleep_mode or request.config.get("use_case") == "still":
        return
    capture = state.flat_capture
    if capture is not None:
        preview = capture.preview
    check_flat = (capture is not None and capture.dng is None and not capture.failed
                  and capture.next_shutter is None)
    try:
        if preview.metering or check_flat:
            _check_raw_config(request.config, _raw_size())
        reading = preview.draw(request, show_histogram=not state.scanning,
                               adjust_wb=awb_stored_idx == AWB_ON, check_flat=check_flat)
    except Exception:
        # A preview failure must never stop the camera request loop.
        logging.exception("RAW preview unavailable")
        if capture is not None:
            capture.failed = True
        elif raw_preview is preview:
            raw_preview = None
        return
    if reading and capture is not None and capture is state.flat_capture:
        capture.observe(request, reading)


def _apply_exposure():
    global raw_preview
    if no_camera:
        raw_preview = None
        return
    camera.set_controls(_exposure_controls())
    if preview_zoom == 1 and shutter_speed is not None:
        preview = raw_preview
        if preview is None:
            raw_preview = RawPreview(shutter_speed)
        else:
            preview.shutter = shutter_speed


def _apply_zoom():
    global raw_preview
    raw_preview = None
    _apply_exposure()
    if not no_camera:
        camera.set_controls({
            **_focus_controls(),
            "ScalerCrop": _centred_crop(max(1, preview_zoom)),
        })


def _centred_crop(zoom):
    # ScalerCrop uses full sensor coordinates even when capturing at 2K.
    base = default_scaler_crop or camera.camera_properties.get("ScalerCropMaximum")
    left, top, width, height = base or (0, 0, *FULL_RESOLUTION)
    if zoom == 1:
        return left, top, width, height
    # In 2K the camera rounds each edge down to an even sensor coordinate.
    # Use even half-widths and half-heights on both sides of the centre.
    w = 4 * round(width / (4 * zoom))
    h = 4 * round(height / (4 * zoom))
    return left + (width - w) // 2, top + (height - h) // 2, w, h


# For things the Raspi tells (Ready to take next photo, give me value x).
# In most cases, we are polling the Arduino, which owns flow control (but can't be master due to Raspi limitations)
def tell_arduino(command: Command) -> bool:
    """Send a command to Arduino via I2C. Returns True if sent successfully, False otherwise."""
    # Check if arduino exists before trying to use it
    try:
        arduino_var = globals().get('arduino')
        arduino_addr = globals().get('arduino_i2c_address')
        if arduino_var is None or arduino_addr is None:
            logging.warning("tell_arduino: arduino not initialized yet, skipping command %s", command)
            return False
    except Exception:
        logging.warning("tell_arduino: arduino not initialized yet, skipping command %s", command)
        return False
    
    # Now we know arduino exists, use it
    max_retries = 5  # Set a max number of retries
    retry_delay = 0.1  # Initial delay between retries in seconds
    for attempt in range(max_retries):
        try:
            arduino_var.write_byte(arduino_addr, command.value)
            return True  # Success
        except OSError as e:
            # Depending on kernel/driver, a NACK can surface as EREMOTEIO or EIO.
            if e.errno not in (errno.EREMOTEIO, errno.EIO, errno.ETIMEDOUT):
                raise e  # unexpected
            logging.warning(
                f"Attempt {attempt + 1}: Got no I2C answer when telling the Arduino something (errno={e.errno})."
            )
            sleep(retry_delay)
            retry_delay *= 2  # exponential backoff
    logging.error("Failed to communicate with Arduino after several attempts.")
    return False

def _crc8(data) -> int:
    crc = 0
    for value in data:
        crc ^= value
        for _ in range(8):
            crc = ((crc << 1) ^ (0x07 if crc & 0x80 else 0)) & 0xFF
    return crc


class TransportStatus(NamedTuple):
    flags: int
    duty: int
    mode: int
    token: int
    sequence: int
    pot: int

    armed = property(lambda self: bool(self.flags & 1))
    scanning = property(lambda self: bool(self.flags & 2))
    lit = property(lambda self: bool(self.flags & 4))
    stopping = property(lambda self: bool(self.flags & 8))
    fault = property(lambda self: bool(self.flags & 16))
    starting = property(lambda self: bool(self.flags & 32))
    shooting = property(lambda self: bool(self.flags & 64))
    empty_gate = property(lambda self: bool(self.flags & 128))


def _read_transport_status(*, attempts=3):
    reg = Command.TRANSPORT_STATUS.value
    for _ in range(attempts):
        try:
            data = arduino.read_i2c_block_data(arduino_i2c_address, reg, 13)
            if len(data) == 13 and data[0] == reg and _crc8(data[:-1]) == data[-1]:
                return TransportStatus(*struct.unpack("<BBBIHH", bytes(data[1:-1])))
        except OSError:
            pass
    logging.error("No valid controller status")
    return None


def _transport_write(command, token, extra=b""):
    data = list(struct.pack("<I", token) + extra)
    data.append(_crc8([command.value] + data))
    try:
        arduino.write_i2c_block_data(arduino_i2c_address, command.value, data)
        return True
    except OSError as exc:
        # A failed write may have arrived. Only repeat a command for the same roll.
        logging.warning("%s write failed (%s)", command.name, exc)
        return False


def _end_transport(command, token):
    for _ in range(3):
        _transport_write(command, token)
        status = _read_transport_status()
        if status and (status.token != token or not (status.scanning or status.stopping)):
            return True
        if status and status.stopping and command == Command.SCAN_REJECTED:
            return False  # The main loop will acknowledge STOP.
    logging.error("Controller did not confirm %s", command.name)
    state.needs_setup = True
    return False


def _configure_controller():
    state.needs_setup = True
    duty = _load_motor_calib()
    mode = FILMEND_OPTIONS[filmend_stored_idx][1]
    status = _read_transport_status()
    if status and (status.scanning or status.stopping):
        # Only an explicit --continue-at may adopt a pending shot.
        if (state.continue_dir and status.shooting and status.armed and status.lit
                and not status.fault and (status.duty, status.mode) == (duty, mode)):
            state.needs_setup = False
            return
        # A restarted service must never inherit an unknown roll.
        _end_transport(Command.ABORT_SCAN, status.token)
        show_screen("transport-error")
        return
    token = secrets.randbelow(0xffffffff) + 1
    for _ in range(3):
        if not status:
            status = _read_transport_status()
            continue
        _transport_write(Command.CONFIGURE, token, bytes([duty, mode]))
        status = _read_transport_status()
        if not status or status.armed or (status.token, status.duty, status.mode) != (token, duty, mode):
            continue
        _transport_write(Command.ARM, token)
        status = _read_transport_status()
        if status and status.armed and (status.token, status.duty, status.mode) == (token, duty, mode):
            state.needs_setup = False
            if current_screen == "controller-error":
                show_ready_to_scan()
            tell_arduino(Command.TELL_INITVALUES)
            return
    logging.error("Cannot verify controller settings")
    show_screen("controller-error")


_SCAN_COMMANDS = (Command.START_SCAN.value, Command.SHOOT_RAW.value, Command.STOP_SCAN.value)


def ask_arduino() -> Optional["list[int]"]:
    global arduino, arduino_i2c_address
    # Check if arduino is initialized
    if 'arduino' not in globals() or arduino is None:
        return None
    # Keep total retry block reasonable so we don't starve the camera pipeline.
    # V4L2 dequeue timer is 1 s; blocking longer can cause "Camera frontend has timed out".
    max_retries = 6
    retry_delay = 0.01 if state.scanning else 0.07
    for attempt in range(max_retries):
        try:
            response = arduino.read_i2c_block_data(arduino_i2c_address, 0, 5)
            if (len(response) == 5 and (response[0] ^ response[4]) == 0xFF
                    and (response[0] not in _SCAN_COMMANDS or _crc8(response[:3]) == response[3])):
                return response[:4]
            logging.warning("Discarded damaged I2C reply %s", response)
        except OSError as e:
            # Depending on kernel/driver, a NACK can surface as EREMOTEIO or EIO.
            if e.errno not in (errno.EREMOTEIO, errno.EIO, errno.ETIMEDOUT):
                raise e  # unexpected
            if attempt > 0 or state.scanning:
                logging.warning(
                    f"Attempt {attempt + 1}: No I2C answer when polling Arduino. Probably busy right now (errno={e.errno})."
                )
        if attempt + 1 < max_retries:
            sleep(retry_delay)
            retry_delay *= 2
    logging.error("Failed to read from Arduino after several attempts. Attempting I2C bus recovery.")
    try:
        arduino.close()
        time.sleep(0.1)
        arduino = SMBus(1)
        logging.info("I2C bus recovery: SMBus reopened successfully")
    except Exception as exc:
        logging.error("I2C bus recovery failed: %s", exc)
    return None


# ---------------------------------------------------------------------------
# EEPROM dotfile backup helpers
# ---------------------------------------------------------------------------

def _eeprom_read_chunk(offset: int, length: int) -> bytes:
    global _eeprom_tag
    # Each new request gets a different marker, including retries at the same offset.
    _eeprom_tag = 0xE0 | ((_eeprom_tag + 1) & 0x0F)
    hi, lo, tag = offset >> 8, offset & 0xFF, _eeprom_tag
    arduino.write_i2c_block_data(arduino_i2c_address, Command.EEPROM_READ_CHECKED.value,
                                 [hi, lo, length, tag])
    for _ in range(16):
        time.sleep(0.010)
        raw = bytes(arduino.read_i2c_block_data(arduino_i2c_address, Command.EEPROM_REPLY.value, length + 4))
        if raw and raw[0] == EEPROM_BUSY:
            continue
        if len(raw) != length + 4 or raw[:3] != bytes([tag, hi, lo]):
            raise OSError("unexpected EEPROM reply")
        if _crc8(raw[:-1]) != raw[-1]:
            raise OSError("EEPROM checksum mismatch")
        return raw[3:-1]
    raise OSError("EEPROM still busy")


def _eeprom_chunk(offset: int, length: int, write: Optional[bytes] = None) -> Optional[bytes]:
    """Read one chunk, optionally writing it first and checking every byte."""
    address = [offset >> 8, offset & 0xFF]
    wipe = offset == 0 and write == b"\x00"
    operation = "wipe" if wipe else "write" if write is not None else "read"
    for attempt in range(1, EEPROM_ATTEMPTS + 1):
        try:
            if write is not None:
                if wipe:
                    arduino.write_byte(arduino_i2c_address, Command.EEPROM_WIPE.value)
                else:
                    arduino.write_i2c_block_data(arduino_i2c_address, Command.EEPROM_WRITE_CHUNK.value,
                                                 address + list(write))
                # The controller processes writes in loop() after acknowledging I2C.
                time.sleep(0.005 * length + 0.020)

            raw = _eeprom_read_chunk(offset, length)
            if write is not None and raw != write:
                raise OSError("readback mismatch")
            # Confirm a blank or wiped chip before allowing a new backup.
            if offset == 0 and raw[0] in (0x00, 0xFF) and _eeprom_read_chunk(0, length) != raw:
                raise OSError("inconsistent empty backup marker")
            return raw
        except OSError as exc:
            log = logging.error if attempt == EEPROM_ATTEMPTS else logging.warning
            log("EEPROM %s failed at offset %d (attempt %d/%d): %s",
                operation, offset, attempt, EEPROM_ATTEMPTS, exc)
            if attempt < EEPROM_ATTEMPTS:
                # A failed transfer may still have queued a write on the controller.
                time.sleep(0.150 * attempt)
    return None


def _eeprom_write_bytes(offset: int, data: bytes) -> bool:
    if arduino is None or offset < 0 or offset + len(data) > EEPROM_BACKUP_SIZE:
        return False
    for i in range(0, len(data), EEPROM_CHUNK_SIZE):
        chunk = data[i:i + EEPROM_CHUNK_SIZE]
        if _eeprom_chunk(offset + i, len(chunk), write=chunk) is None:
            return False
    return True


def _eeprom_read_bytes(offset: int, length: int) -> Optional[bytes]:
    if arduino is None or offset < 0 or length < 0 or offset + length > EEPROM_BACKUP_SIZE:
        return None
    result = bytearray()
    for i in range(0, length, EEPROM_CHUNK_SIZE):
        chunk = _eeprom_chunk(offset + i, min(EEPROM_CHUNK_SIZE, length - i))
        if chunk is None:
            return None
        result.extend(chunk)
    return bytes(result)


def _eeprom_backup_all() -> None:
    """Restore missing files before the first backup, then save local changes."""
    global _eeprom_restore_pending
    if arduino is None:
        return
    previous = None
    if _eeprom_restore_pending:
        # A board revision or menu change can trigger another backup after a failed startup read.
        previous = _eeprom_restore_all()
        if previous is None:
            logging.error("Skipping EEPROM backup because restore failed")
            return
        _eeprom_restore_pending = False

    try:
        payload = bytearray()
        file_count = 0
        for file_id, file_path in EEPROM_BACKUP_FILES:
            if not os.path.isfile(file_path):
                continue
            with open(file_path, "rb") as f:
                data = f.read()
            if file_id == EEPROM_FILE_MOTOR_CALIB and not _valid_motor_calib(data):
                continue
            length = len(data)
            if len(payload) + 3 + length > EEPROM_BACKUP_SIZE - 3:
                logging.error("EEPROM backup exceeds %d bytes", EEPROM_BACKUP_SIZE)
                return
            payload += bytes([file_id, length >> 8, length & 0xFF]) + data
            file_count += 1

        total = len(payload)
        image = bytes([EEPROM_BACKUP_MAGIC, total & 0xFF, total >> 8]) + payload
        if image == previous:
            logging.info("EEPROM backup matches all %d files", file_count)
            return

        # Until the length and all entries verify, restore must ignore this image.
        if not _eeprom_write_bytes(0, b"\x00"):
            return
        if not _eeprom_write_bytes(1, image[1:]):
            return
        if not _eeprom_write_bytes(0, image[:1]):
            return
        logging.info("EEPROM backup verified (%d bytes, %d files)", len(image), file_count)
    except Exception as exc:
        logging.error("EEPROM backup failed: %s", exc)


def _eeprom_read_image() -> Optional[tuple[bytes, dict]]:
    """Read and validate the entire backup before restoring any files."""
    header = _eeprom_read_bytes(0, 3)
    if header is None:
        return None
    if header[0] in (0x00, 0xFF):
        logging.info("EEPROM backup is empty")
        return b"", {}
    if header[0] != EEPROM_BACKUP_MAGIC:
        logging.warning("Invalid EEPROM backup marker 0x%02x", header[0])
        return None
    total = header[1] | (header[2] << 8)
    if total > EEPROM_BACKUP_SIZE - 3:
        logging.warning("Invalid EEPROM payload length %d", total)
        return None

    payload = _eeprom_read_bytes(3, total)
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


def _eeprom_restore_all() -> Optional[bytes]:
    """Return the restored image, empty bytes for a blank or wiped chip, or None on failure."""
    if arduino is None:
        return None
    try:
        result = _eeprom_read_image()
        if result is None:
            logging.warning("Retrying the complete EEPROM read")
            time.sleep(0.150)
            result = _eeprom_read_image()
            if result is None:
                return None
        image, entries = result
        restored = 0
        unpaired = os.path.exists(os.path.expanduser("~/.ssh/filmkorn_unpaired"))
        for file_id, file_path in EEPROM_BACKUP_FILES:
            if unpaired and file_path in EEPROM_PAIRING_FILES:
                continue
            if file_id == EEPROM_FILE_MOTOR_CALIB:
                # A previous release could store 255 on the card or in EEPROM.
                if os.path.isfile(file_path):
                    with open(file_path, "rb") as f:
                        valid = _valid_motor_calib(f.read())
                    if not valid:
                        os.remove(file_path)
                if not _valid_motor_calib(entries.get(file_id, b"")):
                    continue
            if file_id in entries and not os.path.isfile(file_path):
                os.makedirs(os.path.dirname(file_path), exist_ok=True)
                with open(file_path, "xb") as f:
                    f.write(entries[file_id])
                logging.info("EEPROM restore: wrote %s (%d bytes)", os.path.basename(file_path), len(entries[file_id]))
                restored += 1

        if restored:
            logging.info("EEPROM restore: restored %d file(s) from EEPROM", restored)
        else:
            logging.info("EEPROM restore: nothing to restore")
        return image
    except Exception as exc:
        logging.error("EEPROM restore failed: %s", exc)
        return None


def _eeprom_wipe() -> bool:
    """Clear the backup marker and check that the controller stored zero."""
    if not _eeprom_write_bytes(0, b"\x00"):
        return False
    logging.info("EEPROM backup: wiped")
    return True


def poll_ssh_subprocess():
    global ssh_subprocess

    if ssh_subprocess is not None and ssh_subprocess.poll():
        # Command is done; check if the command was successful
        if ssh_subprocess.returncode == 0:
            print('Remote script exited successfully.')
        else:
            print(f'Error executing remote script. Return code: {ssh_subprocess.returncode}')
            print('Output:', ssh_subprocess.stdout.read().decode())
            print('Error:', ssh_subprocess.stderr.read().decode())

        ssh_subprocess = None

def clear_pid_file(_signum=None, _frame=None):
    global shutting_down, shutdown_requested_at
    shutting_down = True
    shutdown_requested_at = time.monotonic()
    try:
        os.remove(PID_FILE_PATH)
    except FileNotFoundError:
        pass

def _force_exit():
    logging.error("Shutdown timed out; forcing exit")
    os._exit(0)

def _start_shutdown_timer(timeout_s: float = 5.0):
    global shutdown_timer
    if shutdown_timer is not None:
        return
    shutdown_timer = threading.Timer(timeout_s, _force_exit)
    shutdown_timer.daemon = True
    shutdown_timer.start()

def _resolution_suffix() -> str:
    if current_resolution_switch == 1:
        return " @2K"
    return " @4K"

def remove_empty_dirs(*, keep=None):
    for folder in Path(RAW_DIRS_PATH).iterdir():
        if folder == keep or folder.is_symlink() or not folder.is_dir():
            continue
        entries = list(folder.iterdir())
        marker = folder / scan_transfer.MARKER
        if entries == [marker] and scan_transfer.ROLL.fullmatch(folder.name):
            marker.unlink()
        elif entries:
            continue
        folder.rmdir()


# --- lsyncd config switching helpers ---
def _atomic_symlink(target: str, link_path: str) -> None:
    """Atomically replace link_path with a symlink to target."""
    tmp_path = link_path + ".tmp"
    try:
        if os.path.islink(tmp_path) or os.path.exists(tmp_path):
            os.unlink(tmp_path)
    except FileNotFoundError:
        pass
    os.symlink(target, tmp_path)
    os.replace(tmp_path, link_path)

def _get_mount_device(mount_point: str) -> Optional[str]:
    try:
        with open("/proc/mounts", "r") as file:
            for line in file:
                parts = line.split()
                if len(parts) >= 2 and parts[1] == mount_point:
                    return parts[0]
    except Exception:
        return None
    return None

def _get_block_device_name(device_path: str) -> Optional[str]:
    if not device_path.startswith("/dev/"):
        return None
    name = os.path.basename(device_path)
    if name.startswith("nvme") or name.startswith("mmcblk"):
        return re.sub(r"p\d+$", "", name)
    return re.sub(r"\d+$", "", name)

def _find_usb_speed(block_device: str) -> Optional[float]:
    sys_path = os.path.realpath(os.path.join("/sys/class/block", block_device))
    current = sys_path
    while True:
        speed_path = os.path.join(current, "speed")
        if os.path.isfile(speed_path):
            try:
                with open(speed_path, "r") as file:
                    return float(file.read().strip())
            except Exception:
                return None
        parent = os.path.dirname(current)
        if parent == current:
            break
        current = parent
    return None

def _dmesg_power_warning() -> Optional[str]:
    args = ["dmesg"]
    if dmesg_since:
        args.extend(["--since", dmesg_since])
    result = subprocess.run(
        args,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        text=True,
    )
    if result.returncode != 0:
        return None
    for line in result.stdout.splitlines():
        lower = line.lower()
        if "over-current" in lower:
            return line.strip()
        if "undervoltage" in lower or "under-voltage" in lower:
            return line.strip()
        if "insufficient power" in lower:
            return line.strip()
    return None

def _check_usb_power_warning() -> None:
    global last_usb_power_check, usb_power_warning_logged, power_warning_active
    now = time.monotonic()
    if now - last_usb_power_check < USB_POWER_CHECK_INTERVAL_S:
        return
    last_usb_power_check = now
    warning_line = _dmesg_power_warning()
    if not usb_power_warning_logged and warning_line:
        logging.warning("Detected USB power warning in dmesg: %s", warning_line)
        usb_power_warning_logged = True
        power_warning_active = True
    if power_warning_active and not sleep_mode:
        if state.scanning:
            state.stop_scan()
        if current_screen != "too-much-power":
            show_screen("too-much-power")

def _check_usb3_speed_warning() -> None:
    global last_usb_speed_check, usb_speed_warning_logged, usb3_warning_active
    now = time.monotonic()
    if now - last_usb_speed_check < USB3_CHECK_INTERVAL_S:
        return
    last_usb_speed_check = now
    if not os.path.ismount("/mnt/usb"):
        return
    mount_device = _get_mount_device("/mnt/usb")
    if not mount_device:
        return
    block_device = _get_block_device_name(mount_device)
    if not block_device:
        return
    speed = _find_usb_speed(block_device)
    if speed is None:
        return
    if speed >= 1000.0:
        usb_speed_warning_logged = False
        if usb3_warning_active:
            usb3_warning_active = False
            if current_screen == "no-usb3-drive":
                if last_status_screen:
                    show_screen(last_status_screen)
                else:
                    show_ready_to_scan()
        return
    if not usb_speed_warning_logged:
        logging.warning(
            "USB drive at /mnt/usb is running at %.0fMbit/s (USB3 is 5000M).",
            speed,
        )
        usb_speed_warning_logged = True
    usb3_warning_active = True
    if not sleep_mode and not power_warning_active:
        show_screen("no-usb3-drive")

def _read_user_and_host() -> Optional[str]:
    try:
        with open(".user_and_host", "r") as file:
            return file.read().strip()
    except Exception:
        return None

def _read_scan_destination() -> Optional[str]:
    try:
        with open(".scan_destination", "r") as file:
            return file.read().strip()
    except Exception:
        return None

def _read_host_path() -> Optional[str]:
    try:
        with open(".host_path", "r") as file:
            return file.read().strip()
    except Exception:
        return None

def _compute_hex_hash() -> str:
    """Compute SHA256 hash of the MCU HEX file."""
    import hashlib
    sha256 = hashlib.sha256()
    with open(MCU_HEX_PATH, "rb") as f:
        for chunk in iter(lambda: f.read(8192), b""):
            sha256.update(chunk)
    return sha256.hexdigest()

def _get_stored_hex_hash() -> str:
    """Get the stored hash of the last verified/flashed HEX file."""
    if not MCU_HEX_HASH_CACHE_ENABLED:
        return ""
    if os.path.isfile(MCU_HEX_HASH_FILE):
        try:
            with open(MCU_HEX_HASH_FILE, "r") as f:
                return f.read().strip()
        except Exception:
            pass
    return ""

def _save_hex_hash(hex_hash: str):
    """Save the hash of the current HEX file."""
    if not MCU_HEX_HASH_CACHE_ENABLED:
        return
    try:
        with open(MCU_HEX_HASH_FILE, "w") as f:
            f.write(hex_hash)
    except Exception as e:
        logging.warning("mcu: failed to save hex hash: %s", e)

def _verify_mcu_firmware() -> bool:
    global mcu_flash_checked, mcu_flash_error
    if mcu_flash_checked:
        return False
    mcu_flash_checked = True
    
    if not os.path.isfile(MCU_HEX_PATH):
        mcu_flash_error = f"missing hex: {MCU_HEX_PATH}"
        logging.error("mcu: %s", mcu_flash_error)
        return False
    
    # Check if HEX file has changed since last verification
    current_hash = _compute_hex_hash()
    stored_hash = _get_stored_hex_hash()
    if current_hash == stored_hash:
        logging.info("mcu: hex file unchanged (hash match), skipping avrdude verify")
        return False
    
    logging.info("mcu: hex file changed, starting firmware verify")
    if not os.path.isfile(MCU_AVRDUDE_CONF):
        mcu_flash_error = f"missing avrdude config: {MCU_AVRDUDE_CONF}"
        logging.error("mcu: %s", mcu_flash_error)
        return False
    if not os.path.isfile(MCU_AVRDUDE):
        mcu_flash_error = f"missing avrdude: {MCU_AVRDUDE}"
        logging.error("mcu: %s", mcu_flash_error)
        return False
    result = subprocess.run(
        [
            MCU_AVRDUDE,
            "-C",
            MCU_AVRDUDE_CONF,
            "-p",
            "atmega328p",
            "-c",
            "raspberry_pi_gpio",
            "-P",
            "gpiochip0",
            "-U",
            f"flash:v:{MCU_HEX_PATH}:i",
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    if result.returncode == 0:
        logging.info("mcu: firmware already matches expected hex")
        _save_hex_hash(current_hash)  # Save hash on successful verify
        sleep(2)  # avrdude resets the controller even on a successful verify.
        return False
    else:
        logging.warning("mcu: firmware mismatch detected (code=%s)", result.returncode)
        if result.stderr:
            logging.info("mcu: verify stderr: %s", result.stderr.strip())
        return True

def _run_mcu_flash_if_needed():
    global mcu_flash_in_progress, mcu_flash_error
    if mcu_flash_in_progress:
        return
    if not os.path.isfile(MCU_FLASH_SCRIPT):
        mcu_flash_error = f"missing flash script: {MCU_FLASH_SCRIPT}"
        logging.error("mcu: %s", mcu_flash_error)
        return
    mcu_flash_in_progress = True
    logging.info("mcu: flashing start")
    show_screen("updating-ino")
    result = subprocess.run(
        ["bash", MCU_FLASH_SCRIPT],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    if result.stdout:
        logging.info("mcu: flash stdout: %s", result.stdout.strip())
    if result.stderr:
        logging.info("mcu: flash stderr: %s", result.stderr.strip())
    if result.returncode == 0:
        logging.info("mcu: flashing completed")
        # Save hash after successful flash
        try:
            _save_hex_hash(_compute_hex_hash())
        except Exception as e:
            logging.warning("mcu: failed to save hex hash after flash: %s", e)
    else:
        logging.error("mcu: flashing failed (code=%s)", result.returncode)
    mcu_flash_in_progress = False
    if last_status_screen:
        show_screen(last_status_screen)
    else:
        show_ready_to_scan()

def _usb_checked():
    if not os.path.ismount("/mnt/usb"):
        return False
    try:
        usb_volume("/mnt/usb")
        return True
    except OSError:
        return False


def _ensure_usb_mount() -> bool:
    if _usb_checked():
        return True
    if sleep_mode:
        return False
    disk = None
    for _ in range(10):
        disk = _find_usb_disk_name()
        if disk:
            break
        sleep(0.2)
    if not disk or not disk.strip():
        logging.info("USB mount: no removable/USB disk found")
        return False
    disk = disk.strip()
    if not disk.startswith(("sd", "mmcblk", "nvme")):
        logging.info("USB mount: unsupported disk name '%s'", disk)
        return False
    try:
        if Path("/run/filmkorn-usb.failed").read_text().strip() == disk:
            return False
    except FileNotFoundError:
        pass
    logging.info("USB mount: attempting %s", disk)
    result = subprocess.run(
        ["sudo", "/usr/local/sbin/mount-largest-usb.sh", disk],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        check=False,
    )
    if result.returncode != 0:
        logging.info(
            "USB mount script returned %s stdout=%s stderr=%s",
            result.returncode,
            result.stdout.strip(),
            result.stderr.strip(),
        )
    return _usb_checked()

def _is_paired() -> bool:
    """True iff both .user_and_host and .host_path exist in the raspi dir."""
    raspi_dir = os.path.dirname(os.path.abspath(__file__))
    uah = os.path.join(raspi_dir, ".user_and_host")
    hp = os.path.join(raspi_dir, ".host_path")
    return os.path.isfile(uah) and os.path.isfile(hp)


def _find_usb_disk_name() -> Optional[str]:
    result = subprocess.run(
        ["lsblk", "-nr", "-o", "NAME,TYPE,RM,TRAN"],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        check=False,
    )
    if result.returncode != 0:
        logging.info("lsblk failed: %s", result.stderr.strip())
        return None
    for line in result.stdout.splitlines():
        parts = line.split()
        if len(parts) < 4:
            continue
        name, dev_type, rm, tran = parts[:4]
        if dev_type == "disk" and (rm == "1" or tran == "usb"):
            return name
    return None

def _probe_remote_path(user_and_host: str, scan_destination: str):
    directory = shlex.quote(scan_destination)
    remote_cmd = f'probe=$(mktemp {directory}/.filmkorn.XXXXXXXX) && rm -f "$probe"'
    return subprocess.run(
        [
            "ssh", "-i", "/home/pi/.ssh/id_filmkorn-scanner_ed25519",
            "-o", "BatchMode=yes", "-o", "ConnectTimeout=5",
            *manage.active_ssh_options(), user_and_host, remote_cmd,
        ],
        capture_output=True, text=True,
    )


def switch_lsyncd_config(storage_location_param: int) -> None:
    with _target_lock:
        if state.scanning or _transfer_busy():
            logging.info("Keeping the current target until the last frame transfers")
            return
        _switch_lsyncd_config(storage_location_param)


def _switch_lsyncd_config(storage_location_param: int) -> None:
    """
    Switch lsyncd config via the lsyncd.active.conf symlink and restart lsyncd.

      - 1 => HDD / local USB (exFAT) target
      - 0 => Net / remote target
    """
    global target_mode, target_validation_error, target_validation_failures, menu_mode, storage_location, idle_since
    global current_screen, pending_overlay, overlay_ready, preview_started
    global ethernet_sync_ready
    ethernet_sync_ready = False
    if globals().get("state"):
        state.target_failed = True
    # Use parameter value, but update global when we change it (e.g., GPIO5 mode)
    storage_location = storage_location_param
    target_conf = LSYNCD_CONF_LOCAL if storage_location == 1 else LSYNCD_CONF_NET
    try:
        if target_conf == LSYNCD_CONF_LOCAL and not _usb_checked():
            if current_screen != "no-drive-connected":
                show_screen("no-drive-connected")
            while not _usb_checked() and not shutting_down:
                if _load_target_setting() == 2 and GPIO.input(5) == 0:
                    switch_lsyncd_config(0)
                    return
                now = time.monotonic()
                _poll_sleep_button(now)
                if not sleep_mode and idle_since is not None and (now - idle_since) >= 900.0:
                    _enter_sleep_mode()
                    idle_since = None
                sleep(1)
            if shutting_down:
                logging.info("lsyncd: aborting config switch due to shutdown")
                return
            # USB is now mounted, show ready screen (only if not in menu mode)
            if storage_location == 1 and not menu_mode:
                show_screen("ready-to-scan-local")
        if target_conf == LSYNCD_CONF_LOCAL:
            sync_usb_resources(_is_paired(), force=True)
        if target_conf == LSYNCD_CONF_NET:
            user_and_host = _read_user_and_host()
            host = user_and_host.split("@", 1)[-1] if user_and_host else None
            scan_destination = _read_scan_destination()
            if host:
                logging.info(
                    "lsyncd: checking host=%s user_and_host=%s scan_destination=%s",
                    host,
                    user_and_host,
                    scan_destination,
                )
                # Check if we're in preference mode (not GPIO5 mode)
                target_setting = _load_target_setting()
                is_preference_mode = (target_setting != 2)  # 2 = GPIO5 mode

                # Run validation tests (same as menu)
                failures = _validate_host_target()

                if failures:
                    # Host validation failed
                    if is_preference_mode:
                        # Preference mode: enter target menu and show error
                        logging.warning("lsyncd: host validation failed in preference mode, entering target menu")
                        target_validation_error = True
                        target_validation_failures = failures
                        target_mode = True
                        menu_mode = True  # We're entering menu mode
                        # Tell Arduino to enter target mode (it will handle entering menu mode if needed)
                        # This must complete before showing the menu, otherwise buttons won't work
                        # Note: arduino might not be initialized yet if called during startup
                        # In that case, we'll set a flag and enter menu mode after arduino is ready
                        global pending_menu_entry
                        pending_menu_entry = True  # Flag to enter menu after arduino is ready
                        if tell_arduino(Command.TARGET_REENTER):
                            pending_menu_entry = False  # Success, clear flag
                            logging.info("lsyncd: sent TARGET_REENTER to Arduino, menu should be active now")
                        else:
                            logging.info("lsyncd: arduino not ready yet, will enter menu after initialization")
                        _show_target_validation_error()
                        return  # Don't proceed with lsyncd config
                    else:
                        logging.warning("lsyncd: host validation failed in GPIO5 mode")
                        error_lines = [
                            _("gpio5.error.title"),
                            "",
                            _("gpio5.error.line1"),
                            _("gpio5.error.line2"),
                            _("gpio5.error.line3"),
                            "",
                            _("gpio5.error.line4"),
                            _("gpio5.error.line5"),
                        ]
                        button_labels = {}  # No buttons, user must flip switch
                        overlay = _build_menu_overlay(error_lines, button_labels=button_labels)
                        current_screen = "gpio5_host_error"
                        pending_overlay = overlay
                        if not preview_started:
                            try:
                                camera_start()
                            except Exception as exc:
                                logging.error("GPIO5 host error: failed to start preview: %s", exc)
                        overlay_ready = True
                        _apply_overlay_if_ready()
                        # Wait for GPIO5 to change or shutdown
                        while not shutting_down:
                            new_storage_location = GPIO.input(5)
                            if new_storage_location != storage_location:
                                logging.info("lsyncd: GPIO5 changed from %d to %d, retrying", storage_location, new_storage_location)
                                switch_lsyncd_config(new_storage_location)
                                return
                            sleep(1)
                        return  # Don't proceed with lsyncd config

                logging.info("lsyncd: host validation passed, proceeding with config")
            else:
                logging.info("lsyncd: no host paired")
                return
        _atomic_symlink(target_conf, LSYNCD_ACTIVE_CONF)
        logging.info(f"lsyncd: set active config -> {target_conf}")
        # Requires sudoers rule for pi to restart lsyncd without password.
        subprocess.run(["sudo", "systemctl", "restart", "filmkorn-lsyncd.service"], check=True)
        if globals().get("state"):
            state.target_failed = False
        ethernet_sync_ready = target_conf == LSYNCD_CONF_NET
        if ethernet_sync_ready:
            sync_host_resources(user_and_host, scan_destination)
        # Show the appropriate ready screen after config switch completes (only if not in menu mode)
        if not shutting_down and not menu_mode:
            if storage_location == 1:
                show_screen("ready-to-scan-local")
            elif storage_location == 0:
                show_screen("ready-to-scan-net")
    except Exception as e:
        logging.exception(f"lsyncd: failed to switch config to {target_conf}: {e}")

def get_available_disk_space():
    # Ensure RAW output directory exists
    try:
        os.makedirs(RAW_DIRS_PATH, exist_ok=True)
    except Exception as e:
        print(f"WARNING: could not create RAW_DIRS_PATH '{RAW_DIRS_PATH}': {e}")

    try:
        info = os.statvfs(RAW_DIRS_PATH)
    except FileNotFoundError:
        # Fallback to root filesystem so the service keeps running
        info = os.statvfs("/")

    return info.f_bavail * info.f_frsize

class DiskWait:
    def __init__(self, now):
        self.started = now
        self.next_check = now + 0.5


def check_available_disk_space():
    """Hold READY while the RAM disk drains. Keep polling STOP in the main loop."""
    now = time.monotonic()
    wait = state.disk_wait
    if wait and now < wait.next_check:
        return False
    try:
        info = os.statvfs(RAW_DIRS_PATH)
        available = info.f_bavail * info.f_frsize
        capacity = info.f_blocks * info.f_frsize
    except OSError:
        logging.exception("Cannot check space for the next frame")
        available = capacity = 0

    low = min(DISK_SPACE_WAIT_THRESHOLD, max(DISK_SPACE_ABORT_THRESHOLD, capacity // 2))
    high = min(DISK_SPACE_WAIT_THRESHOLD * 2, capacity * 3 // 4)
    if available < DISK_SPACE_ABORT_THRESHOLD:
        logging.error("Storage stalled with %d bytes free", available)
        state.stop_scan()
        show_screen("storage-error")
        return False
    if available >= (high if wait else low):
        if wait:
            state.last_progress = now
            state.disk_wait = None
            clear_overlay()
        return True
    if not wait:
        state.disk_wait = DiskWait(now)
        show_screen("waiting-for-files-to-sync")
        return False
    wait.next_check = now + 0.5
    return False


def _recover_transfer():
    global storage_location, ethernet_sync_ready
    state.draining = state.recovering = True
    state._hold_scan_lock()
    active = os.path.realpath(LSYNCD_ACTIVE_CONF)
    if active not in (LSYNCD_CONF_LOCAL, LSYNCD_CONF_NET):
        logging.error("Cannot identify the target for pending frames")
        show_screen("storage-error")
        state.target_failed = True
        return
    storage_location = int(active == LSYNCD_CONF_LOCAL)
    # Resume validates the original destination again before exposing a frame.
    ethernet_sync_ready = active == LSYNCD_CONF_NET
    try:
        subprocess.run(["sudo", "systemctl", "restart", "filmkorn-lsyncd.service"],
                       timeout=10, check=True)
    except (OSError, subprocess.SubprocessError):
        state.target_failed = True
        logging.exception("Could not restart file transfer")


# Camera Features
def set_init_values(arg_bytes):
    if _load_board_rev() is None or (display.controls.enabled and not display.controls.ready):
        logging.info("board_rev: requesting revision and remote support")
        tell_arduino(Command.TELL_BOARD_REV)

    if state.scanning:
        return
    _film_sensor(arg_bytes[2] == 0)
    # A pot sample may already have restored the lock before this reply.
    if state.locked_pot is None and not set_exposure(arg_bytes):
        return
    if preview_zoom:
        return

    if current_screen in SCAN_BLOCKING_SCREENS:
        logging.info("Skipping initial screen (current blocking screen: %s)", current_screen)
    elif arg_bytes[2] == 0:
        logging.info("Starting with Screen \"Insert Film\"")
        show_screen("insert-film")
    else:
        logging.info("Starting with Screen \"Ready to scan\"")
        show_ready_to_scan()

def _show_zoom_badge():
    _show_preview_badge(f"{preview_zoom}x Zoom")


def _show_preview_shutter(*, confirm=False):
    locked = state.locked_pot is not None
    if shutter_speed is not None and not state.scanning:
        hint = _("exposure.manual") if locked and confirm else ""
        _show_preview_badge(_format_shutter_speed(shutter_speed), locked=locked, hint=hint)
    else:
        clear_overlay()


def _show_preview_badge(text, *, locked=False, hint=""):
    global current_screen, pending_overlay
    current_screen = None
    image = Image.new("RGBA", preview_size)
    draw = ImageDraw.Draw(image)
    try:
        font = ImageFont.truetype("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf", 16)
    except OSError:
        font = ImageFont.load_default()
    label_width = round(draw.textlength(text, font=font))
    content_width = label_width + (20 if locked else 0)
    if hint:
        hint_offset = content_width + 16
        before, bulb, after = hint.partition("💡")
        bulb_width = 15 if bulb else 0
        before_width = round(draw.textlength(before, font=font))
        content_width = hint_offset + before_width + bulb_width + round(draw.textlength(after, font=font))
    width = max(92, content_width + 20)
    draw.rounded_rectangle((12, 12, 12 + width, 39), radius=5, fill=(0, 0, 0, 175))
    x = 12 + (width - content_width) // 2
    draw.text((x, 25), text, font=font, anchor="lm", fill="white")
    if locked:
        _draw_padlock(draw, x + label_width + 6, 17)
    if hint:
        hint_x = x + hint_offset
        draw.text((hint_x, 25), before, font=font, anchor="lm", fill="white")
        if bulb:
            _draw_lightbulb(draw, hint_x + before_width, 16)
            draw.text((hint_x + before_width + bulb_width, 25), after, font=font, anchor="lm", fill="white")
    if state.flat_dng is not None and preview_zoom == 1 and not state.calibration:
        _draw_flat_badge(image, 43)
    pending_overlay = np.array(image)
    _apply_overlay_if_ready()


def _show_preview(zoom):
    global preview_zoom
    state.exposure_notice_until = 0
    camera_start()
    preview_zoom = zoom
    if zoom == 1 and shutter_speed is None:
        tell_arduino(Command.TELL_INITVALUES)
    _apply_zoom()
    if zoom > 1 and not no_camera:
        _show_zoom_badge()
    elif not state.scanning:
        _show_preview_shutter()
    else:
        clear_overlay()
    logging.info("Preview zoom %d:1", zoom)


def set_lamp_on(arg_bytes=None):
    _show_preview(1)


def set_lamp_off(arg_bytes=None):
    global preview_zoom
    state.exposure_notice_until = 0
    preview_zoom = 0
    _apply_zoom()
    if last_status_screen in ("ready-to-scan", "ready-to-scan-local", "ready-to-scan-net"):
        show_ready_to_scan()
    elif last_status_screen:
        show_screen(last_status_screen)
    elif ready_to_scan:
        show_ready_to_scan()
    elif current_screen is None:
        clear_overlay()
    logging.info("Lamp turned off while keeping preview active")


def _encode_scan_dng(request, expected=None):
    expected = expected or _raw_size()
    _check_raw_config(request.config, expected)
    # Finish the header before lsyncd sees the file. Keep PiDNG's packed strip.
    with io.BytesIO() as frame:
        request.save_dng(frame, name="raw")
        size = frame.seek(0, os.SEEK_END)
        frame.seek(0)
        shape, _, offsets = dng.inspect(frame.read(4096), size)
        if shape != expected:
            raise ValueError(f"Expected {expected} DNG, got {shape}")
        for tag, payload in dng.EDITS.items():
            frame.seek(offsets[tag])
            frame.write(payload)
        return frame.getvalue()


def _write_dng(path, data):
    directory, name = os.path.split(path)
    directory = directory or "."
    if not hasattr(os, "O_TMPFILE"):
        # macOS development builds lack Linux's unnamed files.
        with tempfile.NamedTemporaryFile(dir=directory, suffix=".part") as output:
            output.write(data)
            output.flush()
            os.link(output.name, path)
        return

    # The Pi's tmpfs discards an unnamed file if the writer dies. Only the
    # final link is visible to lsyncd, and it cannot overwrite another frame.
    folder = os.open(directory, os.O_DIRECTORY | os.O_RDONLY)
    try:
        fd = os.open(".", os.O_TMPFILE | os.O_WRONLY, 0o666, dir_fd=folder)
        try:
            with open(fd, "wb", closefd=False) as output:
                output.write(data)
            os.link(f"/proc/self/fd/{fd}", name, dst_dir_fd=folder, follow_symlinks=True)
        finally:
            os.close(fd)
    finally:
        os.close(folder)


def save_scan_dng(request, path):
    _write_dng(path, _encode_scan_dng(request))


def _auto_jpeg():
    # Keep the ISP output separate from the RAW preview and its histogram.
    preview = camera.camera_configuration()
    still = camera.create_still_configuration(
        main={"size": (2028, 1520), "format": "BGR888"},
        raw=None, sensor={"output_size": FULL_RESOLUTION, "bit_depth": SENSOR_BIT_DEPTH},
        transform=preview["transform"], buffer_count=3,
        controls={"AeEnable": True, "AwbEnable": True, "AwbMode": controls.AwbModeEnum.Auto,
                  "AeMeteringMode": controls.AeMeteringModeEnum.CentreWeighted,
                  "ExposureValue": 0.0, "Saturation": 1.0, "FrameDurationLimits": (100, 250_000)})
    previous = None
    stable = 0
    try:
        camera.switch_mode(still)
        for i in range(20):
            request = camera.capture_request()
            try:
                meta = request.get_metadata()
                exposure = meta["ExposureTime"] * meta["AnalogueGain"] * meta.get("DigitalGain", 1)
                sample = (exposure, *meta["ColourGains"])
                if previous and all(math.isclose(a, b, rel_tol=.03) for a, b in zip(previous, sample)):
                    stable += 1
                else:
                    stable = 0
                previous = sample
                if (i >= 7 and stable >= 3) or i == 19:
                    logging.info("Auto JPEG after %d frames at %d µs, gain %.2f, white balance %s",
                                 i + 1, meta["ExposureTime"], meta["AnalogueGain"], meta["ColourGains"])
                    image = request.make_image("main")
                    break
            finally:
                request.release()
    finally:
        camera.switch_mode(preview)
        _apply_camera_controls()
        _apply_zoom()
    with io.BytesIO() as output:
        image.save(output, "JPEG", quality=95, subsampling=0)
        return output.getvalue()


def _download_frame(kind):
    global preview_zoom
    _cancel_flat()
    if kind == "jpg":
        return _auto_jpeg()
    # Focus zoom uses automatic exposure. Capture the full DNG at the scan shutter.
    original_zoom = preview_zoom
    original_size = camera.camera_configuration()["raw"]["size"]
    size = HALF_RESOLUTION if kind == "2k" else FULL_RESOLUTION
    try:
        preview_zoom = 1
        if size != original_size:
            _reconfigure_camera(size, temporary=True)
        elif original_zoom != 1:
            _apply_zoom()
        after_ns = time.monotonic_ns()
        deadline = time.monotonic() + 4.5
        for index in range(12):
            request = _capture_before(deadline)
            try:
                meta = request.get_metadata()
                if (request.config["raw"]["size"] != size
                        or settled_exposure(meta, size, shutter_speed, after_ns,
                                            queued=index < CAMERA_BUFFERS) is None):
                    continue
                return _encode_scan_dng(request, size)
            finally:
                request.release()
        raise RuntimeError(f"No settled download at {shutter_speed} µs, last metadata {meta}")
    finally:
        preview_zoom = original_zoom
        if size != original_size:
            _reconfigure_camera(original_size, temporary=True)
        elif original_zoom != 1:
            _apply_zoom()


def _poll_download(idle):
    job = display.controls.pending_frame(display.context)
    if job is None:
        return
    data = None
    try:
        if (idle and preview_zoom and not current_screen and not sleep_mode and not shutting_down
                and camera_running and shutter_speed and not state.scanning and not state.calibration):
            data = _download_frame(job.kind)
    except Exception:
        logging.exception("Could not capture a preview frame")
    finally:
        display.controls.finish_frame(job, data)


def _release_late_request(job):
    try:
        job.get_result().release()
    except Exception:
        logging.exception("Camera request failed after timeout")


def _capture_before(deadline):
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise TimeoutError("Camera deadline expired")
    job = camera.capture_request(wait=False)
    try:
        request = job.get_result(timeout=remaining)
    except TimeoutError:
        # The camera may still complete the queued job. Return its buffer once.
        threading.Thread(target=_release_late_request, args=(job,), daemon=True).start()
        raise
    if time.monotonic() >= deadline:
        request.release()
        raise TimeoutError("Late camera request")
    return request


def _capture_settled(stop_ns):
    deadline = time.monotonic() + 4.5
    # Picamera2 uses SensorTimestamp minus ExposureTime for the first row.
    # A queued image can arrive late enough to pass a wall-clock delay.
    cutoff_ns = stop_ns + FILM_SETTLE_NS
    minimum = 1 if current_resolution_switch == 0 else 0
    if state.warmup_needed:
        minimum = 5
    for _ in range(minimum):
        _capture_before(deadline).release()

    # Stop on persistent camera or clock errors instead of advancing with a suspect frame.
    for _ in range(12):
        candidate = _capture_before(deadline)
        accepted = False
        try:
            meta = candidate.get_metadata()
            exposure = settled_exposure(meta, _raw_size(), shutter_speed, cutoff_ns)
            if exposure is not None and state.scan_exposure in (None, exposure):
                state.scan_exposure = exposure
                state.warmup_needed = False
                accepted = True
                return candidate
        finally:
            if not accepted:
                candidate.release()
    raise RuntimeError(f"No settled exposure at {shutter_speed} µs "
                       f"(roll={state.scan_exposure}, cutoff={cutoff_ns}, last metadata {meta})")


def shoot_raw(arg_bytes):
    sequence = int.from_bytes(arg_bytes[:2], "little")
    if not state.scanning:
        status = _read_transport_status()
        if not status or not status.shooting or sequence != status.sequence:
            return
        if (not state.continue_dir or shutting_down or power_warning_active
                or not state._prepare_roll_camera()):
            _end_transport(Command.ABORT_SCAN, status.token)
            return
        with _target_lock:
            state.token = status.token
            if not state._claim_storage(Command.ABORT_SCAN):
                state.continue_dir = False
                return
            state.scanning = True
            state.last_progress = time.monotonic()
            state.frame_sequence = sequence
            state.set_raws_path()
            if not state.scanning:
                return
    if sequence != state.frame_sequence:
        if sequence == ((state.frame_sequence - 1) & 0xffff):
            logging.debug("Repeated SHOOT %d, frame %d already saved", sequence, state.raw_count - 1)
            say_ready()
        else:
            logging.warning("Ignoring shot %d, expected %d", sequence, state.frame_sequence)
        return
    global _last_shoot_raw_end_time
    if no_camera or shutter_speed is None or shutting_down or power_warning_active:
        state.stop_scan()
        return
    stop_ns = time.monotonic_ns()
    request = None
    try:
        if state.continue_dir and not preview_zoom:
            set_lamp_on()
        if state.raws_path is None or not os.path.isdir(os.path.dirname(state.raws_path)):
            raise OSError("RAWs path inaccessible")
        camera_start()
        camera.set_controls(_exposure_controls())
        request = _capture_settled(stop_ns)
        status = _read_transport_status()
        if (not status or not status.armed or not status.lit or status.fault
                or status.token != state.token or status.sequence != sequence
                or not (status.shooting or status.stopping)):
            logging.error("Cannot confirm illumination for frame %d", state.raw_count)
            state.stop_scan()
            show_screen("transport-error")
            return
        save_scan_dng(request, state.raws_path.format(state.raw_count))
        display.capture(request)
    except Exception:
        logging.exception("Could not capture or save frame %d", state.raw_count)
        state.stop_scan()
        show_screen("dng-error")
        return
    finally:
        if request is not None:
            request.release()
    state.raw_count += 1
    state.last_progress = time.monotonic()
    display.advances += 1
    state.frame_sequence = (state.frame_sequence + 1) & 0xffff
    now = time.time()
    if _last_shoot_raw_end_time is not None:
        elapsed_time = now - _last_shoot_raw_end_time
        fps = 1 / elapsed_time if elapsed_time > 0 else 0.0
        if state.fps_history is not None:
            state.fps_history.append(fps)
            avg_fps = sum(state.fps_history) / len(state.fps_history)
            avg_count = len(state.fps_history)
        else:
            state.fps_sum += fps
            state.fps_count += 1
            avg_fps = state.fps_sum / state.fps_count
            avg_count = state.fps_count
        logging.info(
            "One raw with shutter speed %s taken in %.2fs, avg %.1ffps (count %d)",
            _format_shutter_speed(shutter_speed),
            elapsed_time,
            avg_fps,
            avg_count,
        )
        update_fps_overlay(avg_fps)
    else:
        logging.info(
            "One raw with shutter speed %s taken (first frame, fps not yet measured)",
            _format_shutter_speed(shutter_speed),
        )
    _last_shoot_raw_end_time = now
    if status.stopping:
        state.stop_scan(arg_bytes)
    else:
        say_ready()

def _trial_exposure(shutter):
    global raw_preview
    # Keep the committed shutter separate. Only the preview sees trial values.
    camera.set_controls({**_exposure_controls(), "ExposureTime": shutter})
    raw_preview = RawPreview(shutter, metering=True)
    _show_preview_badge(_format_shutter_speed(shutter), hint=_("exposure.measuring"))


def _end_calibration(*, failed=False):
    global raw_preview
    state.calibration = None
    raw_preview = None
    _apply_exposure()
    if current_screen is None and preview_zoom == 1 and not state.scanning:
        if failed:
            _show_preview_badge(_("exposure.failed"))
        elif state.locked_pot is not None:
            _show_preview_shutter(confirm=True)
        else:
            _show_preview_shutter()
            return
        state.exposure_notice_until = time.monotonic() + 3


def _load_exposure_lock():
    try:
        with open(EXPOSURE_LOCK_FILE, encoding="ascii") as f:
            speed, pot = map(int, f.read().split())
        if not (SHUTTER_SPEED_RANGE[0] <= speed <= SHUTTER_SPEED_RANGE[1] and 0 <= pot <= 1023):
            raise ValueError("shutter or knob position out of range")
        return speed, pot
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as exc:
        logging.warning("Ignoring saved exposure lock: %s", exc)
        return None


def _save_exposure_lock(speed, pot):
    # Publish both values together, only after the camera confirms the measurement.
    temp = EXPOSURE_LOCK_FILE + ".tmp"
    try:
        with open(temp, "w", encoding="ascii") as f:
            f.write(f"{speed} {pot}\n")
            f.flush()
            os.fsync(f.fileno())
        os.replace(temp, EXPOSURE_LOCK_FILE)
    except OSError as exc:
        logging.warning("Could not save exposure lock: %s", exc)


def _return_to_manual(arg_bytes):
    global raw_preview
    if state.locked_pot is not None:
        try:
            os.remove(EXPOSURE_LOCK_FILE)
        except FileNotFoundError:
            pass
        except OSError as exc:
            logging.warning("Could not clear saved exposure lock: %s", exc)
    state.locked_pot = None
    state.pot_movement = 0
    state.calibration = None
    state.exposure_notice_until = 0
    raw_preview = None
    set_exposure(arg_bytes)


def toggle_exposure(arg_bytes):
    if (state.scanning or no_camera or preview_zoom != 1 or current_screen
            or shutter_speed is None or arg_bytes[1] > 3):
        return
    if state.locked_pot is not None or state.calibration:
        _return_to_manual(arg_bytes)
        return
    state.exposure_notice_until = 0
    state.calibration = ExposureCalibration(SHUTTER_SPEED_RANGE, _raw_size())
    _trial_exposure(shutter_speed)


def _advance_calibration(pot):
    global shutter_speed
    preview = raw_preview
    if preview is None or preview.reading is None:
        return
    try:
        trial = state.calibration.next_shutter(preview.shutter, *preview.reading)
    except ValueError as exc:
        logging.warning("Exposure calibration failed: %s", exc)
        _end_calibration(failed=True)
        return
    if trial is not None:
        _trial_exposure(trial)
        return
    shutter_speed = preview.shutter
    state.locked_pot = pot
    state.pot_movement = 0
    _save_exposure_lock(shutter_speed, pot)
    _end_calibration()
    update_shutter_overlay(shutter_speed)
    logging.info("Locked exposure at %d µs, pot %d", shutter_speed, pot)


def _exposure_sample(arg_bytes, *, idle=False):
    if state.scanning:
        return
    if not state.calibration and state.locked_pot is None:
        if idle and state.manual_pot is not None:
            threshold = 3 if preview_zoom == 1 else 8
            if abs(int.from_bytes(arg_bytes[:2], "little") - state.manual_pot) < threshold:
                return
        set_exposure(arg_bytes)
        return
    pot = arg_bytes[1] << 8 | arg_bytes[0]
    if pot > 1023:
        return
    if state.calibration:
        # A pot change during a trial updates the manual fallback only.
        if not idle:
            set_exposure(arg_bytes)
        if arg_bytes[2] == 2:  # Film moved since the last poll.
            _end_calibration()
        else:
            _advance_calibration(pot)
    elif state.locked_pot is not None:
        delta = pot - state.locked_pot
        # Count consecutive readings in the same direction from the lock point.
        if abs(delta) < 10:
            state.pot_movement = 0
            return
        direction = 1 if delta > 0 else -1
        if state.pot_movement * direction < 0:
            state.pot_movement = 0
        state.pot_movement += direction
        if abs(state.pot_movement) >= 3:
            _return_to_manual(arg_bytes)


def set_exposure(arg_bytes):
    global shutter_speed
    if state.scanning or state.locked_pot is not None:
        return False
    exposure_val = arg_bytes[1] << 8 | arg_bytes[0]
    if exposure_val > 1023:
        logging.warning("Ignoring invalid exposure pot value %d", exposure_val)
        return False

    _cancel_flat()
    state.manual_pot = exposure_val
    saved = _load_exposure_lock() if shutter_speed is None else None
    if saved:
        speed, state.locked_pot = saved
        logging.info("Restored exposure lock at %d µs, pot %d", speed, state.locked_pot)
    else:
        speed = int(math.exp(exposure_val * EXPOSURE_VAL_FACTOR) * SHUTTER_SPEED_RANGE[0])
    shutter_speed = speed
    if preview_zoom <= 1 and not state.calibration:
        _apply_exposure()
    update_shutter_overlay(shutter_speed)
    if preview_zoom == 1 and current_screen is None and not state.calibration:
        _show_preview_shutter()
    logging.info("Shutter speed %d µs", shutter_speed)
    return True


def _send_remote_button(stop_only=False):
    button = display.controls.take(display.context, stop_only)
    if state.scanning and button == monitor.BUTTONS["stop"]:
        state.stop_requested = True
    if stop_only and state.stop_requested:
        button = monitor.BUTTONS["stop"]
    if button is None or sleep_mode or shutting_down or mcu_flash_in_progress or state.needs_setup:
        return False
    try:
        # A failed write may already have reached the controller. Never repeat a step.
        arduino.write_i2c_block_data(arduino_i2c_address, Command.REMOTE_BUTTON.value,
                                     [button, button ^ 0xff])
        # The controller reports the same motion flag for a step and continuous winding.
        step = button in (monitor.BUTTONS["back"], monitor.BUTTONS["step"])
        state.remote_step_until = time.monotonic() + 0.6 if step else 0
        return True
    except OSError as exc:
        logging.warning("Remote button write failed: %s", exc)
        return False


def say_ready():
    if shutting_down or power_warning_active or state.needs_setup:
        if state.scanning:
            state.stop_scan()
        return False
    if _send_remote_button(stop_only=True) or state.stop_requested:
        return False
    if not state.scanning or not check_available_disk_space():
        return False
    if not state.continue_dir and state.flat_dng is not None:
        try:
            _write_dng(state.raws_path.format(0), state.flat_dng)
        except OSError:
            logging.exception("Could not save the empty gate. Continuing with frame 1.")
        state.flat_dng = None
        if not check_available_disk_space():
            return False
    if shutting_down or power_warning_active or state.needs_setup:
        state.stop_scan()
        return False
    # A conflict or Stop can arrive while we write frame zero or resume after a pause.
    if _check_roll_conflict() or _send_remote_button(stop_only=True) or state.stop_requested:
        return False
    return _transport_write(Command.READY_FRAME, state.token, struct.pack("<H", state.frame_sequence))


# Now let's go
def setup():
    global awb_stored_idx, filmend_stored_idx
    global PID_FILE_PATH, arduino, arduino_i2c_address, ssh_subprocess, state, camera, storage_location, preview_size, overlay_ready, overlay_supported, overlay_retry_count, overlay_retry_timer, current_resolution_switch, last_resolution_label, last_sleep_button_state, last_sleep_button_change, sleep_button_armed, dmesg_since, current_version_label
    os.chdir("/home/pi/Filmkorn-Raw-Scanner/raspi")
    
    atexit.register(cleanup_terminal)
    clear_tty1()

    # set up logging (file + stdout so journalctl includes full detail)
    logging.root.handlers.clear()
    file_handler = logging.FileHandler("scanner.log")
    file_handler.setLevel(logging.DEBUG)
    console_handler = logging.StreamHandler(sys.stdout)
    console_handler.setLevel(logging.DEBUG)
    formatter = logging.Formatter("%(levelname)s:%(name)s:%(message)s")
    file_handler.setFormatter(formatter)
    console_handler.setFormatter(formatter)
    logging.basicConfig(level=logging.DEBUG, handlers=[file_handler, console_handler])
    logging.getLogger("picamera2").setLevel(logging.WARNING)
    logging.getLogger("libcamera").setLevel(logging.WARNING)

    logging.info("----------------------------------------------------------------------------------")
    _load_locale(_load_locale_setting())
    start_time = datetime.now()
    dmesg_since = start_time.strftime('%Y-%m-%d %H:%M:%S')
    logging.info("Scanner started at %s", start_time.strftime('%Y-%m-%d %H:%M:%S'))
    current_version_label = _get_version_label()
    if current_version_label:
        logging.info("Version: %s", current_version_label)

    # Ensure WiFi radio is on at scanner start (user may use captive portal, etc.)
    _wifi_radio_on()

    # Set the GPIO mode to BCM
    GPIO.setmode(GPIO.BCM)

    # --- Power up the Arduino/Controller MCU (required for I2C to respond) ---
    # The controller PCB gates 3.3V to the ATmega via GPIO16 (physical pin 36).
    GPIO.setup(UC_POWER_GPIO, GPIO.OUT, initial=GPIO.HIGH)
    sleep(UC_POWER_BOOT_DELAY_S)

    # GPIO 17 (BCM) input. "Resolution" switch is connected here.
    #   0 => Full-res RAW
    #   1 => Half-res RAW
    GPIO.setup(17, GPIO.IN, pull_up_down=GPIO.PUD_OFF)
    resolution_switch = GPIO.input(17)
    current_resolution_switch = resolution_switch
    last_resolution_label = "4K Raw" if resolution_switch == 0 else "2K Raw"
    logging.info(f"GPIO 17 state (0=Full-res, 1=Half-res): {resolution_switch}")

    # GPIO 5 (BCM) input. "Target" switch is connected here.
    #   1 => HDD / local USB
    #   0 => Net / remote
    GPIO.setup(5, GPIO.IN, pull_up_down=GPIO.PUD_UP)
    
    # Load the target setting and initialize storage_location accordingly
    target_stored_idx = _load_target_setting()
    target_value = TARGET_OPTIONS[target_stored_idx][1]
    if target_value == 2:
        # GPIO5 mode - read from GPIO
        storage_location = GPIO.input(5)
        logging.info(f"GPIO 5 state (1=HDD/local, 0=Net/remote): {storage_location}")
    else:
        # Manual mode - use stored value
        storage_location = target_value
        logging.info(f"Manual target mode: storage_location={storage_location} (ignoring GPIO5)")
    
    if storage_location == 1:
        _ensure_usb_mount()

    # GPIO 26 (BCM) input. Sleep/wake button (momentary, active low).
    GPIO.setup(26, GPIO.IN, pull_up_down=GPIO.PUD_OFF)
    last_sleep_button_state = GPIO.input(26)
    last_sleep_button_change = time.monotonic()
    sleep_button_armed = (last_sleep_button_state == 1)


    # Instanziate things
    state = State()
    dng_packing.enable()
    monitor.start(display)
    global no_camera
    try:
        if not Picamera2.global_camera_info():
            raise RuntimeError("No camera detected")
        # Use scientific tuning file - no lens shading correction, better for telecine
        # See: https://forums.kinograph.cc/t/pi-hq-camera-vs-dslr-image-fidelity/2810/32
        tuning = Picamera2.load_tuning_file('imx477_scientific.json')
        camera = Picamera2(tuning=tuning)
        camera.pre_callback = _preview_frame
        camera.post_callback = _monitor_frame
        overlay_ready = False
        overlay_supported = True
        overlay_retry_count = 0
        overlay_retry_timer = None
        raw_size = _raw_size()
        camera_config = _create_camera_config(raw_size)
        camera.configure(camera_config)
        _check_raw_config(camera.camera_configuration(), raw_size)

        preview_size = camera.camera_configuration().get("main", {}).get("size", preview_size)
        _apply_camera_controls()
        camera_start()
        overlay_ready = True
        _apply_overlay_if_ready()
    except Exception as exc:
        logging.error("Camera initialization failed: %s", exc)
        no_camera = True
        camera = None
        current_screen = "no-camera-connected"
        display.screen(mode="No camera connected")
        _show_tty_warning("No Camera Connected")

    # A service restart can leave an earlier roll waiting in the same RAM disk.
    if _ramdisk_has_files():
        _recover_transfer()
    else:
        switch_lsyncd_config(storage_location)

    if storage_location != 1:
        sync_usb_resources(_is_paired())
    # ---- Make sure we only run once, to avoid horrible crashes ¯\_(ツ)_/¯ 
    PID_FILE_PATH = "/tmp/scanner.pid"
    # log a pid
    try:
        file = open(PID_FILE_PATH, "r+")
    except OSError:
        # no such file
        file = open(PID_FILE_PATH, "w+")

    with file:
        contents = file.read()
        if len(contents) != 0:
            # file is not empty, it has a PID
            if process_is_running(contents):
                logging.error(f"Scan Process is already running with pid {contents}")
                sys.exit(0)

            file.seek(0)
            file.truncate()

        signal.signal(signal.SIGTERM, clear_pid_file)
        atexit.register(clear_pid_file)
        file.write(str(os.getpid()))
    # ---- Done with the pid handling. ------------

    # init i2c comms 
    arduino = SMBus(1) # Indicates /dev/ic2-1 where the Arduino is connected
    sleep(1) # wait a bit here to avoid i2c IO Errors
    arduino_i2c_address = 42 # This is the Arduino's i2c arduinoI2cAddress

    # The first EEPROM read needs checked replies, including on an upgrade.
    if _verify_mcu_firmware():
        _run_mcu_flash_if_needed()
        sleep(2)  # Wait for the bootloader and the controller's startup delay.

    # Restore any dotfiles missing from the filesystem from EEPROM backup,
    # then sync all currently present dotfiles back to EEPROM.
    _eeprom_backup_all()
    awb_stored_idx = _load_awb_setting()
    time.sleep(0.1)  # let I2C bus settle after EEPROM operations
    filmend_stored_idx = _load_filmend_setting()

    # Seed pairing file mtimes so the first loop() check doesn't trigger a spurious backup
    for path in EEPROM_PAIRING_FILES:
        try:
            _eeprom_pairing_mtimes[path] = os.path.getmtime(path) if os.path.isfile(path) else 0.0
        except OSError:
            _eeprom_pairing_mtimes[path] = 0.0

    # Reset Arduino menu state in case it was stuck in a menu from before restart
    # But don't reset if we need to enter menu mode due to validation failure
    global pending_menu_entry
    if not pending_menu_entry:
        try:
            tell_arduino(Command.MENU_EXIT)
            logging.info("Reset Arduino menu state on startup")
        except Exception as exc:
            logging.warning("Failed to reset Arduino menu state: %s", exc)
    else:
        # We need to enter menu mode - do it now that arduino is ready
        if tell_arduino(Command.TARGET_REENTER):
            pending_menu_entry = False
            logging.info("Entered target menu mode after arduino initialization (due to validation failure)")
        else:
            logging.error("Failed to enter target menu mode after arduino initialization")
            pending_menu_entry = False

    user_and_host = _read_user_and_host()
    host_path = _read_host_path()
    if not user_and_host or not host_path:
        logging.warning("No host computer paired yet (missing .user_and_host or .host_path).")

    # Show a first screen to indicate we are running.
    # Only require host pairing when the active target is the host computer (storage_location == 0).
    # USB and GPIO5-pointing-to-USB targets don't need a paired host to be ready.
    if state.draining:
        show_screen("waiting-for-files-to-sync")
    elif storage_location != 0 or (user_and_host and host_path):
        show_ready_to_scan()
    else:
        show_screen("no-host-computer-paired-yet")
    # The first main-loop iteration verifies configuration after CLI recovery options.
    state.needs_setup = True
    ssh_subprocess = None

def _check_pairing_file_mtimes() -> None:
    """Detect externally-written pairing files and trigger EEPROM backup when they change."""
    global _eeprom_pairing_mtimes, _eeprom_last_mtime_check
    now = time.time()
    if now - _eeprom_last_mtime_check < EEPROM_PAIRING_MTIME_INTERVAL:
        return
    _eeprom_last_mtime_check = now
    changed = False
    for path in EEPROM_PAIRING_FILES:
        try:
            mtime = os.path.getmtime(path) if os.path.isfile(path) else 0.0
        except OSError:
            mtime = 0.0
        if _eeprom_pairing_mtimes.get(path) != mtime:
            _eeprom_pairing_mtimes[path] = mtime
            if mtime > 0.0:
                changed = True
    if changed:
        logging.info("EEPROM backup: pairing file(s) changed, updating backup")
        _eeprom_backup_all()


def loop():
    global target_mode, target_validation_error, target_validation_failures, _scan_idle_since
    if mcu_flash_in_progress:
        time.sleep(0.05)
        return

    if shutting_down:
        if state.scanning:
            state.stop_scan()
        return
    if state.needs_setup:
        _configure_controller()
        return
    _check_pairing_file_mtimes()
    poll_ssh_subprocess()

    received = ask_arduino()  # This tells us what to do next. See Command enum.
    if state.exposure_notice_until and time.monotonic() >= state.exposure_notice_until:
        state.exposure_notice_until = 0
        if preview_zoom == 1 and current_screen is None and not state.scanning:
            _show_preview_shutter()
    if state.calibration and (time.monotonic() >= state.calibration.deadline or raw_preview is None):
        logging.warning("No usable preview for exposure calibration")
        _end_calibration(failed=True)
    command = None
    if received is not None and received[0] == Command.NEEDS_SETUP.value:
        if state.scanning:
            state.stop_scan()
            show_screen("transport-error")
        state.reset_gate()
        _configure_controller()
        return
    if received is not None and received[0] == Command.STOP_SCAN.value:
        state.stop_scan(received[1:])
        return
    if state.scanning and state.disk_wait:
        if time.monotonic() - state.disk_wait.started >= 60:
            state.stop_scan()
            logging.error("Storage pause exceeded one minute")
            show_screen("storage-error")
            return
    elif state.scanning and state.last_progress is not None:
        if time.monotonic() - state.last_progress >= 15:
            logging.error("No scan progress for 15 seconds")
            state.stop_scan()
            show_screen("transport-error")
            return
    if received is None:
        _cancel_flat()
        return
    # Log all non-IDLE commands for diagnostics
    if received[0] != Command.IDLE.value:
        logging.debug(f"ask_arduino raw: {received}")
        _scan_idle_since = None  # got a real command, reset watchdog
    elif state.scanning:
        # Watchdog: if we keep getting IDLE during an active scan, the Arduino
        # may have missed our READY.  Re-send it after SCAN_IDLE_TIMEOUT.
        now = time.monotonic()
        if _scan_idle_since is None:
            _scan_idle_since = now
        elif now - _scan_idle_since >= SCAN_IDLE_TIMEOUT:
            logging.warning("Scan idle watchdog: %.1fs of IDLE during active scan — re-sending READY",
                            now - _scan_idle_since)
            if say_ready():
                logging.info("Scan idle watchdog: READY re-sent successfully")
            else:
                logging.warning("Scan idle watchdog: failed to re-send READY")
            _scan_idle_since = now  # reset to avoid spamming, will retry after another timeout
    try:
        command = Command(received[0])
    except ValueError:
        _cancel_flat()
        logging.error(f"Received unknown command byte: {received[0]} (raw: {received})")
        return

    if command is not None:
        if not state.scanning:
            _poll_download(command == Command.IDLE and received[3] != 2)
        if not state.scanning and command in (Command.IDLE, Command.SET_EXP) and received[3] == 2:
            if time.monotonic() < state.remote_step_until:
                display.advances += 1
            state.remote_step_until = 0
        if command != Command.IDLE or received[3] == 2:
            _cancel_flat()
            state.flat_failed = False
        if state.calibration and command not in (
            Command.IDLE, Command.SET_EXP, Command.TOGGLE_EXPOSURE
        ):
            _end_calibration()
        if command == Command.IDLE:
            if received[3] in (1, 2):
                _exposure_sample(received[1:], idle=True)
            if received[3] != 2:
                _poll_flat()
            return
        if command == Command.START_SCAN:
            state.start_scan(received[1:])
            return
        # Menu system commands
        if command == Command.MENU_ENTER:
            _enter_menu_mode(received[1])
            return
        if command in (Command.REMOTE_ENTER, Command.REMOTE_PREV, Command.REMOTE_NEXT,
                       Command.REMOTE_CONFIRM, Command.REMOTE_CANCEL):
            _remote_menu(command)
            return
        if command == Command.LEGACY_LATENCY_ENTER:
            tell_arduino(Command.LEGACY_LATENCY_EXIT)
            return
        if command == Command.MENU_EXIT:
            _exit_menu_mode()
            return
        if command == Command.MENU_PREV:
            _menu_prev()
            return
        if command == Command.MENU_NEXT:
            _menu_next()
            return
        if command == Command.MENU_SELECT:
            _menu_select()
            return
        
        if command == Command.PAIRING_ENTER:
            logging.info("pairing: received pairing enter command")
            _enter_pairing_mode()
            return
        if command == Command.PAIRING_CANCEL:
            _cancel_pairing_mode()
            return
        if command == Command.LOGS_ENTER:
            _enter_logs_mode()
            return
        if command == Command.UNPAIR_ENTER:
            _enter_unpair_mode()
            return
        if unpair_mode:
            if command == Command.UNPAIR_CANCEL:
                _unpair_cancel(received[1:])
                return
            func = {
                Command.UNPAIR_PREV: _unpair_prev,
                Command.UNPAIR_NEXT: _unpair_next,
                Command.UNPAIR_CONFIRM: _unpair_confirm,
            }.get(command, None)
            if func is not None:
                func(received[1:])
            return
        if command == Command.UPDATE_ENTER:
            _enter_update_mode()
            return
        if update_mode:
            if command == Command.UPDATE_CANCEL:
                _update_cancel(received[1:])
                return
            if update_timer or update_in_progress:
                return
            func = {
                Command.UPDATE_PREV: _update_prev,
                Command.UPDATE_NEXT: _update_next,
                Command.UPDATE_CONFIRM: _update_confirm,
            }.get(command, None)
            if func is not None:
                func(received[1:])
            return
        if command == Command.AWB_ENTER:
            _enter_awb_mode()
            return
        if awb_mode:
            func = {
                Command.AWB_PREV: _awb_prev,
                Command.AWB_NEXT: _awb_next,
                Command.AWB_CONFIRM: _awb_confirm,
                Command.AWB_CANCEL: _awb_cancel,
            }.get(command, None)
            if func is not None:
                func(received[1:])
            return
        if command == Command.LOCALE_ENTER:
            _enter_locale_mode()
            return
        if locale_mode:
            func = {
                Command.LOCALE_PREV:    _locale_prev,
                Command.LOCALE_NEXT:    _locale_next,
                Command.LOCALE_CONFIRM: _locale_confirm,
                Command.LOCALE_CANCEL:  _locale_cancel,
            }.get(command, None)
            if func is not None:
                func(received[1:])
            return
        if command == Command.FILMEND_ENTER:
            _enter_filmend_mode()
            return
        if filmend_mode:
            func = {
                Command.FILMEND_PREV:    _filmend_prev,
                Command.FILMEND_NEXT:    _filmend_next,
                Command.FILMEND_CONFIRM: _filmend_confirm,
                Command.FILMEND_CANCEL:  _filmend_cancel,
            }.get(command, None)
            if func is not None:
                func(received[1:])
            return
        if command == Command.TARGET_ENTER:
            _enter_target_mode()
            return
        if target_mode:
            # Special handling: if we're in validation error and receive CANCEL, 
            # we need to re-enter target mode on Arduino since it cleared targetMode
            if command == Command.TARGET_CANCEL and target_validation_error:
                # User pressed Back from validation error - go back to target selection
                # and tell Arduino to re-enter target mode
                logging.info("target: received CANCEL while in validation error - re-entering target mode")
                target_validation_error = False
                target_validation_failures = []
                target_mode = True
                # Tell Arduino to re-enter target mode
                try:
                    tell_arduino(Command.TARGET_REENTER)
                except Exception as exc:
                    logging.warning("target: failed to tell Arduino to re-enter target mode: %s", exc)
                _show_target_selection()
                return
            global last_target_unknown_command
            func = {
                Command.TARGET_PREV: _target_prev,
                Command.TARGET_NEXT: _target_next,
                Command.TARGET_CONFIRM: _target_confirm,
                Command.TARGET_CANCEL: _target_cancel,
            }.get(command, None)
            if func is not None:
                # Reset tracking when we handle a known command
                last_target_unknown_command = None
                func(received[1:])
            elif command != Command.IDLE:
                # Only log unknown commands (not IDLE) and only when they change
                if last_target_unknown_command != command:
                    logging.warning("target: received unknown command %s (value %d) while in target_mode", command, command.value)
                    last_target_unknown_command = command
            return
        else:
            # If we receive target commands but target_mode is False, log it
            if command in (Command.TARGET_PREV, Command.TARGET_NEXT, Command.TARGET_CONFIRM, Command.TARGET_CANCEL):
                logging.warning("target: received %s but target_mode is False - state mismatch!", command)
        if command == Command.WIFI_ENTER:
            _enter_wifi_mode()
            return
        if command in (Command.WIFI_PREV, Command.WIFI_NEXT, Command.WIFI_CONFIRM, Command.WIFI_CANCEL):
            logging.info("wifi: received %s, wifi_mode=%s", command, wifi_mode)
            if wifi_mode:
                func = {
                    Command.WIFI_PREV: _wifi_prev,
                    Command.WIFI_NEXT: _wifi_next,
                    Command.WIFI_CONFIRM: _wifi_confirm,
                    Command.WIFI_CANCEL: _wifi_cancel,
                }.get(command, None)
                if func is not None:
                    func(received[1:])
            else:
                logging.warning("wifi: received %s but wifi_mode is False - state mismatch!", command)
            return
        if command == Command.CALIB_MOTOR_START:
            logging.info("motor calib: calibration starting — showing calibrating screen")
            global menu_mode
            menu_mode = False
            show_screen("calibrating-motor")
            return
        if command == Command.MOTOR_CALIB_RESULT:
            menu_mode = False
            _motor_calib_result(received)
            return
        if command == Command.BOARD_REV:
            signature = Command.REMOTE_BUTTON.value
            display.controls.ready = display.controls.enabled and received[2:4] == [signature, signature ^ 255]
            logging.info("Remote buttons available: %s", display.controls.ready)
            letter_byte = received[1] if len(received) > 1 else 0
            if letter_byte:
                letter = chr(letter_byte)
                logging.info("board_rev: received '%s' from Arduino", letter)
                # The remote capability check also returns an ADC reading.
                # Only first-time board detection should change the EEPROM backup.
                if _load_board_rev() is None:
                    _save_board_rev(letter)
            else:
                logging.warning("board_rev: received empty revision from Arduino")
            return
        # Using a dict instead of a switch/case, mapping I2C commands to functions
        func = {
            Command.Z1_1: set_lamp_on,
            Command.Z3_1: lambda _: _show_preview(3),
            Command.Z10_1: lambda _: _show_preview(6),
            Command.SHOOT_RAW: shoot_raw,
            Command.LAMP_ON: set_lamp_on,
            Command.LAMP_OFF: set_lamp_off,
            Command.SET_EXP: _exposure_sample,
            Command.TOGGLE_EXPOSURE: toggle_exposure,
            Command.SHOW_INSERT_FILM: showInsertFilm,
            Command.SHOW_READY_TO_SCAN: showReadyToScan,
            Command.SET_INITVALUES: set_init_values
        }.get(command, None)

        if func is not None:
            # When any menu/submenu is active, ignore scan-time commands that
            # would overwrite the menu screen (e.g. a stale SET_INITVALUES).
            if _menu_active():
                logging.debug("Ignoring %s while in menu/submenu mode", command)
                return
            func(received[1:])
# end main control loop

if __name__ == '__main__':
    setup()

    parser = argparse.ArgumentParser()

    parser.add_argument(
        '--continue-at', default=-1, type=int,
        help="continue in the previous directory on the next scan or pending shot",
        metavar="<next image no>")

    args = parser.parse_args()

    if args.continue_at != -1:
        state.raw_count = args.continue_at
        state.continue_dir = True
        state.warmup_needed = True

    try:
        last_conflict_check = 0.0
        last_usb_check = 0.0
        last_resolution_check = 0.0
        while True:
            now = time.monotonic()
            if pairing_exit_pending and not sleep_mode:
                try:
                    tell_arduino(Command.PAIRING_EXIT)
                    pairing_exit_pending = False
                except Exception as exc:
                    logging.warning("pairing: failed to notify controller to exit pairing mode: %s", exc)
            if not state.scanning and not shutting_down:
                if _poll_sleep_button(now):
                    time.sleep(0.05)
                    continue
                if sleep_mode:
                    time.sleep(0.1)
                    continue
            if (
                not state.scanning
                and not shutting_down
                and (
                    current_screen in {
                        "insert-film",
                        "ready-to-scan",
                        "ready-to-scan-local",
                        "ready-to-scan-net",
                        "no-drive-connected",
                        "too-much-power",
                        "no-usb3-drive",
                        "no-camera-connected",
                    }
                    or pairing_mode
                )
            ):
                if current_screen in {"no-drive-connected", "no-camera-connected"} and idle_since is None:
                    idle_since = now
                if (
                    idle_since is not None
                    and (now - idle_since) >= 900.0
                    and current_screen != "too-much-power"
                ):
                    _enter_sleep_mode()
                    idle_since = None
                    time.sleep(0.1)
                    continue
            if not shutting_down and now - last_conflict_check >= 1.0:
                last_conflict_check = now
                _check_roll_conflict()
                _poll_transfer()
            if not state.scanning and not shutting_down and now - last_usb_check >= 2.0:
                last_usb_check = now
                sync_usb_resources(_is_paired())
            loop()
            _send_remote_button()
            if not no_camera:
                _check_usb_power_warning()
                if (
                    not state.scanning
                    and storage_location == 1
                    and current_screen in {"ready-to-scan-local", "insert-film", "no-usb3-drive"}
                ):
                    _check_usb3_speed_warning()
                if not state.scanning and not no_camera and now - last_resolution_check >= 0.5:
                    try:
                        _select_resolution(GPIO.input(17))
                    except Exception:
                        logging.exception("Cannot switch camera mode")
                        show_screen("dng-error")
                    last_resolution_check = now
            if shutting_down:
                _start_shutdown_timer()
                break
            time.sleep(0.01 if state.scanning else 0.1) # less i2c collisions
    except KeyboardInterrupt:
        print()
        sys.exit(1)
    finally:
        shutting_down = True
        _start_shutdown_timer()
        if state.scanning:
            state.stop_scan()
        if shutdown_requested_at is not None:
            logging.info("Shutdown requested; elapsed %.2fs", time.monotonic() - shutdown_requested_at)
        try:
            if not no_camera and camera is not None:
                if camera_running:
                    camera.stop()
                camera.close()
                logging.info("Camera stopped and closed on shutdown")
        except Exception:
            pass
        # Best-effort: turn off the controller MCU power on exit.
        try:
            GPIO.output(UC_POWER_GPIO, GPIO.LOW)
        except Exception:
            pass
